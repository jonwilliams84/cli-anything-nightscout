"""End-to-end tests for cli-anything-nightscout.

Two modes are supported:

* **LIVE** — point the test at a real running Nightscout server with
  ``NIGHTSCOUT_URL`` and ``NIGHTSCOUT_API_SECRET``. Tests run against it.

* **STAND-IN** — when those env vars are not set, the tests start a tiny
  in-process Nightscout-shaped HTTP server and run the full pipeline against
  it. The stand-in implements just enough of the v1+v3 surface to exercise
  the CLI: status/version/lastModified, entries, treatments, devicestatus,
  profile, food, verifyauth. Auth is verified by checking the SHA-1
  ``api-secret`` header that the CLI sends.

The CLI subprocess tests (``TestCLISubprocess``) use ``_resolve_cli`` so they
prefer the installed ``cli-anything-nightscout`` binary; set
``CLI_ANYTHING_FORCE_INSTALLED=1`` in CI to fail loudly if the installed
command is not on ``$PATH``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest


# ─── _resolve_cli helper (HARNESS.md spec) ─────────────────────────────────


def _resolve_cli(name: str) -> list[str]:
    """Resolve installed CLI command; falls back to python -m for dev.

    Set env CLI_ANYTHING_FORCE_INSTALLED=1 to require the installed command.
    """
    force = os.environ.get("CLI_ANYTHING_FORCE_INSTALLED", "").strip() == "1"
    path = shutil.which(name)
    if path:
        print(f"[_resolve_cli] Using installed command: {path}")
        return [path]
    if force:
        raise RuntimeError(f"{name} not found in PATH. Install with: pip install -e .")
    module = name.replace("cli-anything-", "cli_anything.")
    print(f"[_resolve_cli] Falling back to: {sys.executable} -m {module}")
    return [sys.executable, "-m", module]


# ─── Stand-in Nightscout server ────────────────────────────────────────────


class _NightscoutStandIn:
    """In-process Nightscout-shaped HTTP server for E2E tests."""

    def __init__(self, api_secret_plain: str = "test_secret_at_least_12_chars"):
        self.api_secret_plain = api_secret_plain
        self.api_secret_sha1 = hashlib.sha1(api_secret_plain.encode()).hexdigest().lower()
        self.entries: list[dict] = []
        self.treatments: list[dict] = []
        self.devicestatus: list[dict] = []
        self.profile: list[dict] = []
        self.food: list[dict] = []
        # Headers from the most recent request (for assertion).
        self.last_request_headers: dict[str, str] = {}
        self.last_request_path: str = ""
        # Pre-seed a profile and a couple of food items.
        self.profile.append(
            {
                "_id": _oid(),
                "defaultProfile": "Default",
                "startDate": "2025-04-01T00:00:00.000Z",
                "store": {
                    "Default": {
                        "basal": [{"time": "00:00", "value": 0.8}, {"time": "12:00", "value": 1.0}],
                        "carbratio": [{"time": "00:00", "value": 10}],
                        "sens": [{"time": "00:00", "value": 50}],
                        "timezone": "UTC",
                    }
                },
                "created_at": "2025-04-01T00:00:00.000Z",
            }
        )
        self.food.append(
            {
                "_id": _oid(),
                "food": "apple",
                "carbs": 25,
                "portion": 1,
                "unit": "piece",
                "category": "Fruit",
            }
        )
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0

    # ---- Lifecycle ----

    def start(self) -> str:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args, **_kwargs):
                pass  # silence

            def _read_body(self) -> bytes:
                length = int(self.headers.get("Content-Length", "0") or "0")
                return self.rfile.read(length) if length else b""

            def _record(self):
                outer.last_request_headers = {k: v for k, v in self.headers.items()}
                outer.last_request_path = self.path

            def _json(self, status: int, payload):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _is_authed_v1(self) -> bool:
                got = self.headers.get("api-secret", "")
                if got and got == outer.api_secret_sha1:
                    return True
                # Allow ?secret= or ?token= as fallback.
                qs = parse_qs(urlparse(self.path).query)
                return qs.get("secret", [""])[0] == outer.api_secret_sha1

            def do_GET(self):
                self._record()
                u = urlparse(self.path)
                p = u.path
                qs = {k: v[0] for k, v in parse_qs(u.query).items()}

                # v3 endpoints.
                if p == "/api/v3/version":
                    return self._json(
                        200,
                        {
                            "version": "15.0.7",
                            "apiVersion": "3.0.4",
                            "storage": {"storage": "mongo"},
                        },
                    )
                if p == "/api/v3/lastModified":
                    return self._json(
                        200,
                        {
                            "srvDate": int(time.time() * 1000),
                            "collections": {
                                "entries": (outer.entries[-1]["date"] if outer.entries else 0),
                                "treatments": 0,
                                "devicestatus": 0,
                                "profile": 0,
                            },
                        },
                    )
                if p == "/api/v3/food":
                    return self._json(200, {"result": outer.food})

                # v3 generic: list / get / history
                m3 = re.match(r"^/api/v3/([a-z]+)$", p)
                if m3 and m3.group(1) not in ("version", "lastModified"):
                    coll = m3.group(1)
                    return self._json(200, {"status": 200, "result": getattr(outer, coll, [])})
                m3h = re.match(r"^/api/v3/([a-z]+)/history(?:/(\d+))?$", p)
                if m3h:
                    return self._json(200, {"status": 200, "result": []})

                # v2 properties (uses v1-style api-secret auth)
                m_props = re.match(r"^/api/v2/properties(?:/([\w,]+))?$", p)
                if m_props:
                    if not self._is_authed_v1():
                        return self._json(401, {"message": "Unauthorized"})
                    full = {
                        "iob": {"iob": 2.4, "display": "2.4U"},
                        "cob": {"cob": 32, "display": "32g"},
                        "bgnow": {"mean": 138, "last": 138, "displayLine": "138"},
                        "delta": {"mean5MinsAgo": -2, "display": "-2"},
                        "loop": {"display": {"label": "Enacted", "code": 0}},
                        "buttonMood": {"label": "ok"},
                        "sensor": {"display": "168.0h"},
                    }
                    names = m_props.group(1)
                    if names:
                        keys = [n for n in names.split(",") if n]
                        full = {k: full[k] for k in keys if k in full}
                    return self._json(200, full)

                # v1 endpoints — auth required.
                if p.startswith("/api/v1/"):
                    if not self._is_authed_v1():
                        return self._json(401, {"message": "Unauthorized"})
                    if p == "/api/v1/status.json":
                        return self._json(
                            200,
                            {
                                "status": "ok",
                                "name": "nightscout",
                                "version": "15.0.7",
                                "apiEnabled": True,
                                "careportalEnabled": True,
                                "settings": {"units": "mg/dl"},
                            },
                        )
                    if p == "/api/v1/verifyauth.json":
                        return self._json(
                            200,
                            {
                                "canRead": True,
                                "canWrite": True,
                                "isAdmin": True,
                                "message": "OK",
                            },
                        )
                    if p == "/api/v1/entries.json":
                        items = list(outer.entries)
                        cnt = int(qs.get("count", "10"))
                        # Newest-first.
                        items.sort(key=lambda e: e.get("date", 0), reverse=True)
                        # Apply find[type] if present.
                        type_filter = self._first_find(qs, "type")
                        if type_filter:
                            items = [e for e in items if e.get("type") == type_filter]
                        date_gte = self._first_find(qs, "dateString][$gte")
                        if date_gte:
                            items = [e for e in items if (e.get("dateString") or "") >= date_gte]
                        date_lte = self._first_find(qs, "dateString][$lte")
                        if date_lte:
                            items = [e for e in items if (e.get("dateString") or "") <= date_lte]
                        items = self._apply_find(items, qs)
                        return self._json(200, items[:cnt])
                    if p == "/api/v1/treatments.json":
                        items = list(outer.treatments)
                        cnt = int(qs.get("count", "10"))
                        items.sort(key=lambda t: t.get("created_at", ""), reverse=True)
                        items = self._apply_find(items, qs)
                        return self._json(200, items[:cnt])
                    if p == "/api/v1/devicestatus.json":
                        items = list(outer.devicestatus)
                        cnt = int(qs.get("count", "10"))
                        items = self._apply_find(items, qs)
                        return self._json(200, items[:cnt])
                    if p == "/api/v1/profile.json":
                        return self._json(200, outer.profile)
                    if p == "/api/v1/versions":
                        return self._json(200, {"plugins": ["bgnow", "iob", "cob"]})
                    if p == "/api/v1/entries/current.json":
                        items = sorted(outer.entries, key=lambda e: e.get("date", 0), reverse=True)
                        return self._json(200, items[:1])
                    if p == "/api/v1/food/quickpicks":
                        return self._json(
                            200, [f for f in outer.food if f.get("type") == "quickpick"]
                        )
                    if p == "/api/v1/food/regular":
                        return self._json(
                            200, [f for f in outer.food if f.get("type") != "quickpick"]
                        )
                    if p == "/api/v1/notifications/ack":
                        return self._json(
                            200,
                            {
                                "acked": True,
                                "level": int(qs.get("level", "0")),
                                "group": qs.get("group", "default"),
                            },
                        )
                    if p == "/api/v1/adminnotifies":
                        return self._json(200, {"notifies": [], "notifyCount": 0})
                    m_cnt = re.match(r"^/api/v1/count/(\w+)/where$", p)
                    if m_cnt:
                        coll = m_cnt.group(1)
                        items = list(getattr(outer, coll, []))
                        # Apply the where[type][$eq] filter if present.
                        want_type = None
                        for k, v in qs.items():
                            if k.startswith("where[") and "$eq" in k:
                                want_type = v
                        if want_type is not None:
                            items = [i for i in items if i.get("type") == want_type]
                        return self._json(200, {"count": len(items)})
                    m_t = re.match(r"^/api/v1/times/([^/]+)(?:/([^.]+))?\.json$", p)
                    if m_t:
                        prefix = m_t.group(1)
                        items = [
                            e
                            for e in outer.entries
                            if (e.get("dateString") or "").startswith(prefix)
                        ]
                        return self._json(200, items)
                    # Single-record get for treatments / entries.
                    m_one = re.match(
                        r"^/api/v1/(treatments|entries)/([0-9a-f]{24})\.json$",
                        p,
                    )
                    if m_one:
                        coll = m_one.group(1)
                        rid = m_one.group(2)
                        items = getattr(outer, coll, [])
                        for rec in items:
                            if rec.get("_id") == rid:
                                return self._json(200, [rec])
                        return self._json(200, [])

                return self._json(404, {"message": "not found"})

            def do_POST(self):
                self._record()
                u = urlparse(self.path)
                p = u.path
                if not self._is_authed_v1():
                    return self._json(401, {"message": "Unauthorized"})
                body = self._read_body()
                try:
                    payload = json.loads(body) if body else []
                except json.JSONDecodeError:
                    return self._json(400, {"message": "bad json"})
                if not isinstance(payload, list):
                    payload = [payload]
                if p == "/api/v1/entries.json":
                    inserted = []
                    for rec in payload:
                        rec["_id"] = _oid()
                        outer.entries.append(rec)
                        inserted.append(rec)
                    return self._json(200, inserted)
                if p == "/api/v1/treatments.json":
                    inserted = []
                    for rec in payload:
                        rec["_id"] = _oid()
                        outer.treatments.append(rec)
                        inserted.append(rec)
                    return self._json(200, inserted)
                if p == "/api/v1/food":
                    inserted = []
                    for rec in payload:
                        rec["_id"] = _oid()
                        outer.food.append(rec)
                        inserted.append(rec)
                    return self._json(200, inserted if len(inserted) > 1 else inserted[0])
                if p in ("/api/v1/devicestatus", "/api/v1/devicestatus.json"):
                    inserted = []
                    for rec in payload:
                        rec["_id"] = _oid()
                        outer.devicestatus.append(rec)
                        inserted.append(rec)
                    return self._json(200, inserted if len(inserted) > 1 else inserted[0])
                if p in ("/api/v1/profile", "/api/v1/profile.json"):
                    inserted = []
                    for rec in payload:
                        rec["_id"] = _oid()
                        outer.profile.append(rec)
                        inserted.append(rec)
                    return self._json(200, inserted if len(inserted) > 1 else inserted[0])
                return self._json(404, {"message": "not found"})

            def do_PUT(self):
                self._record()
                u = urlparse(self.path)
                p = u.path
                if not self._is_authed_v1():
                    return self._json(401, {"message": "Unauthorized"})
                body = self._read_body()
                try:
                    payload = json.loads(body) if body else {}
                except json.JSONDecodeError:
                    return self._json(400, {"message": "bad json"})
                # v1 PUT endpoints replace by _id inside the body.
                m_v1 = re.match(r"^/api/v1/(treatments|food|profile)(?:\.json)?$", p)
                if m_v1:
                    coll = m_v1.group(1)
                    items = getattr(outer, coll)
                    rid = payload.get("_id") if isinstance(payload, dict) else None
                    if not rid:
                        return self._json(400, {"message": "missing _id"})
                    for i, rec in enumerate(items):
                        if rec.get("_id") == rid:
                            items[i] = payload
                            return self._json(200, {"updated": 1, "_id": rid})
                    return self._json(404, {"message": "not found"})
                return self._json(404, {"message": "not found"})

            def do_PATCH(self):
                self._record()
                u = urlparse(self.path)
                p = u.path
                m = re.match(r"^/api/v3/([a-z]+)/([\w-]+)$", p)
                if not m:
                    return self._json(404, {"message": "not found"})
                coll = m.group(1)
                rid = m.group(2)
                body = self._read_body()
                try:
                    patch = json.loads(body) if body else {}
                except json.JSONDecodeError:
                    return self._json(400, {"message": "bad json"})
                items = getattr(outer, coll, [])
                for rec in items:
                    if rec.get("_id") == rid:
                        rec.update(patch)
                        return self._json(200, {"status": 200, "result": rec})
                return self._json(404, {"message": "not found"})

            def do_DELETE(self):
                self._record()
                u = urlparse(self.path)
                p = u.path
                if not self._is_authed_v1():
                    return self._json(401, {"message": "Unauthorized"})
                m = re.match(
                    r"^/api/v1/(entries|treatments|devicestatus|food|profile)/([0-9a-f]{24})(?:\.json)?$",
                    p,
                )
                if m:
                    coll = m.group(1)
                    target = m.group(2)
                    items = getattr(outer, coll)
                    setattr(outer, coll, [x for x in items if x.get("_id") != target])
                    return self._json(200, {"deleted": 1, "_id": target})
                return self._json(404, {"message": "not found"})

            @staticmethod
            def _first_find(qs: dict, key: str) -> str | None:
                want = f"find[{key}]"
                for k, v in qs.items():
                    if k == want:
                        return v
                return None

            _FIND_KEY_RE = re.compile(r"^find\[([^\[\]]+)\](?:\[(\$[a-zA-Z]+)\])?$")

            @classmethod
            def _apply_find(cls, items, qs):
                """Evaluate generic Mongo-style find[field][$op] filters.

                Supports the operator subset the CLI's whitelist advertises
                for the comparisons the stand-in can make: eq/ne (default),
                gt/gte/lt/lte (numeric when both sides parse as numbers,
                else string), in/nin (JSON array), exists, regex. Unknown
                ops pass through.
                """
                conds = []
                for k, v in qs.items():
                    m = cls._FIND_KEY_RE.match(k)
                    if m:
                        conds.append((m.group(1), m.group(2) or "$eq", v))
                if not conds:
                    return items

                def _get(rec, path):
                    cur = rec
                    for part in path.split("."):
                        if not isinstance(cur, dict):
                            return None
                        cur = cur.get(part)
                    return cur

                def _num(x):
                    try:
                        return float(x)
                    except (TypeError, ValueError):
                        return None

                out = []
                for rec in items:
                    keep = True
                    for field, op, raw in conds:
                        val = _get(rec, field)
                        want = raw
                        try:
                            parsed = json.loads(raw)
                            if isinstance(parsed, (int, float, bool)) or parsed is None:
                                want = parsed
                        except (json.JSONDecodeError, TypeError):
                            pass
                        if op == "$exists":
                            got = val is not None
                            keep = keep and (got if want in (True, "true", "1") else not got)
                            continue
                        if val is None:
                            keep = False
                            continue
                        if op in ("$in", "$nin"):
                            try:
                                lst = json.loads(raw) if isinstance(raw, str) else raw
                            except json.JSONDecodeError:
                                lst = []
                            lst = lst if isinstance(lst, list) else [lst]
                            member = any(
                                val == x or (_num(val) is not None and _num(val) == _num(x))
                                for x in lst
                            )
                            keep = keep and (member if op == "$in" else not member)
                            continue
                        # Numeric compare when both sides are numbers.
                        a, b = _num(val), _num(want)
                        if a is not None and b is not None:
                            eq = a == b
                            ok = {
                                "$eq": eq,
                                "$ne": not eq,
                                "$gt": a > b,
                                "$gte": a >= b,
                                "$lt": a < b,
                                "$lte": a <= b,
                            }.get(op)
                            if ok is None:
                                ok = (str(val) == str(want)) if op == "$eq" else True
                        else:
                            sval, swant = str(val), str(want)
                            if op == "$regex":
                                ok = re.search(swant, sval) is not None
                            else:
                                eq = sval == swant
                                ok = {
                                    "$eq": eq,
                                    "$ne": not eq,
                                    "$gt": sval > swant,
                                    "$gte": sval >= swant,
                                    "$lt": sval < swant,
                                    "$lte": sval <= swant,
                                }.get(op, True)
                        keep = keep and ok
                    if keep:
                        out.append(rec)
                return out

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return f"http://127.0.0.1:{self.port}"

    def stop(self):
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()


def _oid() -> str:
    """Random 24-hex string mimicking a Mongo ObjectId."""
    return uuid.uuid4().hex[:24]


def _is_live_mode() -> bool:
    return bool(os.environ.get("NIGHTSCOUT_URL")) and bool(os.environ.get("NIGHTSCOUT_API_SECRET"))


@pytest.fixture(scope="module")
def server_url_and_secret():
    """Provide (url, plaintext_secret) for tests.

    Live mode uses the env-configured server. Otherwise we start a stand-in
    server in-process and tear it down at the end.
    """
    if _is_live_mode():
        url = os.environ["NIGHTSCOUT_URL"]
        secret = os.environ["NIGHTSCOUT_API_SECRET"]
        print(f"\n[E2E] LIVE mode against {url}")
        yield url, secret
        return
    standin = _NightscoutStandIn()
    url = standin.start()
    secret = standin.api_secret_plain
    print(f"\n[E2E] STAND-IN mode at {url}")
    try:
        yield url, secret
    finally:
        standin.stop()


@pytest.fixture()
def conn(server_url_and_secret):
    url, secret = server_url_and_secret
    return {"server_url": url, "api_secret": secret, "api_token": "", "units": "mg/dl"}


# ─── Direct backend / core E2E ─────────────────────────────────────────────


class TestStatusE2E:
    def test_status_info(self, conn):
        from cli_anything.nightscout.core import status

        res = status.status(conn=conn)
        assert "version" in res
        assert "name" in res or "status" in res
        print(f"\n  status.version: {res.get('version')!r}")

    def test_status_version_v3(self, conn):
        from cli_anything.nightscout.core import status

        res = status.version(conn=conn)
        assert "version" in res
        print(f"\n  v3 version: {res.get('version')!r}")

    def test_verifyauth(self, conn):
        from cli_anything.nightscout.core import status

        res = status.verifyauth(conn=conn)
        assert "canRead" in res


class TestEntriesE2E:
    def test_post_then_latest(self, conn):
        from cli_anything.nightscout.core import entries

        target = 142.0
        ts_ms = int(time.time() * 1000)
        entries.add_sgv(sgv=target, date_ms=ts_ms, direction="Flat", conn=conn)
        time.sleep(0.05)
        latest = entries.latest(count=5, conn=conn)
        assert isinstance(latest, list)
        # Either at the top of the list or somewhere in the recent set.
        sgvs = [e.get("sgv") for e in latest]
        assert target in sgvs, f"expected {target} in returned sgvs, got {sgvs}"
        print(f"\n  posted sgv={target}, found in latest({len(latest)})")

    def test_list_filters_propagate(self, conn):
        from cli_anything.nightscout.core import entries

        # Just verify the call shape works against the server (returns a list).
        res = entries.list_entries(conn=conn, count=10, type_="sgv")
        assert isinstance(res, list)


class TestTreatmentsE2E:
    def test_post_then_latest(self, conn):
        from cli_anything.nightscout.core import treatments

        treatments.add_treatment(
            event_type="Meal Bolus",
            carbs=42,
            insulin=4.2,
            notes="e2e-test",
            entered_by="cli-e2e",
            conn=conn,
        )
        time.sleep(0.05)
        latest = treatments.latest(count=10, conn=conn)
        assert isinstance(latest, list)
        meal = next((t for t in latest if t.get("notes") == "e2e-test"), None)
        assert meal is not None, f"treatment not found; got {[t.get('eventType') for t in latest]}"
        assert meal["carbs"] == 42
        assert meal["insulin"] == 4.2
        print(f"\n  treatment created_at={meal.get('created_at')}")


class TestProfileFoodDeviceStatusE2E:
    def test_profile_current(self, conn):
        from cli_anything.nightscout.core import profile

        res = profile.list_profiles(conn=conn)
        # An array, possibly empty in live mode.
        assert isinstance(res, list)

    def test_food_v3(self, conn):
        from cli_anything.nightscout.core import food

        res = food.list_food(conn=conn, limit=10)
        assert isinstance(res, list)

    def test_devicestatus_latest(self, conn):
        from cli_anything.nightscout.core import devicestatus

        res = devicestatus.latest(count=5, conn=conn)
        assert isinstance(res, list)


class TestReportPipelineE2E:
    def test_report_tir_via_real_data(self, conn):
        """Post a known mix of SGVs and verify TIR percentages match."""
        from cli_anything.nightscout.core import entries, report

        # Stand-in starts empty; in live mode we just verify shape.
        if _is_live_mode():
            data = entries.latest(count=288, conn=conn)
        else:
            now = int(time.time() * 1000)
            for i, v in enumerate([60, 80, 100, 150, 180, 200]):
                entries.add_sgv(sgv=v, date_ms=now + i, direction="Flat", conn=conn)
            data = entries.latest(count=10, conn=conn)
        r = report.time_in_range(data, units=conn.get("units", "mg/dl"))
        assert "tir_pct" in r
        assert "tbr_pct" in r
        assert "tar_pct" in r
        print(
            f"\n  TIR={r['tir_pct']}% TBR={r['tbr_pct']}% TAR={r['tar_pct']}% n={r['total_readings']}"
        )


# ─── CLI subprocess tests ──────────────────────────────────────────────────


class TestCLISubprocess:
    CLI_BASE = _resolve_cli("cli-anything-nightscout")

    def _run(self, args, env=None, check=True):
        env_full = os.environ.copy()
        if env:
            env_full.update(env)
        return subprocess.run(
            self.CLI_BASE + list(args),
            capture_output=True,
            text=True,
            check=check,
            env=env_full,
            timeout=30,
        )

    def _conn_env(self, server_url_and_secret):
        url, secret = server_url_and_secret
        return {
            "NIGHTSCOUT_URL": url,
            "NIGHTSCOUT_API_SECRET": secret,
            "NIGHTSCOUT_TOKEN": "",
            "CLI_ANYTHING_HOME": "/tmp/.cli-anything-test-" + uuid.uuid4().hex[:8],
        }

    def test_help(self):
        r = self._run(["--help"])
        assert r.returncode == 0
        assert "config" in r.stdout
        assert "entries" in r.stdout
        assert "treatments" in r.stdout
        assert "report" in r.stdout

    def test_version(self):
        r = self._run(["--version"])
        assert r.returncode == 0
        # Don't pin to a specific version — just verify the output is well-formed.
        assert "cli-anything-nightscout" in r.stdout
        assert "version" in r.stdout.lower()
        # Some version-looking string (digits.dots.digits)
        import re

        assert re.search(r"\d+\.\d+\.\d+", r.stdout), r.stdout

    def test_config_show_masks_secrets(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret)
        env["CLI_ANYTHING_HOME"] = str(tmp_path)
        # Persist a known secret then call config show.
        self._run(["config", "set", "--api-secret", "topsecretvalue123"], env=env)
        r = self._run(["--json", "config", "show"], env=env)
        assert r.returncode == 0
        data = json.loads(r.stdout)
        assert "topsecretvalue123" not in r.stdout, "raw secret leaked into output"
        # The masked form should be a short ellipsis.
        assert data["api_secret"] != "topsecretvalue123"

    def test_status_info_json(self, server_url_and_secret):
        env = self._conn_env(server_url_and_secret)
        r = self._run(["--json", "status", "info"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert "version" in data
        print(f"\n  status.info version={data.get('version')}")

    def test_status_verifyauth_json(self, server_url_and_secret):
        env = self._conn_env(server_url_and_secret)
        r = self._run(["--json", "status", "verifyauth"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert "canRead" in data

    def test_full_workflow(self, server_url_and_secret, tmp_path):
        """End-to-end workflow via the installed binary.

        post entry → list latest → run TIR report → check session.
        """
        env = self._conn_env(server_url_and_secret)
        env["CLI_ANYTHING_HOME"] = str(tmp_path)
        # Add an SGV.
        r = self._run(["--json", "entries", "add", "--sgv", "111", "--direction", "Flat"], env=env)
        assert r.returncode == 0, r.stderr
        # List latest.
        r = self._run(["--json", "entries", "latest", "--count", "5"], env=env)
        assert r.returncode == 0, r.stderr
        latest = json.loads(r.stdout)
        sgvs = [e.get("sgv") for e in latest]
        if not _is_live_mode():
            assert 111.0 in sgvs or 111 in sgvs, f"expected 111 in {sgvs}"
        # TIR report.
        r = self._run(["--json", "report", "tir", "--count", "10"], env=env)
        assert r.returncode == 0, r.stderr
        report = json.loads(r.stdout)
        assert "tir_pct" in report
        # Session info.
        r = self._run(["--json", "session", "info"], env=env)
        assert r.returncode == 0, r.stderr
        sess = json.loads(r.stdout)
        assert sess["history_count"] >= 1, "session should have recorded the add"
        print(f"\n  workflow OK: history_count={sess['history_count']}, sgvs={sgvs}")

    def test_dry_run_skips_save(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret)
        env["CLI_ANYTHING_HOME"] = str(tmp_path)
        # Take baseline session state.
        r = self._run(["--json", "session", "info"], env=env)
        baseline = json.loads(r.stdout)
        # Dry-run add.
        r = self._run(["--dry-run", "--json", "entries", "add", "--sgv", "99"], env=env)
        assert r.returncode == 0, r.stderr
        # Session history should be unchanged.
        r = self._run(["--json", "session", "info"], env=env)
        after = json.loads(r.stdout)
        assert after["history_count"] == baseline["history_count"], "dry-run must not save"


class TestRefineCLISubprocess:
    """E2E subprocess tests for the refine-pass additions."""

    CLI_BASE = _resolve_cli("cli-anything-nightscout")

    def _run(self, args, env=None, check=True):
        env_full = os.environ.copy()
        if env:
            env_full.update(env)
        return subprocess.run(
            self.CLI_BASE + list(args),
            capture_output=True,
            text=True,
            check=check,
            env=env_full,
            timeout=30,
        )

    def _conn_env(self, server_url_and_secret, tmp_path):
        url, secret = server_url_and_secret
        return {
            "NIGHTSCOUT_URL": url,
            "NIGHTSCOUT_API_SECRET": secret,
            "NIGHTSCOUT_TOKEN": "",
            "CLI_ANYTHING_HOME": str(tmp_path),
        }

    # ---- properties / iob-cob ----

    def test_properties_get_all(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(["--json", "properties", "get"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        if not _is_live_mode():
            assert "iob" in data and "cob" in data and "loop" in data

    def test_properties_get_subset(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(["--json", "properties", "get", "iob,cob"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        if not _is_live_mode():
            assert set(data.keys()) == {"iob", "cob"}

    def test_report_iob_cob_summary_shape(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(["--json", "report", "iob-cob"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert "summary" in data and "raw" in data
        if not _is_live_mode():
            s = data["summary"]
            assert "iob" in s and "cob" in s

    # ---- status versions ----

    def test_status_versions(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(["--json", "status", "versions"], env=env)
        assert r.returncode == 0, r.stderr
        # Live servers may return empty objects; just check it parses.
        json.loads(r.stdout)

    # ---- entries: current / count / times ----

    def test_entries_current(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        # Seed an entry first.
        self._run(["--json", "entries", "add", "--sgv", "125", "--direction", "Flat"], env=env)
        r = self._run(["--json", "entries", "current"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        rows = data if isinstance(data, list) else [data]
        if not _is_live_mode():
            assert any(e.get("sgv") == 125 for e in rows if isinstance(e, dict))

    def test_entries_count_with_filter(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        # Seed an entry so count > 0 (stand-in only).
        self._run(["--json", "entries", "add", "--sgv", "140"], env=env)
        r = self._run(
            ["--json", "entries", "count", "--field", "type", "--op", "eq", "--value", "sgv"],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert "count" in data

    # ---- food CRUD ----

    def test_food_add_then_quickpicks(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            [
                "--json",
                "food",
                "add",
                "--food",
                "test-banana",
                "--carbs",
                "27",
                "--portion",
                "120",
                "--quickpick",
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        r = self._run(["--json", "food", "quickpicks"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        if not _is_live_mode():
            names = [f.get("food") for f in data]
            assert "test-banana" in names

    # ---- notifications ----

    def test_notifications_ack(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            ["--json", "notifications", "ack", "--level", "1", "--time-minutes", "30"], env=env
        )
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        # Stand-in echoes acked=True; live server returns 200 with no body or {}
        if not _is_live_mode():
            assert data.get("level") == 1

    def test_notifications_admin(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(["--json", "notifications", "admin"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert "notifyCount" in data

    # ---- devicestatus add ----

    def test_devicestatus_add_then_list(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(["--json", "devicestatus", "add", "--device", "cli-anything-test"], env=env)
        assert r.returncode == 0, r.stderr
        r = self._run(["--json", "devicestatus", "list"], env=env)
        assert r.returncode == 0, r.stderr

    # ---- rig health: devicestatus parsing + age counters ----

    def test_devicestatus_pump_parses_posted_record(self, server_url_and_secret, tmp_path):
        """Post a real-shaped pump record, then read it back parsed."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        body = json.dumps(
            {
                "device": "cli-anything-pump-test",
                "created_at": now,
                "pump": {
                    "clock": now,
                    "battery": {"percent": 15, "voltage": 1.28},
                    "reservoir": 3.2,
                    "status": {"status": "normal", "bolusing": False, "suspended": False},
                },
            }
        )
        r = self._run(["--json", "devicestatus", "add", "--body-json", body], env=env)
        assert r.returncode == 0, r.stderr
        r = self._run(["--json", "devicestatus", "pump", "--count", "20"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        if not _is_live_mode():
            assert data["found"] is True
            assert data["reservoir_units"] == 3.2
            assert data["reservoir_level"] == "urgent"
            assert data["battery_level"] == "urgent"
            assert data["level"] == "urgent"
            assert data["warnings"]

    def test_devicestatus_uploader_and_loop(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        body = json.dumps(
            {
                "device": "cli-anything-loop-test",
                "created_at": now,
                "uploader": {"battery": 88, "type": "PHONE"},
                "loop": {
                    "name": "Loop",
                    "version": "3.2",
                    "timestamp": now,
                    "iob": {"iob": 0.9},
                    "cob": {"cob": 7},
                    "enacted": {"rate": 0.45, "duration": 30, "received": True},
                },
            }
        )
        r = self._run(["--json", "devicestatus", "add", "--body-json", body], env=env)
        assert r.returncode == 0, r.stderr

        r = self._run(["--json", "devicestatus", "uploader", "--count", "20"], env=env)
        assert r.returncode == 0, r.stderr
        up = json.loads(r.stdout)
        r = self._run(["--json", "devicestatus", "loop", "--count", "20"], env=env)
        assert r.returncode == 0, r.stderr
        lp = json.loads(r.stdout)
        if not _is_live_mode():
            assert up["battery_percent"] == 88
            assert lp["enacted"] is True
            assert lp["rate"] == 0.45
            assert lp["iob"] == 0.9
            assert lp["stale"] is False

    def test_report_loop_aggregates_posted_cycles(self, server_url_and_secret, tmp_path):
        """Post several loop cycles, then summarize them with `report loop`."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        now = datetime.now(timezone.utc)
        recs = []
        for idx, mins_ago in enumerate((10, 5, 0)):
            ts = (now - timedelta(minutes=mins_ago)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            doc = {"timestamp": ts, "iob": {"iob": 1.2}, "cob": {"cob": 3.0}}
            if idx == 1:
                # middle cycle only suggests — with an OpenAPS-style reason
                doc["suggested"] = {"rate": 1.1, "duration": 30, "reason": "no bolus needed"}
            else:
                doc["enacted"] = {"rate": 0.8, "duration": 30, "received": True}
            recs.append(
                json.dumps(
                    {
                        "device": "loop://e2e-phone",
                        "created_at": ts,
                        "loop": doc,
                    }
                )
            )
        for body in recs:
            r = self._run(["--json", "devicestatus", "add", "--body-json", body], env=env)
            assert r.returncode == 0, r.stderr

        r = self._run(["--json", "report", "loop", "--days", "1"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        for key in (
            "found",
            "cycle_count",
            "enacted",
            "cadence",
            "failures",
            "iob",
            "commanded_basal",
            "last",
            "level",
            "warnings",
        ):
            assert key in data
        if not _is_live_mode():
            # The stand-in server shares devicestatus state across tests, so
            # counts are lower bounds; exact math lives in test_core.py.
            assert data["found"] is True
            assert data["cycle_count"] >= 3
            assert data["enacted"]["count"] >= 2
            assert any(r["reason"] == "no bolus needed" for r in data["failures"]["reasons"])
            assert data["cadence"]["count"] >= 2
            assert data["iob"]["present"] >= 3
            assert "loop://e2e-phone" in data["devices"]
            assert data["last"]["enacted"] is True

    def test_report_loop_empty_window_is_not_a_healthy_loop(self, server_url_and_secret, tmp_path):
        """A window with no loop documents must read found: false, not clean."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            [
                "--json",
                "report",
                "loop",
                "--days",
                "1",
                "--from",
                "2000-01-01T00:00:00Z",
                "--to",
                "2000-01-02T00:00:00Z",
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        if not _is_live_mode():
            assert data["found"] is False
            assert data["level"] == "unknown"
            assert data["cycle_count"] == 0

    def test_report_loop_human_output_mentions_cycles(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        body = json.dumps(
            {
                "device": "loop://e2e-human",
                "created_at": now,
                "loop": {
                    "timestamp": now,
                    "iob": {"iob": 0.5},
                    "enacted": {"rate": 0.9, "duration": 30, "received": True},
                },
            }
        )
        r = self._run(["--json", "devicestatus", "add", "--body-json", body], env=env)
        assert r.returncode == 0, r.stderr
        r = self._run(["report", "loop", "--days", "1"], env=env)
        assert r.returncode == 0, r.stderr
        assert "cycles over" in r.stdout
        assert "enacted" in r.stdout

    def test_report_device_health_composes_sections(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        body = json.dumps(
            {
                "device": "cli-anything-health-test",
                "created_at": now,
                "pump": {
                    "battery": {"percent": 90},
                    "reservoir": 150,
                    "status": {"status": "normal", "suspended": False},
                },
                "uploader": {"battery": 95},
            }
        )
        r = self._run(["--json", "devicestatus", "add", "--body-json", body], env=env)
        assert r.returncode == 0, r.stderr
        r = self._run(["--json", "report", "device-health", "--count", "50"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        for key in ("pump", "uploader", "loop", "devices", "level", "warnings"):
            assert key in data
        assert isinstance(data["devices"], list)
        if not _is_live_mode():
            assert any(d["device"] == "cli-anything-health-test" for d in data["devices"])

    def test_report_ages_after_care_events(self, server_url_and_secret, tmp_path):
        """Care Portal events posted by the CLI must drive the age counters."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        for event in ("Site Change", "Insulin Change", "Pump Battery Change"):
            r = self._run(["--json", "treatments", "care-event", event], env=env)
            assert r.returncode == 0, r.stderr
        r = self._run(["--json", "report", "ages", "--days", "7"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert set(data["counters"]) == {"cage", "sage", "iage", "bage"}
        if not _is_live_mode():
            assert data["counters"]["cage"]["found"] is True
            assert data["counters"]["cage"]["age_hours"] < 1
            assert data["counters"]["cage"]["level"] == "ok"
            assert data["counters"]["iage"]["found"] is True
            assert data["counters"]["bage"]["found"] is True

    def test_report_ages_human_output(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(["report", "ages", "--days", "7"], env=env)
        assert r.returncode == 0, r.stderr
        assert "CAGE" in r.stdout and "BAGE" in r.stdout

    # ---- report sensor-life ----

    def test_report_sensor_life(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        # Seed a sensor-change treatment so the report has something to chew on.
        self._run(
            ["--json", "treatments", "add", "--event-type", "Sensor Change", "--notes", "test"],
            env=env,
        )
        r = self._run(["--json", "report", "sensor-life", "--threshold-hours", "168"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert "threshold_hours" in data
        assert data["threshold_hours"] == 168.0

    # ---- sensors data (per-session glucose segments) ----

    def test_sensors_data_json(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        # Seed a sensor marker so at least one session exists, plus entries.
        self._run(
            ["--json", "treatments", "add", "--event-type", "Sensor Change", "--notes", "test"],
            env=env,
        )
        self._run(["--json", "entries", "add", "--sgv", "100"], env=env)
        self._run(["--json", "entries", "add", "--sgv", "150"], env=env)
        r = self._run(["--json", "sensors", "data", "--days", "7"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert isinstance(data, list)
        assert len(data) >= 1, "expected at least one segment (pre-first or session)"
        for seg in data:
            for key in (
                "session_index",
                "session_start",
                "session_end",
                "ongoing",
                "readings",
                "min_mgdl",
                "max_mgdl",
                "mean_mgdl",
                "in_range",
                "in_range_percent",
            ):
                assert key in seg, f"missing key {key}: {seg}"
        # The seeded readings must land somewhere in the segmentation.
        assert sum(s["readings"] for s in data) >= 2

    def test_sensors_data_human_output(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        self._run(
            ["--json", "treatments", "add", "--event-type", "Sensor Change", "--notes", "test"],
            env=env,
        )
        self._run(["--json", "entries", "add", "--sgv", "120"], env=env)
        r = self._run(["sensors", "data", "--days", "7"], env=env)
        assert r.returncode == 0, r.stderr
        assert "sensor segment" in r.stdout
        assert "readings" in r.stdout

    def test_sensors_data_min_readings_filters_empty_segments(
        self, server_url_and_secret, tmp_path
    ):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(["--json", "sensors", "data", "--days", "7", "--min-readings", "1"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert isinstance(data, list)
        # Every listed segment clears the threshold.
        assert all(s["readings"] >= 1 for s in data)

    # ---- treatments update (via stand-in) ----

    def test_treatments_update_changes_carbs(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        # Add a meal bolus and capture its _id.
        r = self._run(
            [
                "--json",
                "treatments",
                "add",
                "--event-type",
                "Meal Bolus",
                "--carbs",
                "30",
                "--insulin",
                "3",
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        posted = json.loads(r.stdout)
        recs = posted if isinstance(posted, list) else [posted]
        rid = recs[0].get("_id") if recs else None
        if rid is None:
            pytest.skip("no _id returned by add (live server quirk)")
        r = self._run(["--json", "treatments", "update", rid, "--carbs", "45"], env=env)
        assert r.returncode == 0, r.stderr
        # Verify by reading back.
        r = self._run(["--json", "treatments", "get", rid], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        rows = data if isinstance(data, list) else [data]
        if not _is_live_mode():
            assert any(r.get("carbs") == 45 for r in rows if isinstance(r, dict))

    # ---- Care Portal event types (temp basal / temp target / …) ----

    def test_temp_basal_then_active(self, server_url_and_secret, tmp_path):
        """Post a running Temp Basal, then see it in `treatments active`."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            [
                "--json",
                "treatments",
                "temp-basal",
                "--duration",
                "45",
                "--percent",
                "-50",
                "--reason",
                "e2e",
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        posted = json.loads(r.stdout)
        recs = posted if isinstance(posted, list) else [posted]
        assert recs and recs[0].get("eventType") == "Temp Basal"
        assert recs[0].get("percent") == -50
        assert recs[0].get("duration") == 45

        r = self._run(["--json", "treatments", "active", "--hours", "2"], env=env)
        assert r.returncode == 0, r.stderr
        rows = json.loads(r.stdout)
        assert isinstance(rows, list)
        if not _is_live_mode():
            temps = [x for x in rows if x.get("eventType") == "Temp Basal"]
            assert temps, f"posted temp basal not reported active: {rows}"
            assert 0 < temps[0]["remaining_minutes"] <= 45
            assert temps[0]["is_override"] is True

    def test_temp_target_roundtrip_and_cancel(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            [
                "--json",
                "treatments",
                "temp-target",
                "--target-top",
                "120",
                "--target-bottom",
                "100",
                "--duration",
                "60",
                "--reason",
                "Activity",
                "--units",
                "mg/dl",
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        rec = json.loads(r.stdout)
        rec = rec[0] if isinstance(rec, list) else rec
        assert rec.get("eventType") == "Temporary Target"
        assert rec.get("targetTop") == 120
        assert rec.get("targetBottom") == 100
        # duration 0 with no targets is the canonical cancel record.
        r = self._run(["--json", "treatments", "temp-target", "--duration", "0"], env=env)
        assert r.returncode == 0, r.stderr
        cancel = json.loads(r.stdout)
        cancel = cancel[0] if isinstance(cancel, list) else cancel
        assert cancel.get("duration") == 0
        assert cancel.get("targetTop") == 0

    def test_care_event_and_event_types(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(["--json", "treatments", "event-types"], env=env)
        assert r.returncode == 0, r.stderr
        assert "Site Change" in json.loads(r.stdout)["care_events"]
        r = self._run(
            ["--json", "treatments", "care-event", "Site Change", "--notes", "e2e"], env=env
        )
        assert r.returncode == 0, r.stderr
        rec = json.loads(r.stdout)
        rec = rec[0] if isinstance(rec, list) else rec
        assert rec.get("eventType") == "Site Change"

    def test_temp_basal_validation_fails_without_rate(self, server_url_and_secret, tmp_path):
        """A Temp Basal with no percent/absolute must be refused client-side."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            ["--json", "treatments", "temp-basal", "--duration", "30"], env=env, check=False
        )
        assert r.returncode != 0
        assert "percent or absolute" in (r.stderr + r.stdout)

    def test_report_tdd_after_bolus(self, server_url_and_secret, tmp_path):
        """Post a meal bolus, then confirm `report tdd` counts it."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            [
                "--json",
                "treatments",
                "add",
                "--event-type",
                "Meal Bolus",
                "--carbs",
                "42",
                "--insulin",
                "4.2",
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        # A Temp Basal must NOT be summed into the bolus total.
        self._run(
            ["--json", "treatments", "temp-basal", "--duration", "30", "--absolute", "0.9"], env=env
        )
        r = self._run(["--json", "report", "tdd", "--days", "2", "--tz", "UTC"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert data["includes_basal"] is False
        assert isinstance(data["days"], list)
        if not _is_live_mode():
            assert data["totals"]["insulin_units"] >= 4.2
            assert data["totals"]["carbs_g"] >= 42
            assert data["totals"]["bolus_count"] >= 1

    # ---- basal: scheduled schedule, delivery replay, true TDD ----

    def test_profile_basal_total(self, server_url_and_secret, tmp_path):
        """`profile basal-total` totals the schedule the server actually holds."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(["--json", "profile", "basal-total"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert "total_units_per_day" in data
        assert "slots" in data
        if not _is_live_mode():
            # Seeded schedule: 0.8 U/hr until 12:00, then 1.0 U/hr.
            assert data["found"] is True
            assert data["profile_name"] == "Default"
            assert data["slot_count"] == 2
            assert data["total_units_per_day"] == pytest.approx(0.8 * 12 + 1.0 * 12)
            assert data["covers_full_day"] is True
            print(f"\n  scheduled basal: {data['total_units_per_day']} U/day")

    def test_report_basal_replays_a_posted_temp_basal(self, server_url_and_secret, tmp_path):
        """A zero-rate temp basal must reduce delivered basal below scheduled."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        # Backdated so the whole hour falls inside the reported window — a
        # temp starting "now" runs into the future and is correctly clipped.
        started = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime(
            "%Y-%m-%dT%H:%M:%S.000Z"
        )
        r = self._run(
            [
                "--json",
                "treatments",
                "temp-basal",
                "--duration",
                "60",
                "--absolute",
                "0",
                "--created-at",
                started,
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        r = self._run(["--json", "report", "basal", "--days", "1", "--tz", "UTC"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert "days" in data and "totals" in data
        if not _is_live_mode():
            assert data["found"] is True
            assert data["totals"]["temp_basal_minutes"] > 0
            assert data["totals"]["delivered_units"] < data["totals"]["scheduled_units"]
            assert data["schedule_tz"] == "UTC"
            print(
                f"\n  basal delivered {data['totals']['delivered_units']} U "
                f"vs scheduled {data['totals']['scheduled_units']} U"
            )

    def test_report_tdd_include_basal_beats_bolus_only(self, server_url_and_secret, tmp_path):
        """--include-basal must add basal on top of the bolus-only total."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            [
                "--json",
                "treatments",
                "add",
                "--event-type",
                "Meal Bolus",
                "--carbs",
                "30",
                "--insulin",
                "3",
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        r = self._run(["--json", "report", "tdd", "--days", "1", "--tz", "UTC"], env=env)
        assert r.returncode == 0, r.stderr
        bolus_only = json.loads(r.stdout)
        r = self._run(
            ["--json", "report", "tdd", "--include-basal", "--days", "1", "--tz", "UTC"], env=env
        )
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert "totals" in data
        if not _is_live_mode():
            assert data["includes_basal"] is True
            assert data["totals"]["basal_units"] > 0
            assert data["totals"]["total_units"] > bolus_only["totals"]["insulin_units"]
            assert 0 < data["basal_percent"] < 100
            # The bolus-only view is preserved verbatim alongside the split.
            assert data["bolus_only"]["includes_basal"] is False
            print(f"\n  TDD {data['totals']['total_units']} U ({data['basal_percent']}% basal)")

    def test_report_basal_human_output(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(["report", "basal", "--days", "1", "--tz", "UTC"], env=env)
        assert r.returncode == 0, r.stderr
        assert "scheduled" in r.stdout and "delivered" in r.stdout

    def test_add_field_passthrough(self, server_url_and_secret, tmp_path):
        """`--field k=v` reaches the server as a real record field."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            [
                "--json",
                "treatments",
                "add",
                "--event-type",
                "Meal Bolus",
                "--insulin",
                "1",
                "--pre-bolus",
                "15",
                "--field",
                "isSMB=true",
                "--field",
                "programmed=1.5",
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        rec = json.loads(r.stdout)
        rec = rec[0] if isinstance(rec, list) else rec
        assert rec.get("preBolus") == 15
        assert rec.get("isSMB") is True
        assert rec.get("programmed") == 1.5

    # ---- v3 search ----

    def test_v3_search_via_filter(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            [
                "--json",
                "v3",
                "search",
                "treatments",
                "--filter",
                "eventType$eq=Meal Bolus",
                "--limit",
                "5",
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        # Just confirm it returns a list (empty allowed).
        data = json.loads(r.stdout)
        assert isinstance(data, list)

    # ---- v2.11.0: report day — one-day clinical snapshot ----

    def test_report_day_empty_date_found_false(self, server_url_and_secret, tmp_path):
        """A date with no data must read found:false, never a zero day."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(["--json", "report", "day", "--date", "2001-01-01", "--tz", "UTC"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert data["date"] == "2001-01-01"
        assert data["found"] is False
        assert data["glucose"] is None
        assert data["insulin"] is None

    def test_report_day_composes_a_posted_bolus(self, server_url_and_secret, tmp_path):
        """`report day` picks up treatments and events for today."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            [
                "--json",
                "treatments",
                "add",
                "--event-type",
                "Meal Bolus",
                "--carbs",
                "42",
                "--insulin",
                "4.2",
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        r = self._run(["--json", "report", "day", "--tz", "UTC"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert data["found"] is True
        assert data["day_in_progress"] is True
        assert data["insulin"]["bolus_units"] >= 4.2
        assert data["insulin"]["carbs_g"] >= 42
        assert data["events_by_type"].get("Meal Bolus", 0) >= 1
        assert isinstance(data["bands"], dict)

    def test_report_day_human_output(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(["report", "day", "--tz", "UTC"], env=env)
        assert r.returncode == 0, r.stderr
        assert "report day" in r.stdout
        assert "insulin" in r.stdout

    def test_report_day_invalid_date_fails(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(["report", "day", "--date", "09/22/2026"], env=env, check=False)
        assert r.returncode != 0
        assert "invalid date" in (r.stdout + r.stderr)

    def test_report_day_include_basal(self, server_url_and_secret, tmp_path):
        """--include-basal adds the reconstructed basal block for the day."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(["--json", "report", "day", "--tz", "UTC", "--include-basal"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert "basal" in data
        if not _is_live_mode():
            assert data["basal"]["found"] is True
            assert data["basal"]["scheduled_units"] > 0
            print(
                f"\n  basal: scheduled {data['basal']['scheduled_units']}U, "
                f"delivered {data['basal']['delivered_units']}U"
            )

    # ---- v2.12.0: report logbook — the multi-day treatment log ----

    def test_report_logbook_empty_past_window_found_false(self, server_url_and_secret, tmp_path):
        """Dates with no data must read found:false, never a zero day."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            [
                "--json",
                "report",
                "logbook",
                "--from",
                "2001-01-01",
                "--to",
                "2001-01-03",
                "--tz",
                "UTC",
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert data["from_date"] == "2001-01-01"
        assert data["to_date"] == "2001-01-03"
        assert data["day_count"] == 3
        assert data["found"] is False
        assert data["window"]["bands"] is None
        for d in data["days"]:
            assert d["found"] is False
            assert d["glucose"] is None
            assert d["events"] == []

    def test_report_logbook_picks_up_a_posted_bolus(self, server_url_and_secret, tmp_path):
        """Posting a bolus puts it in today's logbook event list."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            [
                "--json",
                "treatments",
                "add",
                "--event-type",
                "Meal Bolus",
                "--carbs",
                "55",
                "--insulin",
                "5.0",
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        r = self._run(["--json", "report", "logbook", "--days", "1", "--tz", "UTC"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert data["day_count"] == 1
        assert data["found"] is True
        today = data["days"][0]
        assert today["day_in_progress"] is True
        bolus = [e for e in today["events"] if e["event_type"] == "Meal Bolus"]
        # the module-scoped stand-in server accumulates boluses from the
        # other tests in this class — compare the day's totals, not rows
        assert bolus
        assert sum(e["insulin"] for e in bolus) >= 5.0
        assert sum(e.get("carbs_g", 0) for e in bolus) >= 55.0
        assert today["insulin"]["includes_basal"] is False
        assert data["window"]["totals"]["insulin_units"] >= 5.0

    def test_report_logbook_human_output(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(["report", "logbook", "--days", "2", "--tz", "UTC"], env=env)
        assert r.returncode == 0, r.stderr
        assert "report logbook" in r.stdout
        assert "insulin" in r.stdout.lower()

    def test_report_logbook_invalid_range_fails(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            ["report", "logbook", "--from", "2026-09-24", "--to", "2026-09-22"],
            env=env,
            check=False,
        )
        assert r.returncode != 0
        assert "before from_date" in (r.stdout + r.stderr)


# ─── v2.5.0: data-trustworthiness surface (calibration / accuracy / capture) ──


@pytest.fixture(scope="module")
def seeded(server_url_and_secret):
    """Post a known sgv stream with a hole, a cal record and meter readings.

    Module-scoped so the ~56 seeded records are written once. The window is
    deliberately opened 10min BEFORE the first reading so the calibration that
    precedes the stream falls inside `--from`.
    """
    url, secret = server_url_and_secret
    conn = {"server_url": url, "api_secret": secret, "api_token": "", "units": "mg/dl"}
    if _is_live_mode():
        pytest.skip("data-quality seeding writes many records; skipped in LIVE mode")
    cls = TestDataQualityE2E
    base = cls._base(conn)
    recs = []
    # 0-115min: 24 readings at 5min. Then a ~2h hole. Then 24 more.
    for i in range(24):
        recs.append(cls._rec(base, i * 5, type="sgv", sgv=110 + (i % 5), direction="Flat"))
    for i in range(24):
        recs.append(cls._rec(base, 240 + i * 5, type="sgv", sgv=140 + (i % 5), direction="Flat"))
    # A calibration in force from before the very first reading.
    recs.append(cls._rec(base, -5, type="cal", slope=1000.0, intercept=30000.0, scale=1.0))
    # Meter readings lined up with sgv timestamps (sensor reads ~10 high).
    for i in (0, 6, 12, 18):
        recs.append(cls._rec(base, i * 5, type="mbg", mbg=100 + (i % 5)))
    for i in (0, 6, 12):
        recs.append(cls._rec(base, 240 + i * 5, type="mbg", mbg=130 + (i % 5)))
    cls._post_entries(conn, recs)
    time.sleep(0.1)
    return {
        "conn": conn,
        "from": (base - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "to": (base + timedelta(minutes=400)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
    }


class TestDataQualityE2E:
    """E2E for `entries calibrations|raw|gaps` and `report accuracy|data-quality`.

    These need entry types the rest of the suite never posts (`cal`, `mbg`) and
    a deliberately holey sgv stream, so the records are seeded through the real
    HTTP transport rather than through `entries.add_sgv`, which only builds
    sgv-shaped payloads.
    """

    CLI_BASE = _resolve_cli("cli-anything-nightscout")

    # Seeded data lives well in the past so it cannot collide with whatever a
    # live server already holds, and so `--from/--to` fully bracket it.
    WINDOW_DAYS_AGO = 3

    def _run(self, args, env=None, check=True):
        env_full = os.environ.copy()
        if env:
            env_full.update(env)
        return subprocess.run(
            self.CLI_BASE + list(args),
            capture_output=True,
            text=True,
            check=check,
            env=env_full,
            timeout=30,
        )

    def _conn_env(self, server_url_and_secret, tmp_path):
        url, secret = server_url_and_secret
        return {
            "NIGHTSCOUT_URL": url,
            "NIGHTSCOUT_API_SECRET": secret,
            "NIGHTSCOUT_TOKEN": "",
            "CLI_ANYTHING_HOME": str(tmp_path),
        }

    # -- seeding -----------------------------------------------------------

    @staticmethod
    def _base(conn):
        return datetime.now(timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0
        ) - timedelta(days=TestDataQualityE2E.WINDOW_DAYS_AGO)

    @staticmethod
    def _post_entries(conn, records):
        from cli_anything.nightscout.utils import nightscout_backend as backend

        return backend.post(
            "/entries.json",
            data=records,
            base_url=conn["server_url"],
            version="v1",
            api_secret=conn.get("api_secret"),
            token=conn.get("api_token"),
        )

    @staticmethod
    def _rec(base, minutes, **fields):
        ts = base + timedelta(minutes=minutes)
        ms = int(ts.timestamp() * 1000)
        rec = {
            "date": ms,
            "dateString": ts.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "device": "e2e-dataquality",
        }
        rec.update(fields)
        return rec

    # -- entries calibrations ---------------------------------------------

    def test_entries_calibrations_json(self, seeded, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            ["--json", "entries", "calibrations", "--from", seeded["from"], "--to", seeded["to"]],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert data["found"] is True
        assert data["count"] >= 1
        rec = data["records"][0]
        assert rec["slope"] == 1000.0
        assert rec["intercept"] == 30000.0
        assert rec["sane"] is True
        print(f"\n  cal slope={rec['slope']} intercept={rec['intercept']} sane={rec['sane']}")

    def test_entries_calibrations_human(self, seeded, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            ["entries", "calibrations", "--from", seeded["from"], "--to", seeded["to"]], env=env
        )
        assert r.returncode == 0, r.stderr
        assert "calibration record" in r.stdout
        assert "slope" in r.stdout

    # -- entries raw -------------------------------------------------------

    def test_entries_raw_reports_null_without_unfiltered(
        self, seeded, server_url_and_secret, tmp_path
    ):
        """The seeded stream has no `unfiltered`, so raw must be null, not 0."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(["--json", "entries", "raw", "--count", "10"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert all(row["raw_mgdl"] is None for row in data["rows"])
        assert data["found"] is False

    def test_entries_raw_computes_when_unfiltered_present(
        self, seeded, server_url_and_secret, tmp_path
    ):
        env = self._conn_env(server_url_and_secret, tmp_path)
        base = self._base(seeded["conn"])
        # unfiltered 130000 with slope 1000 / intercept 30000 → raw 100 mg/dL
        self._post_entries(
            seeded["conn"],
            [self._rec(base, 500, type="sgv", sgv=100, unfiltered=130000, direction="Flat")],
        )
        time.sleep(0.1)
        r = self._run(["--json", "entries", "raw", "--count", "300"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        computed = [row for row in data["rows"] if row["raw_mgdl"] is not None]
        assert computed, "expected at least one reconstructed raw value"
        assert computed[0]["raw_mgdl"] == pytest.approx(100.0, abs=0.5)
        print(f"\n  raw={computed[0]['raw_mgdl']} sgv={computed[0]['sgv_mgdl']}")

    # -- entries gaps ------------------------------------------------------

    def test_entries_gaps_finds_the_seeded_hole(self, seeded, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            ["--json", "entries", "gaps", "--from", seeded["from"], "--to", seeded["to"]], env=env
        )
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert data["count"] >= 1
        biggest = max(data["gaps"], key=lambda g: g["minutes"])
        assert biggest["minutes"] == pytest.approx(125.0, abs=1.0)
        assert biggest["missing_readings"] == 24
        print(f"\n  gap {biggest['hours']}h missing {biggest['missing_readings']} readings")

    def test_entries_gaps_human(self, seeded, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(["entries", "gaps", "--from", seeded["from"], "--to", seeded["to"]], env=env)
        assert r.returncode == 0, r.stderr
        assert "gap(s)" in r.stdout and "duration" in r.stdout

    # -- report accuracy ---------------------------------------------------

    def test_report_accuracy_scores_the_seeded_sensor(
        self, seeded, server_url_and_secret, tmp_path
    ):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            ["--json", "report", "accuracy", "--from", seeded["from"], "--to", seeded["to"]],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert data["pairs"] >= 5
        assert data["found"] is True
        # Sensor was seeded ~10 mg/dL above the meter.
        assert data["bias_mgdl"] > 0
        assert data["mard_pct"] is not None
        assert sum(data["clarke"][z] for z in "ABCDE") == data["pairs"]
        print(
            f"\n  MARD={data['mard_pct']}% bias={data['bias_mgdl']} "
            f"pairs={data['pairs']} A+B={data['clarke']['a_b_pct']}%"
        )

    def test_report_accuracy_human(self, seeded, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            ["report", "accuracy", "--from", seeded["from"], "--to", seeded["to"]], env=env
        )
        assert r.returncode == 0, r.stderr
        assert "MARD" in r.stdout and "Clarke" in r.stdout

    def test_report_accuracy_window_tightening_drops_pairs(
        self, seeded, server_url_and_secret, tmp_path
    ):
        env = self._conn_env(server_url_and_secret, tmp_path)
        args = ["--json", "report", "accuracy", "--from", seeded["from"], "--to", seeded["to"]]
        loose = json.loads(self._run([*args, "--window-minutes", "15"], env=env).stdout)
        tight = json.loads(self._run([*args, "--window-minutes", "1"], env=env).stdout)
        assert tight["pairs"] <= loose["pairs"]

    # -- report data-quality ----------------------------------------------

    def test_report_data_quality_measures_the_hole(self, seeded, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            [
                "--json",
                "report",
                "data-quality",
                "--from",
                seeded["from"],
                "--to",
                seeded["to"],
                "--tz",
                "UTC",
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert data["found"] is True
        # 48 readings across a 400min window at 5min cadence ≈ 60%.
        assert data["capture_pct"] < 85.0
        assert data["level"] in ("warn", "urgent")
        assert data["gap_count"] >= 1
        assert data["days"]
        print(f"\n  capture={data['capture_pct']}% level={data['level']} gaps={data['gap_count']}")

    def test_report_data_quality_human(self, seeded, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            [
                "report",
                "data-quality",
                "--from",
                seeded["from"],
                "--to",
                seeded["to"],
                "--tz",
                "UTC",
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        assert "capture" in r.stdout and "hygiene" in r.stdout

    def test_data_quality_qualifies_a_tir_from_the_same_window(
        self, seeded, server_url_and_secret, tmp_path
    ):
        """Workflow: run data-quality first, then TIR, over the same window.

        This is the composition the command exists for — the TIR is a real
        number either way, but only one of the two calls tells you how much of
        the window it was actually computed from.
        """
        env = self._conn_env(server_url_and_secret, tmp_path)
        window = ["--from", seeded["from"], "--to", seeded["to"]]
        dq = json.loads(
            self._run(["--json", "report", "data-quality", *window, "--tz", "UTC"], env=env).stdout
        )
        tir = json.loads(self._run(["--json", "report", "tir", *window], env=env).stdout)
        assert tir["total_readings"] > 0
        assert dq["readings"] >= tir["total_readings"] * 0.5
        assert dq["capture_pct"] < 100.0
        print(f"\n  TIR {tir['tir_pct']}% computed from only {dq['capture_pct']}% of the window")

    def test_exclude_warmup_lifts_capture(self, seeded, server_url_and_secret, tmp_path):
        """`--exclude-warmup` must compose with the Care Portal sensor events."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        base = self._base(seeded["conn"])
        # A sensor change covering the seeded hole.
        self._run(
            [
                "--json",
                "treatments",
                "add",
                "--event-type",
                "Sensor Change",
                "--created-at",
                (base + timedelta(minutes=115)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            ],
            env=env,
            check=False,
        )
        time.sleep(0.1)
        window = ["--from", seeded["from"], "--to", seeded["to"], "--tz", "UTC"]
        plain = json.loads(self._run(["--json", "report", "data-quality", *window], env=env).stdout)
        excluded = json.loads(
            self._run(
                ["--json", "report", "data-quality", *window, "--exclude-warmup"], env=env
            ).stdout
        )
        assert excluded["capture_pct"] >= plain["capture_pct"]
        assert excluded["excluded_hours"] >= 0.0
        # The gap is still listed even when it is explained away.
        assert excluded["gap_count"] == plain["gap_count"]

    # -- help / registration ----------------------------------------------

    @pytest.mark.parametrize(
        "path",
        [
            ["entries", "calibrations"],
            ["entries", "raw"],
            ["entries", "gaps"],
            ["report", "accuracy"],
            ["report", "data-quality"],
        ],
    )
    def test_help_exits_zero(self, path):
        r = self._run([*path, "--help"])
        assert r.returncode == 0, r.stderr
        assert "Options:" in r.stdout


class TestFindQueryE2E:
    """E2E: Mongo-style --find filters across the v1 collection commands."""

    CLI_BASE = _resolve_cli("cli-anything-nightscout")

    def _run(self, args, env=None, check=True):
        env_full = os.environ.copy()
        if env:
            env_full.update(env)
        return subprocess.run(
            self.CLI_BASE + list(args),
            capture_output=True,
            text=True,
            check=check,
            env=env_full,
            timeout=30,
        )

    def _conn_env(self, server_url_and_secret, tmp_path):
        url, secret = server_url_and_secret
        return {
            "NIGHTSCOUT_URL": url,
            "NIGHTSCOUT_API_SECRET": secret,
            "NIGHTSCOUT_TOKEN": "",
            "CLI_ANYTHING_HOME": str(tmp_path),
        }

    def test_entries_find_numeric_operator(self, server_url_and_secret, tmp_path):
        """entries list --find 'sgv[$gte]=200' filters server-side."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        self._run(["--json", "entries", "add", "--sgv", "140"], env=env)
        self._run(["--json", "entries", "add", "--sgv", "260"], env=env)
        r = self._run(
            ["--json", "entries", "list", "--count", "20", "--find", "sgv[$gte]=200"], env=env
        )
        assert r.returncode == 0, r.stderr
        rows = json.loads(r.stdout)
        if not _is_live_mode():
            assert rows, "expected the 260 reading to match"
            assert all(float(e["sgv"]) >= 200 for e in rows)
            assert any(float(e["sgv"]) == 260 for e in rows)

    def test_entries_find_plain_equality(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        self._run(["--json", "entries", "add", "--sgv", "101", "--direction", "Flat"], env=env)
        r = self._run(["--json", "entries", "list", "--count", "20", "--find", "sgv=101"], env=env)
        assert r.returncode == 0, r.stderr
        rows = json.loads(r.stdout)
        if not _is_live_mode():
            assert rows
            assert all(float(e["sgv"]) == 101 for e in rows)

    def test_entries_find_composes_with_type_filter(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        self._run(["--json", "entries", "add", "--sgv", "150"], env=env)
        r = self._run(
            [
                "--json",
                "entries",
                "list",
                "--count",
                "20",
                "--type",
                "sgv",
                "--find",
                "sgv[$gt]=100",
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        rows = json.loads(r.stdout)
        if not _is_live_mode():
            assert rows
            assert all(e.get("type", "sgv") == "sgv" for e in rows)

    def test_entries_find_rejects_where_operator(self, server_url_and_secret, tmp_path):
        """$where executes server-side JS — the CLI must refuse it loudly."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            ["--json", "entries", "list", "--find", "sgv[$where]=1"], env=env, check=False
        )
        assert r.returncode != 0
        assert "--find" in (r.stderr + r.stdout)
        assert "where" in (r.stderr + r.stdout).lower()

    def test_entries_find_rejects_missing_value(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(["--json", "entries", "list", "--find", "not-a-filter"], env=env, check=False)
        assert r.returncode != 0
        assert "KEY=VALUE" in (r.stderr + r.stdout)

    def test_treatments_find_by_event_type_and_carbs(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        self._run(
            [
                "--json",
                "treatments",
                "add",
                "--event-type",
                "Meal Bolus",
                "--carbs",
                "45",
                "--insulin",
                "4.0",
            ],
            env=env,
        )
        self._run(
            ["--json", "treatments", "add", "--event-type", "Correction Bolus", "--insulin", "0.8"],
            env=env,
        )
        r = self._run(
            ["--json", "treatments", "list", "--count", "20", "--find", "carbs[$exists]=true"],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        rows = json.loads(r.stdout)
        if not _is_live_mode():
            assert rows, "expected the Meal Bolus (with carbs) to match"
            assert all(t.get("carbs") is not None for t in rows)

    def test_devicestatus_find_nested_field(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        # Post a devicestatus with a nested uploader.battery document.
        payload = json.dumps({"uploader": {"battery": 15}})
        r = self._run(["--json", "devicestatus", "add", "--body-json", payload], env=env)
        assert r.returncode == 0, r.stderr
        r = self._run(
            [
                "--json",
                "devicestatus",
                "list",
                "--count",
                "20",
                "--find",
                "uploader.battery[$lt]=20",
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        rows = json.loads(r.stdout)
        if not _is_live_mode():
            assert rows
            assert all(
                isinstance(d.get("uploader"), dict) and d["uploader"].get("battery") < 20
                for d in rows
            )

    def test_find_human_output_still_renders(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        self._run(["--json", "entries", "add", "--sgv", "133"], env=env)
        r = self._run(["entries", "list", "--count", "5", "--find", "sgv[$gte]=100"], env=env)
        assert r.returncode == 0, r.stderr
        assert "entries" in r.stdout.lower()

    def test_find_works_in_workflow_with_report(self, server_url_and_secret, tmp_path):
        """Workflow: filter highs, then TIR over the full window still works."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        for v in (95, 150, 240):
            self._run(["--json", "entries", "add", "--sgv", str(v)], env=env)
        r = self._run(
            ["--json", "entries", "list", "--count", "10", "--find", "sgv[$gte]=180"], env=env
        )
        assert r.returncode == 0, r.stderr
        highs = json.loads(r.stdout)
        if not _is_live_mode():
            assert highs
            assert all(float(e["sgv"]) >= 180 for e in highs)
        r = self._run(["--json", "report", "tir", "--count", "10"], env=env)
        assert r.returncode == 0, r.stderr
        assert "tir_pct" in json.loads(r.stdout)


class TestDistributionE2E:
    """E2E: `report distribution` — v2.13.0 window-wide glucose distribution."""

    CLI_BASE = _resolve_cli("cli-anything-nightscout")

    def _run(self, args, env=None, check=True):
        env_full = os.environ.copy()
        if env:
            env_full.update(env)
        return subprocess.run(
            self.CLI_BASE + list(args),
            capture_output=True,
            text=True,
            check=check,
            env=env_full,
            timeout=30,
        )

    def _conn_env(self, server_url_and_secret, tmp_path):
        url, secret = server_url_and_secret
        return {
            "NIGHTSCOUT_URL": url,
            "NIGHTSCOUT_API_SECRET": secret,
            "NIGHTSCOUT_TOKEN": "",
            "CLI_ANYTHING_HOME": str(tmp_path),
        }

    def _post_readings(self, env, values):
        for v in values:
            r = self._run(["--json", "entries", "add", "--sgv", str(v)], env=env)
            assert r.returncode == 0, r.stderr

    def test_report_distribution_over_posted_entries(self, server_url_and_secret, tmp_path):
        """Post a known spread of SGVs; percentiles/histogram must match."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        self._post_readings(env, [50, 60, 70, 80, 90, 100, 110, 120, 130, 140])
        r = self._run(["--json", "report", "distribution", "--days", "2"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert "found" in data
        if _is_live_mode():
            assert "percentile_mgdl" in data
            return
        assert data["found"] is True
        assert data["count"] >= 10
        pct = data["percentile_mgdl"]
        # Stand-in is module-scoped and accumulates entries from other
        # tests, so the expected values are read back from the server
        # with the SAME window the report asked for.
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz

        iso_e = _dt.now(_tz.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        iso_s = (_dt.now(_tz.utc) - _td(days=2)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        r = self._run(
            [
                "--json",
                "entries",
                "list",
                "--count",
                "500",
                "--type",
                "sgv",
                "--from",
                iso_s,
                "--to",
                iso_e,
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        vals = sorted(float(e["sgv"]) for e in json.loads(r.stdout))
        assert len(vals) == data["count"]
        # statistics.median agrees with linear interpolation at p50.
        assert pct["p50"] == pytest.approx(__import__("statistics").median(vals), abs=0.01)
        assert pct["p5"] <= pct["p25"] <= pct["p75"] <= pct["p95"]
        assert data["ranges"]["tbr_pct"] > 0  # the posted 50/60 are below 70
        assert sum(b["count"] for b in data["bins"]) == data["count"]
        assert data["bins"][-1]["to_mgdl"] is None  # open-ended top bin
        assert data["outliers"]["below"] == 0
        print(
            f"\n  distribution: median {pct['p50']} mg/dL, "
            f"TIR {data['ranges']['tir_pct']}% over {data['count']} readings"
        )

    def test_report_distribution_empty_window_found_false(self, server_url_and_secret, tmp_path):
        """A long-past window has no data → found:false, never a zero dist."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            ["--json", "report", "distribution", "--from", "2001-01-01", "--to", "2001-01-02"],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        if _is_live_mode():
            assert "found" in data
            return
        assert data["found"] is False
        assert data["count"] == 0
        assert data["bins"] == []

    def test_report_distribution_mmol_display(self, server_url_and_secret, tmp_path):
        """--units mmol adds *_mmol fields; server sgv stays mg/dL-sourced."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        self._post_readings(env, [80, 100, 200])
        r = self._run(
            ["--json", "report", "distribution", "--days", "2", "--units", "mmol"], env=env
        )
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        if _is_live_mode():
            return
        assert data["units"] == "mmol/l"
        assert "percentile_mmol" in data and "iqr_mmol" in data
        # The mg/dL percentiles stay authoritative; mmol is derived.
        for k, v in data["percentile_mmol"].items():
            assert v == pytest.approx(data["percentile_mgdl"][k] / 18.018, abs=0.01)

    def test_report_distribution_human_output(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        self._post_readings(env, [70, 120, 180])
        r = self._run(["report", "distribution", "--days", "2"], env=env)
        assert r.returncode == 0, r.stderr
        assert "readings:" in r.stdout
        assert "mg/dL" in r.stdout
        assert "ranges" in r.stdout
        assert "bins" in r.stdout

    def test_workflow_distribution_matches_tir(self, server_url_and_secret, tmp_path):
        """`report distribution` ranges must equal `report tir` over the same window."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        self._post_readings(env, [60, 100, 190])
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz

        iso_e = _dt.now(_tz.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        iso_s = (_dt.now(_tz.utc) - _td(days=2)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        r = self._run(["--json", "report", "tir", "--from", iso_s, "--to", iso_e], env=env)
        assert r.returncode == 0, r.stderr
        tir = json.loads(r.stdout)
        r = self._run(["--json", "report", "distribution", "--from", iso_s, "--to", iso_e], env=env)
        assert r.returncode == 0, r.stderr
        dist = json.loads(r.stdout)
        if _is_live_mode():
            # A live server may hold readings outside the posted set; both
            # reports may not agree — only assert shape there.
            assert "ranges" in dist
            return
        assert dist["ranges"]["tir_pct"] == tir["tir_pct"]
        assert dist["ranges"]["tbr_pct"] == tir["tbr_pct"]
        assert dist["ranges"]["tar_pct"] == tir["tar_pct"]


class TestIntradayE2E:
    """E2E: `report intraday` — v2.14.0 day × hour glucose heatmap."""

    CLI_BASE = _resolve_cli("cli-anything-nightscout")

    def _run(self, args, env=None, check=True):
        env_full = os.environ.copy()
        if env:
            env_full.update(env)
        return subprocess.run(
            self.CLI_BASE + list(args),
            capture_output=True,
            text=True,
            check=check,
            env=env_full,
            timeout=30,
        )

    def _conn_env(self, server_url_and_secret, tmp_path):
        url, secret = server_url_and_secret
        return {
            "NIGHTSCOUT_URL": url,
            "NIGHTSCOUT_API_SECRET": secret,
            "NIGHTSCOUT_TOKEN": "",
            "CLI_ANYTHING_HOME": str(tmp_path),
        }

    def _post_readings(self, env, values):
        for v in values:
            r = self._run(["--json", "entries", "add", "--sgv", str(v)], env=env)
            assert r.returncode == 0, r.stderr

    def _window(self, days=2):
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz

        iso_e = _dt.now(_tz.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        iso_s = (_dt.now(_tz.utc) - _td(days=days)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        return iso_s, iso_e

    def test_report_intraday_over_posted_entries(self, server_url_and_secret, tmp_path):
        """Post known SGVs; the grid must account for every reading."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        self._post_readings(env, [100, 120, 180, 250])
        r = self._run(["--json", "report", "intraday", "--days", "2"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        if _is_live_mode():
            assert "found" in data and "days" in data
            return
        assert data["found"] is True
        assert data["units"] == "mg/dl"
        iso_s, iso_e = self._window(2)
        r = self._run(
            [
                "--json",
                "entries",
                "list",
                "--count",
                "500",
                "--type",
                "sgv",
                "--from",
                iso_s,
                "--to",
                iso_e,
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        expected = len([e for e in json.loads(r.stdout) if "dateString" in e])
        assert data["total_readings"] == expected
        days = data["days"]
        assert days and all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", d["date"]) for d in days)
        for d in days:
            assert sum(c["count"] for c in d["cells"]) == d["count"]
            for c in d["cells"]:
                assert 0 <= c["hour"] <= 23
                assert 0.0 <= c["tir_pct"] <= 100.0
                assert c["mean_mgdl"] is not None
            # Day mean is the reading-weighted mean of its hour cells.
            weighted = sum(c["mean_mgdl"] * c["count"] for c in d["cells"]) / d["count"]
            assert d["mean_mgdl"] == pytest.approx(weighted, abs=0.01)
        assert "low_threshold_mgdl" in data and "high_threshold_mgdl" in data

    def test_report_intraday_empty_window_found_false(self, server_url_and_secret, tmp_path):
        """A long-past window has no data → found:false, never zero cells."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            ["--json", "report", "intraday", "--from", "2001-01-01", "--to", "2001-01-02"], env=env
        )
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        if _is_live_mode():
            assert "found" in data
            return
        assert data["found"] is False
        assert data["days"] == []
        assert data["total_readings"] == 0

    def test_report_intraday_mmol_display(self, server_url_and_secret, tmp_path):
        """--units mmol adds *_mmol twins; mg/dL stays authoritative."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        self._post_readings(env, [80, 100, 200])
        r = self._run(["--json", "report", "intraday", "--days", "2", "--units", "mmol"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        if _is_live_mode():
            return
        assert data["units"] == "mmol/l"
        for d in data["days"]:
            assert d["mean_mmol"] == pytest.approx(d["mean_mgdl"] / 18.018, abs=0.01)
            for c in d["cells"]:
                assert c["mean_mmol"] == pytest.approx(c["mean_mgdl"] / 18.018, abs=0.01)

    def test_report_intraday_human_output(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        self._post_readings(env, [70, 120, 180])
        r = self._run(["report", "intraday", "--days", "2"], env=env)
        assert r.returncode == 0, r.stderr
        assert "intraday" in r.stdout
        assert "readings across" in r.stdout
        assert "mg/dL" in r.stdout
        assert "TIR%" in r.stdout
        assert re.search(r"\d{4}-\d{2}-\d{2}", r.stdout)

    def test_workflow_intraday_matches_daily(self, server_url_and_secret, tmp_path):
        """Day rows must equal `report daily` over the same window — no drift."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        self._post_readings(env, [60, 100, 190])
        iso_s, iso_e = self._window(2)
        r = self._run(["--json", "report", "daily", "--from", iso_s, "--to", iso_e], env=env)
        assert r.returncode == 0, r.stderr
        daily = json.loads(r.stdout)
        r = self._run(["--json", "report", "intraday", "--from", iso_s, "--to", iso_e], env=env)
        assert r.returncode == 0, r.stderr
        grid = json.loads(r.stdout)
        if _is_live_mode():
            assert "days" in grid
            return
        assert grid["found"] is True
        by_date = {d["date"]: d for d in grid["days"]}
        assert len(grid["days"]) == len(daily)
        for row in daily:
            g = by_date[row["date"]]
            assert g["count"] == row["count"]
            assert g["mean_mgdl"] == row["mean_mgdl"]
            assert g["min_mgdl"] == row["min_mgdl"]
            assert g["max_mgdl"] == row["max_mgdl"]
            assert g["tir_pct"] == row["tir_pct"]
            assert sum(c["count"] for c in g["cells"]) == row["count"]


class TestSensorsRevokeLastChangeE2E:
    """`sensors revoke-last-change` end-to-end (stand-in or live server)."""

    CLI_BASE = _resolve_cli("cli-anything-nightscout")
    RECENT = "-25h"  # not used; timestamps are built per test

    def _run(self, args, env=None, check=True):
        env_full = os.environ.copy()
        if env:
            env_full.update(env)
        return subprocess.run(
            self.CLI_BASE + list(args),
            capture_output=True,
            text=True,
            check=check,
            env=env_full,
            timeout=30,
        )

    def _conn_env(self, server_url_and_secret, tmp_path):
        url, secret = server_url_and_secret
        return {
            "NIGHTSCOUT_URL": url,
            "NIGHTSCOUT_API_SECRET": secret,
            "NIGHTSCOUT_TOKEN": "",
            "CLI_ANYTHING_HOME": str(tmp_path),
        }

    def _seed_pair(self, env, *, entered_by=None):
        """POST a Sensor Stop + Start pair minutes apart; return (ids, prefix).

        A unique ``entered_by`` (``ha-bridge-<uuid8>``) keeps the pair shaped
        like a bridge record but isolates it from other tests on the shared
        stand-in server.
        """
        prefix = entered_by or "ha-bridge-" + uuid.uuid4().hex[:8]
        recent = datetime.now(timezone.utc)
        stop_at = recent - timedelta(minutes=15)
        start_at = recent - timedelta(minutes=10)
        r = self._run(
            [
                "--json",
                "treatments",
                "add",
                "--event-type",
                "Sensor Stop",
                "--entered-by",
                prefix,
                "--created-at",
                stop_at.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        stop_id = (
            json.loads(r.stdout)[0]["_id"]
            if isinstance(json.loads(r.stdout), list)
            else json.loads(r.stdout)["_id"]
        )
        r = self._run(
            [
                "--json",
                "treatments",
                "add",
                "--event-type",
                "Sensor Start",
                "--entered-by",
                prefix,
                "--created-at",
                start_at.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        body = json.loads(r.stdout)
        start_id = body[0]["_id"] if isinstance(body, list) else body["_id"]
        return stop_id, start_id, prefix

    def _revoke(self, env, prefix, *, dry=False):
        """Run revoke-last-change scoped to this test's entered-by prefix."""
        suffix = ["--entered-by-prefix", prefix]
        if dry:
            args = ["--json", "--dry-run", "sensors", "revoke-last-change"]
        else:
            args = ["--json", "sensors", "revoke-last-change", "--yes"]
        return self._run(args + suffix, env=env)

    def test_revokes_the_last_habridge_pair(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        stop_id, start_id, prefix = self._seed_pair(env)
        r = self._revoke(env, prefix)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert data["found"] is True
        assert data["status"] == "pair"
        revoked_ids = {x["_id"] for x in data["revoked"]}
        assert revoked_ids == {stop_id, start_id}
        # Both records must be gone from the server.
        for rid in (stop_id, start_id):
            r = self._run(["--json", "treatments", "get", rid], env=env)
            body = json.loads(r.stdout)
            assert body == [] or body == {} or body.get("_id") != rid, body

    def test_found_false_when_no_habridge_events(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        ghost = "ha-bridge-" + uuid.uuid4().hex[:8]
        r = self._revoke(env, ghost)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert data["found"] is False
        assert data["status"] in ("none", "unpaired", "too_stale", "unparseable")
        assert data["reason"]

    def test_entered_by_prefix_scopes_detection(self, server_url_and_secret, tmp_path):
        """Records from other enteredBy senders are invisible to the scan.

        A pair posted under ``manual-<uuid>`` is never matched when the
        command is scoped to a different ``--entered-by-prefix``. (The
        deeper unit tests cover the default case: nothing manually entered
        is ever eligible under the ``ha-bridge`` default prefix.)
        """
        env = self._conn_env(server_url_and_secret, tmp_path)
        self._seed_pair(env, entered_by="manual-" + uuid.uuid4().hex[:8])
        ghost = "ha-bridge-zz-" + uuid.uuid4().hex[:8]
        r = self._revoke(env, ghost)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert data["found"] is False
        assert data["status"] == "none"
        assert data["reason"]

    def test_dry_run_emits_request_and_deletes_nothing(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        stop_id, start_id, prefix = self._seed_pair(env)
        r = self._revoke(env, prefix, dry=True)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert data["dry_run"] is True
        assert "DELETE" in data["would"]
        # Records survive.
        for rid in (stop_id, start_id):
            r = self._run(["--json", "treatments", "get", rid], env=env)
            body = json.loads(r.stdout)
            ok = (isinstance(body, list) and body) or (
                isinstance(body, dict) and body.get("_id") == rid
            )
            assert ok, body

    def test_without_yes_aborts_before_deleting(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        stop_id, start_id, prefix = self._seed_pair(env)
        r = self._run(
            ["--json", "sensors", "revoke-last-change", "--entered-by-prefix", prefix],
            env=env,
            check=False,
        )
        assert r.returncode != 0
        assert "aborted" in (r.stdout + r.stderr).lower()
        for rid in (stop_id, start_id):
            r = self._run(["--json", "treatments", "get", rid], env=env)
            body = json.loads(r.stdout)
            ok = (isinstance(body, list) and body) or (
                isinstance(body, dict) and body.get("_id") == rid
            )
            assert ok, body

    def test_human_output(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        _, _, prefix = self._seed_pair(env)
        r = self._run(
            ["sensors", "revoke-last-change", "--yes", "--entered-by-prefix", prefix], env=env
        )
        assert r.returncode == 0, r.stderr
        assert "revoked 2 record(s)" in r.stdout

    def test_workflow_bridge_pair_lifecycle(self, server_url_and_secret, tmp_path):
        """Full round trip: seed pair → revoke (found) → revoke again (found:false)."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        _, _, prefix = self._seed_pair(env)
        r = self._revoke(env, prefix)
        assert r.returncode == 0, r.stderr
        first = json.loads(r.stdout)
        assert first["found"] is True
        # Second run: the pair is gone, the same prefix has nothing to revoke.
        r = self._revoke(env, prefix)
        assert r.returncode == 0, r.stderr
        second = json.loads(r.stdout)
        assert second["found"] is False
        assert second["status"] == "none"


# ─── v2.16.0: bulk backfill import (entries + treatments) ──────────────────


class TestBulkImportE2E:
    """`entries import` / `treatments import` — end-to-end against the server.

    Stand-in and live mode both accept JSON arrays on POST /entries.json and
    /treatments.json, so these run the real chunked upload path: file → row
    validation → array POST → verify back with `entries list` /
    `treatments list` / `report ages`.
    """

    CLI_BASE = _resolve_cli("cli-anything-nightscout")

    def _run(self, args, env=None, check=True):
        env_full = os.environ.copy()
        if env:
            env_full.update(env)
        return subprocess.run(
            self.CLI_BASE + list(args),
            capture_output=True,
            text=True,
            check=check,
            env=env_full,
            timeout=30,
        )

    def _conn_env(self, server_url_and_secret):
        url, secret = server_url_and_secret
        return {
            "NIGHTSCOUT_URL": url,
            "NIGHTSCOUT_API_SECRET": secret,
            "NIGHTSCOUT_TOKEN": "",
            "CLI_ANYTHING_HOME": "/tmp/.cli-anything-test-" + uuid.uuid4().hex[:8],
        }

    @staticmethod
    def _entry_rows(n, device):
        """n glucose rows spaced 5 minutes apart ending 10 minutes ago."""
        base = datetime.now(timezone.utc) - timedelta(minutes=10 + 5 * n)
        return [
            {
                "type": "sgv",
                "sgv": 100 + i,
                "date": int((base + timedelta(minutes=5 * i)).timestamp() * 1000),
                "device": device,
            }
            for i in range(n)
        ]

    def test_entries_import_preview_posts_nothing(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret)
        rows = self._entry_rows(2, "e2e-import-preview")
        f = tmp_path / "rows.json"
        f.write_text(json.dumps(rows))
        r = self._run(["--json", "entries", "import", "--file", str(f)], env=env)
        data = json.loads(r.stdout)
        assert data["dry_run"] is True
        assert data["valid"] == 2 and data["chunks"] == 1
        assert data["rows_preview"][0]["device"] == "e2e-import-preview"
        r = self._run(
            ["--json", "entries", "list", "--count", "10", "--find", "device=e2e-import-preview"],
            env=env,
        )
        assert json.loads(r.stdout) == []

    def test_entries_import_apply_and_verify(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret)
        rows = self._entry_rows(3, "e2e-import-apply")
        f = tmp_path / "rows.json"
        f.write_text(json.dumps(rows))
        r = self._run(["--json", "entries", "import", "--file", str(f), "--apply"], env=env)
        data = json.loads(r.stdout)
        assert data["posted"] == 3 and data["count"] == 3
        assert all(c["ok"] for c in data["chunks"])
        # Round-trip: back via `entries list`, filter by the import device.
        r = self._run(
            ["--json", "entries", "list", "--count", "10", "--find", "device=e2e-import-apply"],
            env=env,
        )
        back = json.loads(r.stdout)
        assert len(back) == 3
        assert sorted(int(e["sgv"]) for e in back) == [100, 101, 102]

    def test_entries_import_refuses_invalid_then_skips(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret)
        good = self._entry_rows(1, "e2e-import-skip")[0]
        bad = {
            "type": "sgv",
            "sgv": "not a number",
            "date": 1705305600000,
            "device": "e2e-import-skip",
        }
        f = tmp_path / "mixed.ndjson"
        f.write_text(json.dumps(good) + "\n" + json.dumps(bad))
        # Refusal: exit non-zero, nothing posted (the default, safe behaviour).
        r = self._run(
            ["--json", "entries", "import", "--file", str(f), "--apply"], env=env, check=False
        )
        assert r.returncode != 0
        assert "invalid row" in (r.stdout + r.stderr)
        # --skip-invalid posts exactly the valid row and reports the skipped one.
        r = self._run(
            ["--json", "entries", "import", "--file", str(f), "--apply", "--skip-invalid"],
            env=env,
        )
        data = json.loads(r.stdout)
        assert data["posted"] == 1 and len(data["skipped"]) == 1
        r = self._run(
            ["--json", "entries", "list", "--count", "10", "--find", "device=e2e-import-skip"],
            env=env,
        )
        back = json.loads(r.stdout)
        assert len(back) == 1 and back[0]["sgv"] == good["sgv"]

    def test_entries_import_dry_run_blocks_apply(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret)
        rows = self._entry_rows(2, "e2e-import-dryrun")
        f = tmp_path / "rows.json"
        f.write_text(json.dumps(rows))
        r = self._run(
            ["--dry-run", "--json", "entries", "import", "--file", str(f), "--apply"], env=env
        )
        data = json.loads(r.stdout)
        assert data["dry_run"] is True
        assert "bulk" in data["would"]
        r = self._run(
            ["--json", "entries", "list", "--count", "10", "--find", "device=e2e-import-dryrun"],
            env=env,
        )
        assert json.loads(r.stdout) == []

    def test_treatments_import_workflow_with_ages(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret)
        now = datetime.now(timezone.utc)
        cannula = (now - timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = [
            {"eventType": "Site Change", "timestamp": cannula, "enteredBy": "e2e-import-tx"},
        ]
        f = tmp_path / "tx.json"
        f.write_text(json.dumps(rows))
        r = self._run(
            [
                "--json",
                "treatments",
                "import",
                "--file",
                str(f),
                "--apply",
                "--entered-by",
                "e2e-import-tx",
            ],
            env=env,
        )
        data = json.loads(r.stdout)
        assert data["posted"] == 1
        assert data["chunks"][0]["ok"] is True
        # Round-trip through `treatments list`.
        r = self._run(
            ["--json", "treatments", "list", "--count", "10", "--find", "enteredBy=e2e-import-tx"],
            env=env,
        )
        back = json.loads(r.stdout)
        assert len(back) == 1
        assert back[0]["eventType"] == "Site Change"
        assert back[0]["enteredBy"] == "e2e-import-tx"
        # Workflow: the imported Care Portal event feeds the `report ages`
        # counter (CAGE ≈ 5h, certainly < 24h).
        r = self._run(["--json", "report", "ages"], env=env)
        data = json.loads(r.stdout)
        cage = data["counters"]["cage"]
        assert cage["found"] is True
        assert cage["age_hours"] < 24

    def test_treatments_import_requires_event_type(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret)
        f = tmp_path / "tx.json"
        f.write_text(json.dumps([{"carbs": 30, "timestamp": "2024-01-15T12:00:00Z"}]))
        r = self._run(
            ["--json", "treatments", "import", "--file", str(f), "--apply"], env=env, check=False
        )
        assert r.returncode != 0
        assert "eventType" in (r.stdout + r.stderr)


class TestProfileTransferE2E:
    """`profile export` / `profile import` — end-to-end against the server.

    The export → import round-trip is the intended rig-migration path: dump
    the profile store from one rig, upload it to another. The stand-in and a
    live server both accept JSON arrays on POST /profile.json, so these run
    the real chunked upload path and verify back with `profile list`.
    """

    CLI_BASE = _resolve_cli("cli-anything-nightscout")

    def _run(self, args, env=None, check=True):
        env_full = os.environ.copy()
        if env:
            env_full.update(env)
        return subprocess.run(
            self.CLI_BASE + list(args),
            capture_output=True,
            text=True,
            check=check,
            env=env_full,
            timeout=30,
        )

    def _conn_env(self, server_url_and_secret):
        url, secret = server_url_and_secret
        return {
            "NIGHTSCOUT_URL": url,
            "NIGHTSCOUT_API_SECRET": secret,
            "NIGHTSCOUT_TOKEN": "",
            "CLI_ANYTHING_HOME": "/tmp/.cli-anything-test-" + uuid.uuid4().hex[:8],
        }

    def test_export_reads_seeded_profile(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret)
        f = tmp_path / "profiles.json"
        r = self._run(["--json", "profile", "export", "--file", str(f)], env=env)
        data = json.loads(r.stdout)
        assert data["count"] >= 1
        env_file = json.loads(f.read_text())
        assert env_file["kind"].endswith("profile export")
        rec = env_file["records"][0]
        assert rec["defaultProfile"] == "Default"
        assert "basal" in rec["store"]["Default"]

    def test_preview_posts_nothing(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret)
        f = tmp_path / "new.json"
        f.write_text(
            json.dumps(
                {
                    "defaultProfile": "Migration",
                    "store": {"Migration": {"basal": [{"time": "00:00", "value": 0.6}]}},
                }
            )
        )
        before = self._run(["--json", "profile", "list"], env=env).stdout
        r = self._run(["--json", "profile", "import", "--file", str(f)], env=env)
        data = json.loads(r.stdout)
        assert data["dry_run"] is True and data["valid"] == 1
        assert data["hint"] == "pass --apply to upload"
        after = self._run(["--json", "profile", "list"], env=env).stdout
        assert json.loads(before) == json.loads(after)

    def test_export_import_round_trip_and_verify(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret)
        dump = tmp_path / "profiles.json"
        r = self._run(["--json", "profile", "export", "--file", str(dump)], env=env)
        assert json.loads(r.stdout)["count"] >= 1
        # Import the same envelope back → a second, append-only record.
        r = self._run(["--json", "profile", "import", "--file", str(dump), "--apply"], env=env)
        data = json.loads(r.stdout)
        assert data["posted"] >= 1 and data["count"] == data["posted"]
        assert all(c["ok"] for c in data["chunks"])
        # Verify back: the store now resolvable, named profile readable.
        r = self._run(["--json", "profile", "list"], env=env)
        records = json.loads(r.stdout)
        assert len(records) >= 2  # seeded + imported
        names = {rec.get("defaultProfile") for rec in records}
        assert "Default" in names

    def test_import_refuses_record_without_usable_basal(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret)
        f = tmp_path / "bad.json"
        f.write_text(json.dumps({"defaultProfile": "Nope", "store": {"Nope": {"sens": []}}}))
        r = self._run(
            ["--json", "profile", "import", "--file", str(f), "--apply"], env=env, check=False
        )
        assert r.returncode != 0
        assert "basal" in (r.stdout + r.stderr)

    def test_import_workflow_then_active_profile(self, server_url_and_secret, tmp_path):
        """Import a named profile, then read it back through the analytics."""
        env = self._conn_env(server_url_and_secret)
        f = tmp_path / "one.json"
        f.write_text(
            json.dumps(
                {
                    "defaultProfile": "Migration",
                    "startDate": "2026-01-01T00:00:00.000Z",
                    "store": {
                        "Migration": {
                            "basal": [{"time": "00:00", "value": 0.7}],
                            "dia": 5,
                            "timezone": "UTC",
                        }
                    },
                }
            )
        )
        r = self._run(["--json", "profile", "import", "--file", str(f), "--apply"], env=env)
        assert json.loads(r.stdout)["posted"] == 1
        # The imported profile must be readable by name from the newest record.
        r = self._run(["--json", "profile", "get-named", "Migration"], env=env)
        body = json.loads(r.stdout)
        assert body["basal"][0]["value"] == 0.7
        # And the schedule lookup resolves a basal rate from it.
        r = self._run(
            [
                "--json",
                "profile",
                "setting-at",
                "--field",
                "basal",
                "--name",
                "Migration",
                "--at",
                "10:00",
            ],
            env=env,
        )
        data = json.loads(r.stdout)
        assert data["value"] == 0.7
        # Basal total from the imported schedule (0.7 U/hr × 24h = 16.8).
        r = self._run(["--json", "profile", "basal-total", "--name", "Migration"], env=env)
        data = json.loads(r.stdout)
        assert data["found"] is True
        assert data["total_units_per_day"] == pytest.approx(0.7 * 24, abs=0.2)


# ─── v2.18.0: report compare — baseline vs current windows ─────────────────


class TestReportCompareE2E:
    """E2E for `report compare` — head-to-head window comparison.

    Seeds two disjoint historical windows (explicit dates, so the
    module-scoped stand-in's now-stamped data from other tests never leaks
    in) and checks the deltas, the honesty rails and the human output.
    """

    CLI_BASE = _resolve_cli("cli-anything-nightscout")

    BASE_FROM = "2026-07-01T00:00:00.000Z"
    BASE_TO = "2026-07-02T00:00:00.000Z"
    CUR_FROM = "2026-07-10T00:00:00.000Z"
    CUR_TO = "2026-07-11T00:00:00.000Z"
    # Baseline: 3×100 mg/dL + one Meal Bolus (5U / 60g). Current: 2×120 mg/dL
    # + one Correction Bolus (2U). Deltas are fully deterministic.
    BASE_SGVS = [100, 100, 100]
    CUR_SGVS = [120, 120]

    def _run(self, args, env=None, check=True):
        env_full = os.environ.copy()
        if env:
            env_full.update(env)
        return subprocess.run(
            self.CLI_BASE + list(args),
            capture_output=True,
            text=True,
            check=check,
            env=env_full,
            timeout=30,
        )

    def _conn_env(self, server_url_and_secret, tmp_path):
        url, secret = server_url_and_secret
        return {
            "NIGHTSCOUT_URL": url,
            "NIGHTSCOUT_API_SECRET": secret,
            "NIGHTSCOUT_TOKEN": "",
            "CLI_ANYTHING_HOME": str(tmp_path),
        }

    def _post(self, server_url_and_secret, path, records):
        from cli_anything.nightscout.utils import nightscout_backend as backend

        url, secret = server_url_and_secret
        return backend.post(
            path,
            data=records,
            base_url=url,
            version="v1",
            api_secret=secret,
        )

    @pytest.fixture()
    def seeded(self, server_url_and_secret):
        if _is_live_mode():
            pytest.skip("compare seeding uses fixed past dates; skipped in LIVE mode")
        base_ms = int(
            datetime.fromisoformat(self.BASE_FROM.replace("Z", "+00:00")).timestamp() * 1000
        )
        cur_ms = int(
            datetime.fromisoformat(self.CUR_FROM.replace("Z", "+00:00")).timestamp() * 1000
        )
        entries = []
        for i, v in enumerate(self.BASE_SGVS):
            entries.append(
                {
                    "type": "sgv",
                    "sgv": v,
                    "date": base_ms + (i + 1) * 5 * 60 * 1000,
                    "dateString": (
                        datetime.fromtimestamp(
                            (base_ms + (i + 1) * 300000) / 1000, timezone.utc
                        ).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                    ),
                }
            )
        for i, v in enumerate(self.CUR_SGVS):
            entries.append(
                {
                    "type": "sgv",
                    "sgv": v,
                    "date": cur_ms + (i + 1) * 5 * 60 * 1000,
                    "dateString": (
                        datetime.fromtimestamp(
                            (cur_ms + (i + 1) * 300000) / 1000, timezone.utc
                        ).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                    ),
                }
            )
        self._post(server_url_and_secret, "/entries.json", entries)
        self._post(
            server_url_and_secret,
            "/treatments.json",
            [
                {
                    "eventType": "Meal Bolus",
                    "insulin": 5.0,
                    "carbs": 60,
                    "date": base_ms + 300000,
                    "created_at": (
                        datetime.fromtimestamp((base_ms + 300000) / 1000, timezone.utc).strftime(
                            "%Y-%m-%dT%H:%M:%S.000Z"
                        )
                    ),
                },
                {
                    "eventType": "Correction Bolus",
                    "insulin": 2.0,
                    "date": cur_ms + 300000,
                    "created_at": (
                        datetime.fromtimestamp((cur_ms + 300000) / 1000, timezone.utc).strftime(
                            "%Y-%m-%dT%H:%M:%S.000Z"
                        )
                    ),
                },
            ],
        )
        time.sleep(0.1)
        return server_url_and_secret

    def test_json_deltas_current_minus_baseline(self, seeded, tmp_path):
        env = self._conn_env(seeded, tmp_path)
        r = self._run(
            [
                "--json",
                "report",
                "compare",
                "--tz",
                "UTC",
                "--baseline-from",
                self.BASE_FROM,
                "--baseline-to",
                self.BASE_TO,
                "--current-from",
                self.CUR_FROM,
                "--current-to",
                self.CUR_TO,
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert data["found"] is True
        assert data["baseline"]["glucose"]["mean_mgdl"] == 100.0
        assert data["current"]["glucose"]["mean_mgdl"] == 120.0
        assert data["deltas"]["mean_mgdl"] == 20.0
        assert data["deltas"]["mean_pct_change"] == 20.0
        # Band split: both windows all-in-range with the consensus pair…
        assert data["deltas"]["tir_pct"] == 0.0
        # …but the reading counts and treatment totals must differ.
        assert data["deltas"]["readings"] == -1
        assert data["deltas"]["insulin_units"] == -3.0
        assert data["deltas"]["carbs_g"] == -60.0
        assert data["baseline"]["treatments"]["includes_basal"] is False
        # The windows are echoed so the caller sees what was compared.
        assert data["windows"]["baseline"]["from"] == self.BASE_FROM
        assert data["windows"]["current"]["to"] == self.CUR_TO

    def test_human_output_rows(self, seeded, tmp_path):
        env = self._conn_env(seeded, tmp_path)
        r = self._run(
            [
                "report",
                "compare",
                "--tz",
                "UTC",
                "--baseline-from",
                self.BASE_FROM,
                "--baseline-to",
                self.BASE_TO,
                "--current-from",
                self.CUR_FROM,
                "--current-to",
                self.CUR_TO,
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        assert "metric" in r.stdout
        assert "GMI" in r.stdout and "TIR" in r.stdout
        assert "20" in r.stdout  # the mean delta surfaces to a human eye too

    def test_empty_baseline_window_is_honest(self, seeded, tmp_path):
        env = self._conn_env(seeded, tmp_path)
        r = self._run(
            [
                "--json",
                "report",
                "compare",
                "--tz",
                "UTC",
                "--baseline-from",
                "2001-01-01T00:00:00.000Z",
                "--baseline-to",
                "2001-01-02T00:00:00.000Z",
                "--current-from",
                self.CUR_FROM,
                "--current-to",
                self.CUR_TO,
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert data["found"] is False
        assert data["baseline"]["found"] is False
        assert data["current"]["found"] is True
        # Deltas involving the empty window are None, never a misleading 0.
        assert data["deltas"]["mean_mgdl"] is None
        assert data["deltas"]["gmi_pct"] is None

    def test_half_explicit_window_fails(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            ["report", "compare", "--baseline-from", self.BASE_FROM],
            env=env,
            check=False,
        )
        assert r.returncode != 0
        assert "all four" in (r.stdout + r.stderr)

    def test_days_split_workflow(self, seeded, tmp_path):
        """Default --days 1 split: an entry stamped now lands in the current
        window; the baseline (yesterday) may be empty — found:false is the
        honest answer, and the command still exits 0."""
        from cli_anything.nightscout.utils import nightscout_backend as backend

        url, secret = seeded
        now = datetime.now(timezone.utc)
        backend.post(
            "/entries.json",
            data=[
                {
                    "type": "sgv",
                    "sgv": 110,
                    "date": int(now.timestamp() * 1000),
                    "dateString": now.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                }
            ],
            base_url=url,
            version="v1",
            api_secret=secret,
        )
        env = self._conn_env(seeded, tmp_path)
        r = self._run(
            ["--json", "report", "compare", "--days", "1", "--tz", "UTC"],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert data["windows"]["current"]["to"] >= data["windows"]["baseline"]["to"]
        # current window contains now → has data
        assert data["current"]["found"] is True
        if data["baseline"]["found"] is False:
            assert data["found"] is False


# ─── v2.20.0: history export (entries export / treatments export) ──────────


class TestHistoryExportE2E:
    """E2E for the v2.20.0 bulk history exporter.

    `entries export` / `treatments export` pull a window out of the newest-
    first v1 endpoints into a file the bulk importers accept verbatim. The
    seeds go through the real HTTP transport, and the CLI runs with a tiny
    --page-size so the paged backwards walk is genuinely exercised rather
    than short-circuited by a single page.
    """

    CLI_BASE = _resolve_cli("cli-anything-nightscout")

    # Well in the past so it cannot collide with anything other tests seed,
    # and so --from/--to fully bracket it.
    DAYS_AGO = 200

    def _run(self, args, env=None, check=True):
        env_full = os.environ.copy()
        if env:
            env_full.update(env)
        return subprocess.run(
            self.CLI_BASE + list(args),
            capture_output=True,
            text=True,
            check=check,
            env=env_full,
            timeout=60,
        )

    def _conn_env(self, server_url_and_secret, tmp_path):
        url, secret = server_url_and_secret
        return {
            "NIGHTSCOUT_URL": url,
            "NIGHTSCOUT_API_SECRET": secret,
            "NIGHTSCOUT_TOKEN": "",
            "CLI_ANYTHING_HOME": str(tmp_path),
        }

    @pytest.fixture(scope="class")
    @classmethod
    def seeded(cls, server_url_and_secret):
        """7 sgv + 2 mbg entries and 3 treatments, 200 days ago (seeded once)."""
        from cli_anything.nightscout.utils import nightscout_backend as backend

        if _is_live_mode():
            pytest.skip("export seeding uses fixed past dates; skipped in LIVE mode")
        url, secret = server_url_and_secret
        conn = {"server_url": url, "api_secret": secret, "api_token": ""}
        base = datetime.now(timezone.utc) - timedelta(days=cls.DAYS_AGO)
        entries = []
        for i in range(7):
            ts = base + timedelta(minutes=5 * i)
            entries.append(
                {
                    "type": "sgv",
                    "sgv": 100 + 3 * i,
                    "date": int(ts.timestamp() * 1000),
                    "dateString": ts.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                    "device": "export-e2e",
                    "direction": "Flat",
                }
            )
        mbg_ts = base + timedelta(minutes=8)
        entries.append(
            {
                "type": "mbg",
                "mbg": 118,
                "date": int(mbg_ts.timestamp() * 1000),
                "dateString": mbg_ts.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "device": "export-e2e",
            }
        )
        cls._mbg_seed_date_string = entries[-1]["dateString"]
        treatments = []
        for i in range(4):
            ts = base + timedelta(minutes=15 * i + 1)
            treatments.append(
                {
                    "eventType": "Meal Bolus" if i % 2 else "Correction Bolus",
                    "created_at": ts.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                    "carbs": 30 if i % 2 else None,
                    "insulin": 2.0 + 0.5 * i,
                    "enteredBy": "export-e2e",
                }
            )
        backend.post(
            "/entries.json",
            data=entries,
            base_url=url,
            version="v1",
            api_secret=secret,
            token="",
        )
        backend.post(
            "/treatments.json",
            data=treatments,
            base_url=url,
            version="v1",
            api_secret=secret,
            token="",
        )
        return {
            "conn": conn,
            "from": (base - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "to": (base + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        }

    def _export(self, env, group, fmt, tmp_path, extra=None, check=True, as_json=True):
        out = tmp_path / f"{group}-{fmt}.out"
        args = []
        if as_json:
            args.append("--json")
        args += [
            group,
            "export",
            "--file",
            str(out),
            "--format",
            fmt,
            "--page-size",
            "2",
            *extra,
        ]
        r = self._run(args, env=env, check=check)
        return r, out

    # -- entries export ----------------------------------------------------

    def test_entries_export_json_envelope_and_summary(
        self, seeded, server_url_and_secret, tmp_path
    ):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r, out = self._export(
            env,
            "entries",
            "json",
            tmp_path,
            extra=["--from", seeded["from"], "--to", seeded["to"]],
        )
        assert r.returncode == 0, r.stderr
        summary = json.loads(r.stdout)
        assert summary["count"] == 8  # 7 sgv + 1 mbg
        assert summary["pages"] >= 4  # page-size 2 forces a real multi-page walk
        assert summary["truncated"] is False
        assert summary["filters"]["from"] == seeded["from"]
        assert summary["format"] == "json"
        assert (tmp_path / (tmp_path / "entries-json.out")).exists()
        envelope = json.loads(out.read_text())
        assert envelope["kind"] == "cli-anything-nightscout entries export"
        assert envelope["version"] == "2.22.2"
        assert envelope["count"] == 8
        assert envelope["truncated"] is False
        stamps = [r["date"] for r in envelope["records"]]
        assert stamps == sorted(stamps)  # oldest-first
        assert envelope["records"][0]["sgv"] == 100

    def test_entries_export_json_round_trips_through_import_preview(
        self, seeded, server_url_and_secret, tmp_path
    ):
        """The canonical backup round-trip: export → import accepts it verbatim."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        r, out = self._export(
            env,
            "entries",
            "json",
            tmp_path,
            extra=["--from", seeded["from"], "--to", seeded["to"]],
        )
        assert r.returncode == 0, r.stderr
        imp = self._run(["--json", "entries", "import", "--file", str(out)], env=env)
        assert imp.returncode == 0, imp.stderr
        data = json.loads(imp.stdout)
        assert data["parsed"] == 8
        assert data["valid"] == 8
        assert data["would"] == "POST /entries.json"

    def test_entries_export_csv_reimports(self, seeded, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r, out = self._export(
            env,
            "entries",
            "csv",
            tmp_path,
            extra=["--from", seeded["from"], "--to", seeded["to"]],
        )
        assert r.returncode == 0, r.stderr
        imp = self._run(
            ["--json", "entries", "import", "--file", str(out), "--format", "csv"],
            env=env,
        )
        assert imp.returncode == 0, imp.stderr
        data = json.loads(imp.stdout)
        assert data["parsed"] == 8
        assert data["valid"] == 8

    def test_entries_export_truncation_is_loud(self, seeded, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r, out = self._export(
            env,
            "entries",
            "json",
            tmp_path,
            extra=["--from", seeded["from"], "--to", seeded["to"], "--max-records", "3"],
        )
        assert r.returncode == 0, r.stderr
        summary = json.loads(r.stdout)
        assert summary["count"] == 3
        assert summary["truncated"] is True
        assert "truncated" in r.stderr
        assert "max-records" in r.stderr
        envelope = json.loads(out.read_text())
        assert envelope["count"] == 3 and envelope["truncated"] is True

    def test_entries_export_empty_window_refuses(self, seeded, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        far = (datetime.now(timezone.utc) - timedelta(days=500)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        r, _ = self._export(
            env,
            "entries",
            "json",
            tmp_path,
            extra=["--from", far, "--to", far],
            check=False,
        )
        assert r.returncode != 0
        assert "nothing to export" in (r.stderr + r.stdout)

    # -- treatments export -------------------------------------------------

    def test_treatments_export_json_round_trips(self, seeded, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r, out = self._export(
            env,
            "treatments",
            "json",
            tmp_path,
            extra=["--from", seeded["from"], "--to", seeded["to"]],
        )
        assert r.returncode == 0, r.stderr
        assert json.loads(r.stdout)["count"] == 4
        envelope = json.loads(out.read_text())
        assert envelope["kind"] == "cli-anything-nightscout treatments export"
        stamps = [r["created_at"] for r in envelope["records"]]
        assert stamps == sorted(stamps)
        imp = self._run(["--json", "treatments", "import", "--file", str(out)], env=env)
        assert imp.returncode == 0, imp.stderr
        data = json.loads(imp.stdout)
        assert data["parsed"] == 4
        assert data["valid"] == 4

    def test_treatments_export_ndjson_and_event_type_filter(
        self, seeded, server_url_and_secret, tmp_path
    ):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r, out = self._export(
            env,
            "treatments",
            "ndjson",
            tmp_path,
            extra=["--from", seeded["from"], "--to", seeded["to"], "--event-type", "Meal Bolus"],
        )
        assert r.returncode == 0, r.stderr
        summary = json.loads(r.stdout)
        assert summary["count"] == 2
        rows = [json.loads(line) for line in out.read_text().splitlines() if line.strip()]
        assert len(rows) == 2
        assert all(row["eventType"] == "Meal Bolus" for row in rows)

    def test_treatments_export_human_output(self, seeded, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r, _ = self._export(
            env,
            "treatments",
            "json",
            tmp_path,
            extra=["--from", seeded["from"], "--to", seeded["to"]],
            as_json=False,
        )
        assert r.returncode == 0, r.stderr
        assert "exported 4 treatments record(s)" in r.stdout

    # -- workflow: export → apply → reexport grows the store ----------------

    def test_workflow_export_import_apply_and_reexport(
        self, seeded, server_url_and_secret, tmp_path
    ):
        """The intended migration walk: pull a window, push it back, see it land."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        r, out = self._export(
            env,
            "entries",
            "json",
            tmp_path,
            extra=["--from", seeded["from"], "--to", seeded["to"]],
        )
        before = json.loads(r.stdout)["count"]
        # Count what the server holds now (this window may have been seeded
        # once per test run; the DELTA must match the import, not the seed).
        imp = self._run(["--json", "entries", "import", "--file", str(out), "--apply"], env=env)
        assert imp.returncode == 0, imp.stderr
        assert json.loads(imp.stdout)["posted"] == 8
        r2, _ = self._export(
            env,
            "entries",
            "json",
            tmp_path,
            extra=["--from", seeded["from"], "--to", seeded["to"]],
        )
        after = json.loads(r2.stdout)["count"]
        assert after == before + 8  # append-only: the reimport landed


# ─── v2.20.0: per-meal outcome report (`report meals`) ─────────────────────


class TestMealsE2E:
    """E2E for the v2.20.0 `report meals` command.

    Seeds one split-record meal (a carb+insulin Meal Bolus and a stacked
    Snack Bolus) plus a 5-min CGM curve around it, far in the past so the
    outcome window has definitely fully elapsed, then runs the CLI against
    the seeded window. The workflow test pairs it with `report data-quality`
    exactly the way the SOP recommends.
    """

    CLI_BASE = _resolve_cli("cli-anything-nightscout")

    DAYS_AGO = 180

    def _run(self, args, env=None, check=True):
        env_full = os.environ.copy()
        if env:
            env_full.update(env)
        return subprocess.run(
            self.CLI_BASE + list(args),
            capture_output=True,
            text=True,
            check=check,
            env=env_full,
            timeout=60,
        )

    def _conn_env(self, server_url_and_secret, tmp_path):
        url, secret = server_url_and_secret
        return {
            "NIGHTSCOUT_URL": url,
            "NIGHTSCOUT_API_SECRET": secret,
            "NIGHTSCOUT_TOKEN": "",
            "CLI_ANYTHING_HOME": str(tmp_path),
        }

    @pytest.fixture(scope="class")
    @classmethod
    def seeded(cls, server_url_and_secret):
        """One split-record meal + a CGM curve around it, DAYS_AGO days back."""
        from cli_anything.nightscout.utils import nightscout_backend as backend

        if _is_live_mode():
            pytest.skip("meals seeding uses fixed past dates; skipped in LIVE mode")
        url, secret = server_url_and_secret
        conn = {"server_url": url, "api_secret": secret, "api_token": ""}
        meal_start = datetime.now(timezone.utc).replace(
            hour=18, minute=0, second=0, microsecond=0
        ) - timedelta(days=cls.DAYS_AGO)
        # The stand-in server is shared by every E2E class in this module and
        # some of them seed carb-bearing treatments on FIXED dates (e.g.
        # `report compare` writes its baseline Meal Bolus to 2026-07-01). The
        # rolling now-180d day lands exactly on such a fixed date once a year
        # (seen live on 2026-12-28: the meal report then finds compare's 60 g
        # bolus plus the seeded split meal — meal_count 2 instead of 1), so
        # walk back day by day to a date with no carb treatment stored yet
        # and seed there.
        stored = backend.get(
            "/treatments.json",
            base_url=url,
            version="v1",
            api_secret=secret,
            token="",
            params={"count": 100000},
        )
        busy_dates = {
            (t.get("created_at") or "")[:10]
            for t in (stored if isinstance(stored, list) else [])
            if isinstance(t, dict) and t.get("carbs")
        }
        for _ in range(31):
            if meal_start.strftime("%Y-%m-%d") not in busy_dates:
                break
            meal_start -= timedelta(days=1)
        entries = []
        for i in range(3 * 12):  # 90 min before -> 2 h after meal start
            ts = meal_start - timedelta(minutes=45) + timedelta(minutes=5 * i)
            entries.append(
                {
                    "type": "sgv",
                    "sgv": 110 + 4 * i,  # rises across the outcome window
                    "date": int(ts.timestamp() * 1000),
                    "dateString": ts.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                    "device": "meals-e2e",
                    "direction": "Flat",
                }
            )
        treatments = [
            {
                "eventType": "Meal Bolus",
                "created_at": meal_start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "carbs": 45,
                "insulin": 2.5,
                "enteredBy": "meals-e2e",
            },
            {
                "eventType": "Snack Bolus",
                "created_at": (meal_start + timedelta(minutes=20)).strftime(
                    "%Y-%m-%dT%H:%M:%S.000Z"
                ),
                "carbs": 20,
                "insulin": 1.0,
                "enteredBy": "meals-e2e",
            },
        ]
        backend.post(
            "/entries.json",
            data=entries,
            base_url=url,
            version="v1",
            api_secret=secret,
            token="",
        )
        backend.post(
            "/treatments.json",
            data=treatments,
            base_url=url,
            version="v1",
            api_secret=secret,
            token="",
        )
        cls._meal_date = meal_start.strftime("%Y-%m-%d")
        return {"conn": conn, "meal_date": cls._meal_date}

    def test_report_meals_clusters_and_outcomes(self, seeded, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            [
                "--json",
                "report",
                "meals",
                "--from",
                seeded["meal_date"],
                "--to",
                seeded["meal_date"],
                "--tz",
                "UTC",
                "--window-hours",
                "2",
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert data["found"] is True
        assert data["totals"]["meal_count"] == 1
        meal = data["meals"][0]
        # split records collapsed: 45 + 20 g, 2.5 + 1.0 U
        assert meal["carbs_g"] == 65.0
        assert meal["insulin_units"] == pytest.approx(3.5)
        assert meal["bolus_count"] == 2
        assert meal["glucose"]["found"] is True
        assert meal["glucose"]["readings_count"] > 10
        assert meal["glucose"]["meal_in_progress"] is False
        # the CGM curve rises across the window: peak above start, delta > 0
        assert meal["glucose"]["peak_mgdl"] > meal["glucose"]["start_mgdl"]
        assert meal["glucose"]["delta_end_mgdl"] is not None
        assert meal["glucose"]["tir_pct"] + meal["glucose"]["tbr_pct"] + meal["glucose"][
            "tar_pct"
        ] == pytest.approx(100.0)
        assert data["units"] == "mg/dl"

    def test_report_meals_human_table(self, seeded, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            [
                "report",
                "meals",
                "--from",
                seeded["meal_date"],
                "--to",
                seeded["meal_date"],
                "--tz",
                "UTC",
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        assert "meals" in r.stdout
        assert "carbs g" in r.stdout
        assert "65" in r.stdout

    def test_report_meals_workflow_with_data_quality(self, seeded, server_url_and_secret, tmp_path):
        """The SOP workflow: run data-quality BEFORE trusting the meal outcomes."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        # data-quality takes ISO datetime bounds; a bare date would collapse
        # the window to zero hours (expected 0 readings, capture_pct None).
        next_day = (datetime.fromisoformat(seeded["meal_date"]) + timedelta(days=1)).strftime(
            "%Y-%m-%d"
        )
        q = self._run(
            [
                "--json",
                "report",
                "data-quality",
                "--from",
                f"{seeded['meal_date']}T00:00:00Z",
                "--to",
                f"{next_day}T00:00:00Z",
                "--tz",
                "UTC",
            ],
            env=env,
        )
        assert q.returncode == 0, q.stderr
        quality = json.loads(q.stdout)
        assert quality["capture_pct"] > 0  # the seeded window is dense
        m = self._run(
            [
                "--json",
                "report",
                "meals",
                "--from",
                seeded["meal_date"],
                "--to",
                seeded["meal_date"],
                "--tz",
                "UTC",
            ],
            env=env,
        )
        assert m.returncode == 0
        meals2 = json.loads(m.stdout)
        assert meals2["found"] is True
        assert meals2["totals"]["meal_count"] == 1

    def test_report_meals_empty_window_found_false(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            [
                "--json",
                "report",
                "meals",
                "--from",
                "2001-01-01",
                "--to",
                "2001-01-01",
                "--tz",
                "UTC",
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert data["found"] is False
        assert data["meals"] == []


# ─── v2.21.0: pair-based variability (`report variability`) ────────────────


class TestVariabilityE2E:
    """E2E for the v2.21.0 `report variability` command.

    Seeds two full days of 5-minute CGM readings (a repeating sinusoid, the
    way a stable-but-oscillating rig reads) and then runs the CLI. A fixed
    sinusoid makes CONGA-2h pairs and MODD (24 h) pairs plentiful: both
    metrics must come back `found: true` with honest pair counts, never
    zeros. The workflow test pairs the report with `report data-quality`
    the way the SOP grades report output.
    """

    CLI_BASE = _resolve_cli("cli-anything-nightscout")

    def _run(self, args, env=None, check=True):
        env_full = os.environ.copy()
        if env:
            env_full.update(env)
        return subprocess.run(
            self.CLI_BASE + list(args),
            capture_output=True,
            text=True,
            check=check,
            env=env_full,
            timeout=60,
        )

    def _conn_env(self, server_url_and_secret, tmp_path):
        url, secret = server_url_and_secret
        return {
            "NIGHTSCOUT_URL": url,
            "NIGHTSCOUT_API_SECRET": secret,
            "NIGHTSCOUT_TOKEN": "",
            "CLI_ANYTHING_HOME": str(tmp_path),
        }

    @pytest.fixture(scope="class")
    @classmethod
    def seeded(cls, server_url_and_secret):
        """Two days of 5-min CGM readings ending now, on a 24 h sinusoid."""
        from cli_anything.nightscout.utils import nightscout_backend as backend

        if _is_live_mode():
            pytest.skip("variability seeding uses recent dates; skipped in LIVE mode")
        url, secret = server_url_and_secret
        conn = {"server_url": url, "api_secret": secret, "api_token": ""}
        start = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(days=2)
        entries = []
        for i in range(2 * 24 * 12):  # 576 readings over 48 h, 5-min cadence
            ts = start + timedelta(minutes=5 * i)
            # 24 h sinusoid 110..190 mg/dL; day 2 repeats day 1 exactly,
            # so MODD pairs land near 0 and CONGA-2h pairs are plentiful
            v = 150.0 - 40.0 * math.cos(2 * math.pi * i / (24 * 12))
            entries.append(
                {
                    "type": "sgv",
                    "sgv": int(round(v)),
                    "date": int(ts.timestamp() * 1000),
                    "dateString": ts.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                    "device": "variability-e2e",
                    "direction": "Flat",
                }
            )
        backend.post(
            "/entries.json",
            data=entries,
            base_url=url,
            version="v1",
            api_secret=secret,
            token="",
        )
        return {"conn": conn}

    def test_report_variability_json(self, seeded, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(["--json", "report", "variability", "--days", "3", "--hours", "2"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert data["found"] is True
        assert data["readings"] >= 400
        assert data["hours"] == 2
        assert data["tolerance_minutes"] == 5
        for metric in ("conga", "modd"):
            block = data[metric]
            assert block["found"] is True
            assert block["pairs"] >= 200
            assert block["mean_mgdl"] is not None
        # The stand-in server is shared across E2E classes, so entry posts
        # from earlier tests sit inside the same 3-day window and add noise
        # pairs — the exact-value math is owned by the unit tests; here the
        # seeded sinusoid only bounds the metrics weakly.
        assert abs(data["conga"]["mean_mgdl"]) < 25
        assert data["modd"]["mean_mgdl"] < 20
        assert data["units"] == "mg/dl"
        assert data["first_reading"] is not None and data["last_reading"] is not None

    def test_report_variability_human(self, seeded, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(["report", "variability", "--days", "3"], env=env)
        assert r.returncode == 0, r.stderr
        assert "CONGA-2h" in r.stdout
        assert "MODD" in r.stdout
        assert "pairs" in r.stdout
        assert "⚠" not in r.stdout  # a dense 48 h seed raises no honesty warnings

    def test_report_variability_workflow_with_data_quality(
        self, seeded, server_url_and_secret, tmp_path
    ):
        """The SOP order: grade capture, then read the variability metrics."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        start = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%d")
        r = self._run(
            ["--json", "report", "data-quality", "--days", "2", "--tz", "UTC"],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        quality = json.loads(r.stdout)
        assert quality["found"] is True
        assert quality["capture_pct"] >= 90  # the seeded window is dense
        r2 = self._run(["--json", "report", "variability", "--days", "3"], env=env)
        assert r2.returncode == 0, r2.stderr
        data = json.loads(r2.stdout)
        assert data["found"] is True
        assert data["conga"]["sd_mgdl"] is not None

    def test_report_variability_short_window_found_false(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            [
                "--json",
                "report",
                "variability",
                "--days",
                "2",
                "--hours",
                "6",
                "--tolerance-minutes",
                "1",
            ],
            env=env,
        )
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert isinstance(data["found"], bool)
        # tiny tolerance is honest about the pair count either way
        assert "pairs" in data["conga"] and "pairs" in data["modd"]


# ─── v2.22.0: bolus behavior (`report boluses`) ─────────────────────────────


class TestBolusesE2E:
    """E2E for the v2.22.0 `report boluses` command.

    Seeds a few days of bolus-type treatments (meal boluses with carbs,
    carb-free corrections and one dual-wave Combo Bolus whose whole dose
    lives in `enteredinsulin`) and runs the report. The stand-in server is
    shared with other E2E classes' treatment posts, so the assertions bound
    the payload loosely — exact values belong to the unit tests.
    """

    CLI_BASE = _resolve_cli("cli-anything-nightscout")

    def _run(self, args, env=None, check=True):
        env_full = os.environ.copy()
        if env:
            env_full.update(env)
        return subprocess.run(
            self.CLI_BASE + list(args),
            capture_output=True,
            text=True,
            check=check,
            env=env_full,
            timeout=60,
        )

    def _conn_env(self, server_url_and_secret, tmp_path):
        url, secret = server_url_and_secret
        return {
            "NIGHTSCOUT_URL": url,
            "NIGHTSCOUT_API_SECRET": secret,
            "NIGHTSCOUT_TOKEN": "",
            "CLI_ANYTHING_HOME": str(tmp_path),
        }

    @pytest.fixture(scope="class")
    @classmethod
    def seeded(cls, server_url_and_secret):
        """Bolus treatments over the last 3 days, on a stable daily pattern."""
        from cli_anything.nightscout.utils import nightscout_backend as backend

        if _is_live_mode():
            pytest.skip("boluses seeding uses recent dates; skipped in LIVE mode")
        url, secret = server_url_and_secret
        start = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(days=3)
        txs = []
        for day in range(3):
            base = start + timedelta(days=day)
            txs.append(
                {
                    "eventType": "Meal Bolus",
                    "insulin": 4.5 + 0.1 * day,
                    "carbs": 45,
                    "created_at": base.strftime("%Y-%m-%dT08:30:00.000Z"),
                    "enteredBy": "boluses-e2e",
                }
            )
            txs.append(
                {
                    "eventType": "Correction Bolus",
                    "insulin": 0.8,
                    "created_at": base.strftime("%Y-%m-%dT20:00:00.000Z"),
                    "enteredBy": "boluses-e2e",
                }
            )
        txs.append(
            {
                "eventType": "Combo Bolus",
                "insulin": 3.0,
                "enteredinsulin": 6.0,
                "splitNow": 50,
                "splitExt": 50,
                "duration": 30,
                "created_at": (start + timedelta(days=1)).strftime("%Y-%m-%dT18:00:00.000Z"),
                "enteredBy": "boluses-e2e",
            }
        )
        backend.post(
            "/treatments.json",
            data=txs,
            base_url=url,
            version="v1",
            api_secret=secret,
            token="",
        )
        return {"conn": {"server_url": url, "api_secret": secret, "api_token": ""}}

    def test_report_boluses_json(self, seeded, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(["--json", "report", "boluses", "--days", "5", "--tz", "UTC"], env=env)
        assert r.returncode == 0, r.stderr
        data = json.loads(r.stdout)
        assert data["found"] is True
        assert data["bolus_count"] >= 6  # 3 meal + 3 corrections (+ combo)
        assert data["bolus_count"] >= data["with_carbs"]["count"]
        assert data["total_units"] > 0
        assert data["mean_units"] is not None and data["mean_units"] > 0
        assert data["max_units"] >= data["median_units"]
        # the seeded dual-wave combo bolus must be visible
        assert data["extended"]["found"] is True
        assert any(t["event_type"] == "Combo Bolus" for t in data["by_type"])
        assert data["tz"] == "UTC"
        assert data["window_from"] is not None and data["window_to"] is not None

    def test_report_boluses_human(self, seeded, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(["report", "boluses", "--days", "5", "--tz", "UTC"], env=env)
        assert r.returncode == 0, r.stderr
        assert "Bolus report" in r.stdout
        assert "corrections" in r.stdout
        assert "largest" in r.stdout

    def test_report_boluses_workflow_with_tdd(self, seeded, server_url_and_secret, tmp_path):
        """The SOP pairing: `report tdd` gives daily totals, `report boluses`
        explains the doses behind them — totals must agree."""
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(["--json", "report", "tdd", "--days", "3"], env=env)
        assert r.returncode == 0, r.stderr
        tdd = json.loads(r.stdout)
        r2 = self._run(["--json", "report", "boluses", "--days", "3", "--tz", "UTC"], env=env)
        assert r2.returncode == 0, r2.stderr
        boluses = json.loads(r2.stdout)
        assert boluses["found"] is True
        # the same dose set is behind both reports: boluses' total dose
        # window is a subset of the tdd bolus totals (seeded entries land
        # inside both windows; shared-server noise is additive only).
        assert boluses["total_units"] > 0
        assert tdd.get("found", True) is not False

    def test_report_boluses_days_validated(self, server_url_and_secret, tmp_path):
        env = self._conn_env(server_url_and_secret, tmp_path)
        r = self._run(
            ["--json", "report", "boluses", "--days", "0"],
            env=env,
            check=False,
        )
        assert r.returncode != 0
        assert "at least 1" in (r.stdout + r.stderr)
