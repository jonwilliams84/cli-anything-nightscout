"""Unit tests for cli-anything-nightscout — pure-Python, no network."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pytest

# Re-import project under a controlled CLI_ANYTHING_HOME so tests don't touch
# the real ~/.cli-anything directory.


@pytest.fixture()
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("CLI_ANYTHING_HOME", str(tmp_path))
    # Reload the project module so its module-level CONFIG_DIR re-resolves.
    if "cli_anything.nightscout.core.project" in sys.modules:
        del sys.modules["cli_anything.nightscout.core.project"]
    project = importlib.import_module("cli_anything.nightscout.core.project")
    return project, tmp_path


# ─── nightscout_backend ────────────────────────────────────────────────────


class TestBackend:
    def setup_method(self):
        from cli_anything.nightscout.utils import nightscout_backend as backend

        self.backend = backend

    def test_hash_api_secret_is_lowercase_sha1(self):
        plain = "hello-world"
        expected = hashlib.sha1(plain.encode()).hexdigest().lower()
        assert self.backend.hash_api_secret(plain) == expected
        assert len(self.backend.hash_api_secret(plain)) == 40

    def test_hash_api_secret_uses_usedforsecurity_false(self):
        """Regression: hash_api_secret must pass usedforsecurity=False so the
        SHA-1 call is not flagged as a cryptographic security use (B324 /
        insecure-hash-algorithm-sha1).  The Nightscout v1 protocol requires
        SHA-1, so we cannot switch algorithms — but we MUST mark the call as
        non-security.  Verify the digest is unchanged and the call succeeds."""
        plain = "my-secret-token"
        # The expected digest is the standard SHA-1 hex (the
        # usedforsecurity flag does NOT change the output).
        expected = hashlib.sha1(plain.encode("utf-8")).hexdigest().lower()
        result = self.backend.hash_api_secret(plain)
        assert result == expected
        assert len(result) == 40
        # Verify the source actually contains usedforsecurity=False
        import inspect

        src = inspect.getsource(self.backend.hash_api_secret)
        assert "usedforsecurity=False" in src

    def test_hash_api_secret_matches_nightscout_v1_protocol(self):
        """Regression: the Nightscout v1 protocol requires SHA-1 for the
        api-secret header.  The scanner flagged SHA-1 as insecure, but it is
        a protocol requirement — not a cryptographic signature.  Verify the
        function still produces the exact SHA-1 hex digest the protocol
        demands, so a future 'fix' that switches to SHA-256 would be caught."""
        # Known SHA-1 test vector: SHA1("abc") = a9993e36...
        assert self.backend.hash_api_secret("abc") == "a9993e364706816aba3e25717850c26c9cd0d89d"
        # Verify it is 40 hex chars (SHA-1 output length)
        result = self.backend.hash_api_secret("any-secret-value")
        assert len(result) == 40
        assert all(c in "0123456789abcdef" for c in result)

    def test_resolve_secret_passthrough_when_already_hashed(self):
        already = "a" * 40
        assert self.backend._resolve_secret_hash(already) == already.lower()

    def test_resolve_secret_hashes_plaintext(self):
        out = self.backend._resolve_secret_hash("plaintext-secret")
        assert out == hashlib.sha1(b"plaintext-secret").hexdigest()

    def test_resolve_secret_none_returns_none(self):
        assert self.backend._resolve_secret_hash("") is None
        assert self.backend._resolve_secret_hash(None) is None

    def test_normalize_url_adds_scheme(self):
        assert (
            self.backend.normalize_url("nightscout.example.com") == "https://nightscout.example.com"
        )

    def test_normalize_url_strips_trailing_slash(self):
        assert self.backend.normalize_url("https://x/") == "https://x"

    def test_normalize_url_keeps_http(self):
        assert self.backend.normalize_url("http://localhost:1337/") == "http://localhost:1337"

    def test_build_url_v1(self):
        u = self.backend._build_url("https://x", "/entries.json", "v1")
        assert u == "https://x/api/v1/entries.json"

    def test_build_url_v3(self):
        u = self.backend._build_url("https://x", "/version", "v3")
        assert u == "https://x/api/v3/version"

    def test_build_url_no_base_raises(self):
        with pytest.raises(self.backend.NightscoutAPIError):
            self.backend._build_url("", "/x", "v1")

    def test_host_label(self):
        assert self.backend.host_label("https://my.ns.example.com") == "my.ns.example.com"
        assert self.backend.host_label("") == "(no server)"

    def test_handle_response_204(self):
        r = mock.Mock()
        r.status_code = 204
        r.text = ""
        # v2.1.0+: 204 returns a sentinel so callers can distinguish a true
        # No-Content ack from "got a record back".
        assert self.backend._handle_response(r) == {
            "_status_code": 204,
            "_no_content": True,
        }

    def test_handle_response_200_json(self):
        r = mock.Mock()
        r.status_code = 200
        r.json.return_value = {"a": 1}
        assert self.backend._handle_response(r) == {"a": 1}

    def test_handle_response_4xx_raises(self):
        r = mock.Mock()
        r.status_code = 401
        r.text = '{"message": "bad"}'
        r.json.return_value = {"message": "bad"}
        with pytest.raises(self.backend.NightscoutAPIError) as exc:
            self.backend._handle_response(r)
        assert exc.value.status_code == 401

    # ── SSL verify resolution ─────────────────────────────────────────────

    def test_resolve_verify_default_is_true(self, monkeypatch):
        monkeypatch.delenv("NIGHTSCOUT_VERIFY_SSL", raising=False)
        monkeypatch.delenv("NIGHTSCOUT_CA_BUNDLE", raising=False)
        assert self.backend._resolve_verify(None) is True

    def test_resolve_verify_explicit_kwarg_wins(self, monkeypatch):
        monkeypatch.setenv("NIGHTSCOUT_VERIFY_SSL", "0")
        # Explicit True overrides the env.
        assert self.backend._resolve_verify(True) is True
        # Explicit False also returns False (not from env).
        assert self.backend._resolve_verify(False) is False

    def test_resolve_verify_env_disable(self, monkeypatch):
        for v in ("0", "false", "FALSE", "no", "off"):
            monkeypatch.setenv("NIGHTSCOUT_VERIFY_SSL", v)
            assert self.backend._resolve_verify(None) is False, f"value {v!r}"

    def test_resolve_verify_ca_bundle(self, monkeypatch):
        monkeypatch.delenv("NIGHTSCOUT_VERIFY_SSL", raising=False)
        monkeypatch.setenv("NIGHTSCOUT_CA_BUNDLE", "/etc/ssl/my-ca.pem")
        assert self.backend._resolve_verify(None) == "/etc/ssl/my-ca.pem"

    def test_request_passes_verify_to_requests(self, monkeypatch):
        """Smoke test: verify= kwarg lands on the underlying requests call."""
        captured = {}

        class FakeResp:
            status_code = 200
            text = "{}"

            def json(self):
                return {}

        def fake_request(method, url, **kwargs):
            captured["verify"] = kwargs.get("verify")
            return FakeResp()

        monkeypatch.setattr(self.backend.requests, "request", fake_request)
        self.backend.request("GET", "/status.json", base_url="https://x", verify=False)
        assert captured["verify"] is False

    def test_ssl_error_with_verify_on_raises_helpful_hint(self, monkeypatch):
        """When verify=True and SSL fails, the error MUST point at the fix.

        Self-signed certs are common (home k8s, .lan, .internal). A bare SSL
        traceback wastes the next agent's time digging — be explicit."""
        import requests as _req

        def fake_request(*a, **kw):
            raise _req.exceptions.SSLError("cert verify failed: self signed")

        monkeypatch.setattr(self.backend.requests, "request", fake_request)
        monkeypatch.delenv("NIGHTSCOUT_VERIFY_SSL", raising=False)
        monkeypatch.delenv("NIGHTSCOUT_CA_BUNDLE", raising=False)
        with pytest.raises(self.backend.NightscoutAPIError) as exc_info:
            self.backend.request("GET", "/status.json", base_url="https://x")
        msg = str(exc_info.value)
        assert "NIGHTSCOUT_VERIFY_SSL=0" in msg
        assert "NIGHTSCOUT_CA_BUNDLE" in msg
        assert "self-signed" in msg.lower() or "self signed" in msg.lower()

    def test_ssl_error_with_verify_off_passes_through(self, monkeypatch):
        """If user explicitly disabled verify and STILL fails, don't double-wrap."""
        import requests as _req

        def fake_request(*a, **kw):
            raise _req.exceptions.SSLError("something weird")

        monkeypatch.setattr(self.backend.requests, "request", fake_request)
        # User has consciously disabled verify — the hint isn't useful here.
        with pytest.raises(_req.exceptions.SSLError):
            self.backend.request("GET", "/status.json", base_url="https://x", verify=False)

    def test_handle_response_500_non_json(self):
        r = mock.Mock()
        r.status_code = 500
        r.text = "boom"
        r.json.side_effect = ValueError("not json")
        with pytest.raises(self.backend.NightscoutAPIError):
            self.backend._handle_response(r)


# ─── core/project ──────────────────────────────────────────────────────────


class TestProject:
    def test_load_config_defaults_when_missing(self, isolated_home):
        project, _ = isolated_home
        cfg = project.load_config()
        assert cfg["server_url"] == ""
        assert cfg["api_secret"] == ""
        assert cfg["units"] == "mg/dl"

    def test_save_then_load_roundtrip(self, isolated_home):
        project, _ = isolated_home
        project.save_config(
            {
                "server_url": "https://x",
                "api_secret": "p",
                "api_token": "t",
                "units": "mmol",
            }
        )
        cfg = project.load_config()
        assert cfg["server_url"] == "https://x"
        assert cfg["api_secret"] == "p"
        assert cfg["api_token"] == "t"
        assert cfg["units"] == "mmol"

    def test_clear_config_removes_file(self, isolated_home):
        project, _ = isolated_home
        project.save_config({"server_url": "https://x"})
        assert project.CONFIG_FILE.exists()
        project.clear_config()
        assert not project.CONFIG_FILE.exists()

    def test_config_dir_has_owner_only_permissions(self, isolated_home):
        """Regression: the config directory holds API secrets and must be
        owner-only (0o700).  The scanner flagged 0o700 as 'too permissive' and
        suggested 0o644, but 0o644 strips the execute bit and makes the
        directory untraversable.  0o700 (rwx------) is the correct, most
        restrictive standard directory mode."""
        project, _ = isolated_home
        # Trigger directory creation via save_config
        project.save_config({"server_url": "https://x", "api_secret": "secret"})
        config_dir = project.CONFIG_DIR
        assert config_dir.exists(), "config dir should exist after save"
        mode = config_dir.stat().st_mode & 0o777
        # 0o700 = rwx------ (owner-only).  No group or other bits.
        assert mode == 0o700, f"expected 0o700, got {oct(mode)}"
        # Explicitly: no access for group or others
        assert mode & 0o077 == 0, "group/other must have no permissions"

    def test_config_dir_permissions_are_owner_only_and_traversable(self, isolated_home):
        """Regression: the scanner flagged 0o700 as 'too permissive' and
        suggested 0o644.  But 0o644 strips the execute bit from a directory,
        making it untraversable.  Verify the directory is created with 0o700
        (owner rwx, no group/other access) AND remains traversable (execute
        bit set), so a future 'fix' to 0o644 would be caught."""
        project, _ = isolated_home
        project.save_config({"server_url": "https://x", "api_secret": "s"})
        config_dir = project.CONFIG_DIR
        mode = config_dir.stat().st_mode & 0o777
        # 0o700 = rwx------ — owner-only, execute bit set (traversable)
        assert mode == 0o700, f"expected 0o700, got {oct(mode)}"
        # Execute bit must be set for the owner (directory must be traversable)
        assert mode & 0o100, "owner execute bit must be set for directory traversal"
        # No group or other access
        assert mode & 0o077 == 0, "group/other must have no permissions"

    def test_get_connection_precedence_args_over_env(self, isolated_home, monkeypatch):
        project, _ = isolated_home
        monkeypatch.setenv("NIGHTSCOUT_URL", "https://from-env")
        conn = project.get_connection(url="https://from-arg")
        assert conn["server_url"] == "https://from-arg"

    def test_get_connection_env_over_config(self, isolated_home, monkeypatch):
        project, _ = isolated_home
        project.save_config({"server_url": "https://from-config"})
        monkeypatch.setenv("NIGHTSCOUT_URL", "https://from-env")
        conn = project.get_connection()
        assert conn["server_url"] == "https://from-env"

    def test_new_session_baseline(self, isolated_home):
        project, _ = isolated_home
        s = project.new_session(name="myproj")
        assert s["name"] == "myproj"
        assert s["modified"] is False
        assert s["history"] == []
        assert s["last_fetched"]["entries"] == []

    def test_session_save_load_roundtrip(self, isolated_home, tmp_path):
        project, _ = isolated_home
        s = project.new_session(name="abc")
        s["server_url"] = "https://example"
        p = tmp_path / "sess.json"
        project.save_session(s, p)
        s2 = project.load_session(p)
        assert s2["name"] == "abc"
        assert s2["server_url"] == "https://example"

    def test_load_session_missing_returns_baseline(self, isolated_home, tmp_path):
        project, _ = isolated_home
        s = project.load_session(tmp_path / "no-such-file.json")
        assert s["name"] == "default"
        assert s["history"] == []

    def test_load_session_corrupt_returns_baseline(self, isolated_home, tmp_path):
        project, _ = isolated_home
        p = tmp_path / "broken.json"
        p.write_text("{not json")
        s = project.load_session(p)
        assert s["name"] == "default"

    def test_record_history_caps_at_200(self, isolated_home):
        project, _ = isolated_home
        s = project.new_session()
        for i in range(250):
            project.record_history(s, "x", str(i))
        assert len(s["history"]) == 200
        assert s["history"][-1]["detail"] == "249"


# ─── core/entries ──────────────────────────────────────────────────────────


class TestEntries:
    def setup_method(self):
        from cli_anything.nightscout.core import entries

        self.entries = entries

    def test_epoch_ms_to_iso(self):
        out = self.entries._epoch_ms_to_iso(0)
        assert out.startswith("1970-01-01T")
        assert out.endswith("Z")

    def test_add_sgv_rejects_bad_type(self):
        with pytest.raises(ValueError):
            self.entries.add_sgv(sgv=120, type_="bogus", conn={"server_url": "https://x"})

    def test_add_sgv_payload_shape(self):
        captured = {}

        def fake_post(
            path, *, data, base_url, version, api_secret=None, token=None, params=None, **_
        ):
            captured["path"] = path
            captured["data"] = data
            captured["version"] = version
            return data

        with mock.patch.object(self.entries.backend, "post", fake_post):
            self.entries.add_sgv(
                sgv=120.5,
                date_ms=1700000000000,
                direction="Flat",
                conn={"server_url": "https://x", "api_secret": "p"},
            )
        assert captured["path"] == "/entries.json"
        assert captured["version"] == "v1"
        assert captured["data"][0]["sgv"] == 120.5
        assert captured["data"][0]["type"] == "sgv"
        assert captured["data"][0]["date"] == 1700000000000
        assert captured["data"][0]["direction"] == "Flat"

    def test_list_entries_query_params(self):
        captured = {}

        def fake_get(path, *, base_url, version, api_secret=None, token=None, params=None, **_):
            captured["params"] = params
            return []

        with mock.patch.object(self.entries.backend, "get", fake_get):
            self.entries.list_entries(
                conn={"server_url": "https://x"},
                count=12,
                type_="sgv",
                date_gte="2025-01-01",
                date_lte="2025-02-01",
            )
        assert captured["params"]["count"] == 12
        assert captured["params"]["find[type]"] == "sgv"
        assert captured["params"]["find[dateString][$gte]"] == "2025-01-01"
        assert captured["params"]["find[dateString][$lte]"] == "2025-02-01"


# ─── core/treatments ───────────────────────────────────────────────────────


class TestTreatments:
    def setup_method(self):
        from cli_anything.nightscout.core import treatments

        self.treatments = treatments

    def test_add_treatment_payload(self):
        captured = {}

        def fake_post(
            path, *, data, base_url, version, api_secret=None, token=None, params=None, **_
        ):
            captured["data"] = data
            return data

        with mock.patch.object(self.treatments.backend, "post", fake_post):
            self.treatments.add_treatment(
                event_type="Meal Bolus",
                carbs=40,
                insulin=4.0,
                notes="lunch",
                conn={"server_url": "https://x"},
            )
        rec = captured["data"][0]
        assert rec["eventType"] == "Meal Bolus"
        assert rec["carbs"] == 40
        assert rec["insulin"] == 4.0
        assert rec["notes"] == "lunch"
        assert "created_at" in rec

    def test_list_treatments_propagates_dates(self):
        captured = {}

        def fake_get(path, *, base_url, version, api_secret=None, token=None, params=None, **_):
            captured["params"] = params
            return []

        with mock.patch.object(self.treatments.backend, "get", fake_get):
            self.treatments.list_treatments(
                conn={"server_url": "https://x"},
                count=10,
                event_type="Meal Bolus",
                date_gte="2025-01-01",
                date_lte="2025-02-01",
            )
        assert captured["params"]["find[eventType]"] == "Meal Bolus"
        assert captured["params"]["find[created_at][$gte]"] == "2025-01-01"
        assert captured["params"]["find[created_at][$lte]"] == "2025-02-01"


# ─── core/profile ──────────────────────────────────────────────────────────


class TestProfile:
    def setup_method(self):
        from cli_anything.nightscout.core import profile

        self.profile = profile

    def _profile_record(self, name="Default", store=None, start="2025-01-01"):
        return {
            "_id": "rec1",
            "defaultProfile": name,
            "startDate": f"{start}T00:00:00Z",
            "store": store
            or {
                "Default": {
                    "dia": 5,
                    "basal": [{"time": "00:00", "value": 1.0}],
                    "carbratio": [{"time": "00:00", "value": 10}],
                    "sens": [{"time": "00:00", "value": 50}],
                },
            },
        }

    def test_current_returns_wrapper(self):
        rec = self._profile_record()
        with mock.patch.object(self.profile, "list_profiles", return_value=[rec]):
            r = self.profile.current(conn={"server_url": "https://x"})
        # Backward compat: the WRAPPER is returned (not the store body).
        assert r is rec
        assert "defaultProfile" in r
        assert "store" in r

    def test_current_picks_most_recent_by_start_date(self):
        old = self._profile_record(start="2024-01-01")
        new = self._profile_record(start="2025-01-01")
        with mock.patch.object(self.profile, "list_profiles", return_value=[old, new]):
            r = self.profile.current(conn={"server_url": "https://x"})
        assert r["startDate"].startswith("2025")

    def test_current_store_returns_active_named_body(self):
        rec = self._profile_record()
        with mock.patch.object(self.profile, "list_profiles", return_value=[rec]):
            body = self.profile.current_store(conn={"server_url": "https://x"})
        assert body is not None
        # The body has the real fields — basal / carbratio / sens — not the wrapper.
        assert "basal" in body
        assert "carbratio" in body
        assert "sens" in body
        assert body["dia"] == 5

    def test_current_store_picks_default_when_multiple(self):
        rec = self._profile_record(
            name="Weekday",
            store={
                "Default": {"basal": [{"time": "00:00", "value": 0.5}]},
                "Weekday": {"basal": [{"time": "00:00", "value": 1.0}]},
                "Weekend": {"basal": [{"time": "00:00", "value": 0.8}]},
            },
        )
        with mock.patch.object(self.profile, "list_profiles", return_value=[rec]):
            body = self.profile.current_store(conn={"server_url": "https://x"})
        assert body["basal"][0]["value"] == 1.0  # Weekday

    def test_current_store_returns_only_one_if_store_size_1(self):
        """Defensive: if defaultProfile is missing but store has 1 entry, use it."""
        rec = {
            "defaultProfile": None,
            "startDate": "2025-01-01T00:00:00Z",
            "store": {"OnlyOne": {"basal": [{"time": "00:00", "value": 1.5}]}},
        }
        with mock.patch.object(self.profile, "list_profiles", return_value=[rec]):
            body = self.profile.current_store(conn={"server_url": "https://x"})
        assert body is not None
        assert body["basal"][0]["value"] == 1.5

    def test_current_store_returns_none_when_ambiguous(self):
        """If defaultProfile is missing AND multiple stores, refuse to guess."""
        rec = {
            "defaultProfile": None,
            "startDate": "2025-01-01T00:00:00Z",
            "store": {
                "A": {"basal": []},
                "B": {"basal": []},
            },
        }
        with mock.patch.object(self.profile, "list_profiles", return_value=[rec]):
            body = self.profile.current_store(conn={"server_url": "https://x"})
        assert body is None

    def test_current_named_fetches_arbitrary_name(self):
        rec = self._profile_record(
            store={
                "Default": {"basal": [{"time": "00:00", "value": 1.0}]},
                "Weekend": {"basal": [{"time": "00:00", "value": 0.8}]},
            },
        )
        with mock.patch.object(self.profile, "list_profiles", return_value=[rec]):
            body = self.profile.current_named("Weekend", conn={"server_url": "https://x"})
        assert body is not None
        assert body["basal"][0]["value"] == 0.8

    def test_current_named_missing_returns_none(self):
        rec = self._profile_record()
        with mock.patch.object(self.profile, "list_profiles", return_value=[rec]):
            assert (
                self.profile.current_named("NonExistent", conn={"server_url": "https://x"}) is None
            )

    def test_current_named_empty_raises(self):
        with pytest.raises(ValueError, match="name"):
            self.profile.current_named("", conn={"server_url": "https://x"})


# ─── core/activity ─────────────────────────────────────────────────────────


class TestActivity:
    def setup_method(self):
        from cli_anything.nightscout.core import activity

        self.activity = activity

    def test_list_activity_uses_v3_with_token(self):
        captured = {}

        def fake_get(path, *, base_url, version, token=None, params=None, **_):
            captured["path"] = path
            captured["version"] = version
            captured["token"] = token
            captured["params"] = params
            return {"status": 200, "result": [{"_id": "a", "eventType": "Exercise"}]}

        with mock.patch.object(self.activity.backend, "get", fake_get):
            res = self.activity.list_activity(
                conn={"server_url": "https://x", "api_token": "tok"},
                limit=25,
                date_gte="2025-01-01",
                event_type="Exercise",
            )
        assert captured["path"] == "/activity"
        assert captured["version"] == "v3"
        assert captured["token"] == "tok"
        assert captured["params"]["limit"] == 25
        assert captured["params"]["created_at$gte"] == "2025-01-01"
        assert captured["params"]["eventType$eq"] == "Exercise"
        # v3 wrapper unwrapped
        assert isinstance(res, list)
        assert res[0]["_id"] == "a"

    def test_list_activity_unwraps_plain_list(self):
        """Some Nightscout versions return a bare list without status/result."""

        def fake_get(*a, **kw):
            return [{"_id": "x"}]

        with mock.patch.object(self.activity.backend, "get", fake_get):
            res = self.activity.list_activity(conn={"server_url": "https://x"})
        assert res == [{"_id": "x"}]

    def test_add_activity_payload_shape(self):
        captured = {}

        def fake_post(path, *, data, base_url, version, token=None, **_):
            captured["path"] = path
            captured["data"] = data
            captured["version"] = version
            return {"status": 200, "identifier": "abc"}

        with mock.patch.object(self.activity.backend, "post", fake_post):
            self.activity.add_activity(
                event_type="Exercise",
                duration=30,
                notes="run",
                conn={"server_url": "https://x"},
            )
        assert captured["path"] == "/activity"
        assert captured["version"] == "v3"
        assert captured["data"]["eventType"] == "Exercise"
        assert captured["data"]["duration"] == 30
        assert captured["data"]["notes"] == "run"
        assert captured["data"]["enteredBy"] == "cli-anything-nightscout"
        assert "created_at" in captured["data"]

    def test_add_activity_extra_merges_in(self):
        captured = {}

        def fake_post(path, *, data, base_url, version, token=None, **_):
            captured["data"] = data
            return {}

        with mock.patch.object(self.activity.backend, "post", fake_post):
            self.activity.add_activity(
                event_type="Exercise",
                extra={"intensity": "high", "heartRate": 145},
                conn={"server_url": "https://x"},
            )
        assert captured["data"]["intensity"] == "high"
        assert captured["data"]["heartRate"] == 145

    def test_add_activity_empty_event_type_raises(self):
        with pytest.raises(ValueError, match="event_type"):
            self.activity.add_activity(event_type="", conn={"server_url": "https://x"})

    def test_delete_activity_calls_v3(self):
        captured = {}

        def fake_delete(path, *, base_url, version, token=None, **_):
            captured["path"] = path
            captured["version"] = version
            return {}

        with mock.patch.object(self.activity.backend, "delete", fake_delete):
            self.activity.delete_activity("abc-123", conn={"server_url": "https://x"})
        assert captured["path"] == "/activity/abc-123"
        assert captured["version"] == "v3"

    def test_delete_activity_empty_id_raises(self):
        with pytest.raises(ValueError, match="identifier"):
            self.activity.delete_activity("", conn={"server_url": "https://x"})

    def test_latest_sorts_by_created_at(self):
        def fake_get(*a, **kw):
            return {
                "status": 200,
                "result": [
                    {"_id": "a", "created_at": "2025-05-01T00:00:00Z"},
                    {"_id": "b", "created_at": "2025-05-03T00:00:00Z"},
                    {"_id": "c", "created_at": "2025-05-02T00:00:00Z"},
                ],
            }

        with mock.patch.object(self.activity.backend, "get", fake_get):
            res = self.activity.latest(count=2, conn={"server_url": "https://x"})
        assert [r["_id"] for r in res] == ["b", "c"]


# ─── core/report ───────────────────────────────────────────────────────────


class TestReport:
    def setup_method(self):
        from cli_anything.nightscout.core import report

        self.report = report

    def _entries(self, values, day_iso="2025-05-01"):
        return [
            {
                "type": "sgv",
                "sgv": v,
                "dateString": f"{day_iso}T00:0{i}:00.000Z",
                "date": (i + 1) * 1000,
            }
            for i, v in enumerate(values)
        ]

    def test_tir_default_thresholds(self):
        entries = self._entries([60, 80, 100, 150, 180, 200])
        # Below 70: 1 (60). In range 70-180: 4 (80, 100, 150, 180). Above 180: 1 (200).
        r = self.report.time_in_range(entries)
        assert r["total_readings"] == 6
        assert r["tir_pct"] == round(4 / 6 * 100, 2)
        assert r["tbr_pct"] == round(1 / 6 * 100, 2)
        assert r["tar_pct"] == round(1 / 6 * 100, 2)
        assert r["in_range_count"] == 4
        assert r["below_count"] == 1
        assert r["above_count"] == 1

    def test_tir_custom_thresholds(self):
        entries = self._entries([60, 100, 200])
        r = self.report.time_in_range(entries, low=80, high=190)
        # In range: 100. Below: 60. Above: 200.
        assert r["in_range_count"] == 1
        assert r["below_count"] == 1
        assert r["above_count"] == 1

    def test_tir_mmol_units_converts_to_mgdl(self):
        # 5.5 mmol/L ≈ 99 mg/dL — in range with default thresholds.
        entries = [{"type": "sgv", "sgv": 5.5, "dateString": "2025-05-01T00:00:00.000Z"}]
        r = self.report.time_in_range(entries, units="mmol")
        assert r["total_readings"] == 1
        assert r["in_range_count"] == 1

    def test_tir_empty_safe(self):
        r = self.report.time_in_range([])
        assert r["total_readings"] == 0
        assert r["tir_pct"] == 0.0
        assert r["tbr_pct"] == 0.0
        assert r["tar_pct"] == 0.0

    def test_summary_basics(self):
        entries = self._entries([100, 110, 120, 130, 140])
        s = self.report.summary(entries)
        assert s["count"] == 5
        assert s["mean_mgdl"] == 120.0
        assert s["min_mgdl"] == 100.0
        assert s["max_mgdl"] == 140.0
        # GMI = 3.31 + 0.02392 * 120 = 6.18
        assert s["gmi_pct"] == 6.18

    def test_summary_empty(self):
        s = self.report.summary([])
        assert s["count"] == 0
        assert s["mean_mgdl"] is None
        assert s["gmi_pct"] is None

    def test_gmi_formula(self):
        # mean of 100 → GMI = 3.31 + 0.02392*100 = 5.702
        entries = self._entries([100])
        g = self.report.gmi(entries)
        assert g["gmi_pct"] == 5.7

    def test_daily_groups_by_date(self):
        e1 = self._entries([100, 120], day_iso="2025-05-01")
        e2 = self._entries([200], day_iso="2025-05-02")
        rows = self.report.daily(e1 + e2)
        days = [r["date"] for r in rows]
        assert "2025-05-01" in days
        assert "2025-05-02" in days
        d2 = next(r for r in rows if r["date"] == "2025-05-02")
        assert d2["count"] == 1
        assert d2["mean_mgdl"] == 200.0

    def test_filters_non_sgv_types(self):
        entries = [
            {"type": "sgv", "sgv": 100, "dateString": "2025-05-01T00:00:00.000Z"},
            {"type": "mbg", "mbg": 90, "dateString": "2025-05-01T00:01:00.000Z"},  # ignored
            {
                "type": "cal",
                "intercept": 1.0,
                "slope": 2.0,
                "dateString": "2025-05-01T00:02:00.000Z",
            },  # ignored
        ]
        s = self.report.summary(entries)
        assert s["count"] == 1
        assert s["mean_mgdl"] == 100.0

    # ── Safety regression: small mg/dL values must NOT auto-convert ───────
    # A previous version applied a heuristic that multiplied any value
    # 0 < v < 30 by 18.018 even when the caller passed units='mg/dl'.
    # That would silently turn a level-2 hypoglycemia reading (28 mg/dL,
    # medical emergency) into 504 mg/dL (severe hyper). Lock this down.

    def test_severe_hypo_in_mgdl_stays_hypo(self):
        """28 mg/dL is a real reading and MUST classify as below-range."""
        entries = [{"type": "sgv", "sgv": 28, "dateString": "2025-05-01T00:00:00.000Z"}]
        r = self.report.time_in_range(entries, units="mg/dl")
        assert r["below_count"] == 1, (
            "28 mg/dL must be classified as hypo, not silently multiplied "
            "by 18.018 (which would yield 504 mg/dL and classify as hyper)"
        )
        assert r["above_count"] == 0
        assert r["in_range_count"] == 0

    def test_severe_hypo_summary_reports_truthfully(self):
        """summary() must report mean ~28, not ~504, for a 28 mg/dL reading."""
        entries = [{"type": "sgv", "sgv": 28, "dateString": "2025-05-01T00:00:00.000Z"}]
        s = self.report.summary(entries, units="mg/dl")
        assert s["mean_mgdl"] == 28.0
        # GMI = 3.31 + 0.02392 * 28 = 3.98 — a very low, plausibly-hypo GMI
        assert s["gmi_pct"] < 5.0

    def test_mmol_units_still_convert_when_explicitly_requested(self):
        """mmol/L override must still apply — only the silent guess is gone."""
        entries = [{"type": "sgv", "sgv": 5.5, "dateString": "2025-05-01T00:00:00.000Z"}]
        r = self.report.time_in_range(entries, units="mmol")
        # 5.5 mmol/L → ~99 mg/dL → in range
        assert r["in_range_count"] == 1

    # ── mmol/L output (UK preference) ─────────────────────────────────────

    def test_tir_default_thresholds_in_mmol(self):
        """In mmol mode, default thresholds are 3.9-10.0 (not 70-180)."""
        entries = [
            {"type": "sgv", "sgv": v, "dateString": "2025-05-01T00:00:00.000Z"}
            for v in [3.0, 5.5, 8.0, 10.0, 12.0]
        ]
        r = self.report.time_in_range(entries, units="mmol")
        # Below 3.9: 1 (3.0). In 3.9-10.0: 3 (5.5, 8.0, 10.0). Above 10.0: 1 (12.0).
        assert r["below_count"] == 1
        assert r["in_range_count"] == 3
        assert r["above_count"] == 1
        assert r["low_threshold"] == 3.9
        assert r["high_threshold"] == 10.0
        assert r["units"] == "mmol/l"
        # Also report mg/dL equivalents so the answer is unambiguous
        assert abs(r["low_threshold_mgdl"] - 70.27) < 0.05
        assert abs(r["high_threshold_mgdl"] - 180.18) < 0.05

    def test_tir_custom_mmol_thresholds(self):
        """When units=mmol, low/high are interpreted as mmol."""
        entries = [
            {"type": "sgv", "sgv": v, "dateString": "2025-05-01T00:00:00.000Z"}
            for v in [3.5, 4.0, 7.0, 9.0]
        ]
        # Tight in-range 4-8 mmol/L
        r = self.report.time_in_range(entries, low=4.0, high=8.0, units="mmol")
        # Below 4: 1 (3.5). In range 4-8: 2 (4.0, 7.0). Above 8: 1 (9.0).
        assert r["below_count"] == 1
        assert r["in_range_count"] == 2
        assert r["above_count"] == 1

    def test_summary_returns_mmol_fields_in_mmol_mode(self):
        entries = [
            {"type": "sgv", "sgv": v, "dateString": "2025-05-01T00:00:00.000Z"}
            for v in [5.0, 6.0, 7.0]
        ]
        s = self.report.summary(entries, units="mmol")
        # mean 6.0 mmol → 108.1 mg/dL
        assert s["mean_mmol"] == 6.0
        assert s["min_mmol"] == 5.0
        assert s["max_mmol"] == 7.0
        assert s["units"] == "mmol/l"
        # mg/dL field still present for cross-compat
        assert abs(s["mean_mgdl"] - 108.11) < 0.1

    def test_summary_mgdl_mode_omits_mmol_fields(self):
        """Backward compat: mg/dL mode keeps the original shape."""
        entries = [{"type": "sgv", "sgv": 100, "dateString": "2025-05-01T00:00:00.000Z"}]
        s = self.report.summary(entries)  # default mg/dl
        assert "mean_mgdl" in s
        assert "mean_mmol" not in s
        assert s["units"] == "mg/dl"

    def test_daily_includes_mmol_in_mmol_mode(self):
        entries = [
            {
                "type": "sgv",
                "sgv": v,
                "dateString": "2025-05-01T00:00:00.000Z",
                "date": (i + 1) * 1000,
            }
            for i, v in enumerate([5.0, 7.0, 9.0])
        ]
        rows = self.report.daily(entries, units="mmol")
        assert len(rows) == 1
        assert rows[0]["mean_mmol"] == 7.0
        assert rows[0]["units"] == "mmol/l"

    # ── input_units decoupling (Nightscout stores mg/dL, UK wants mmol) ───

    def test_input_units_mgdl_with_mmol_output(self):
        """The Nightscout reality: data is mg/dL but UK user wants mmol output."""
        # 99 mg/dL (= 5.5 mmol/L) is in range
        entries = [{"type": "sgv", "sgv": 99, "dateString": "2025-05-01T00:00:00.000Z"}]
        # Want mmol output but data is mg/dL — decoupled now
        s = self.report.summary(entries, units="mmol", input_units="mg/dl")
        assert s["mean_mgdl"] == 99.0
        assert s["mean_mmol"] == 5.49  # 99 / 18.018 = 5.494
        assert s["units"] == "mmol/l"

    def test_tir_input_units_mgdl_thresholds_mmol(self):
        """TIR with Nightscout data (mg/dL) but mmol thresholds (3.9/10.0)."""
        entries = [
            {"type": "sgv", "sgv": v, "dateString": "2025-05-01T00:00:00.000Z"}
            for v in [55, 80, 150, 200]  # mg/dL values
        ]
        r = self.report.time_in_range(entries, units="mmol", input_units="mg/dl")
        # In mg/dL: 55→below 70.27, 80→in, 150→in, 200→above 180.18
        assert r["below_count"] == 1
        assert r["in_range_count"] == 2
        assert r["above_count"] == 1
        # Output thresholds reported in mmol
        assert r["low_threshold"] == 3.9
        assert r["high_threshold"] == 10.0

    # ── hourly_pattern (AGP) ──────────────────────────────────────────────

    def test_hourly_pattern_24_rows(self):
        """Always returns 24 rows (one per hour), even for empty hours."""
        entries = [{"type": "sgv", "sgv": 100, "dateString": "2025-05-01T03:30:00.000Z"}]
        rows = self.report.hourly_pattern(entries)
        assert len(rows) == 24
        assert all(r["hour"] == i for i, r in enumerate(rows))

    def test_hourly_pattern_groups_by_hour(self):
        """Readings group to their UTC hour-of-day across all days."""
        entries = [
            # Two readings at hour 8 across two different days
            {"type": "sgv", "sgv": 100, "dateString": "2025-05-01T08:00:00.000Z"},
            {"type": "sgv", "sgv": 120, "dateString": "2025-05-02T08:30:00.000Z"},
            # One reading at hour 14
            {"type": "sgv", "sgv": 90, "dateString": "2025-05-01T14:15:00.000Z"},
        ]
        rows = self.report.hourly_pattern(entries)
        h8 = next(r for r in rows if r["hour"] == 8)
        assert h8["count"] == 2
        assert h8["mean_mgdl"] == 110.0
        h14 = next(r for r in rows if r["hour"] == 14)
        assert h14["count"] == 1
        assert h14["mean_mgdl"] == 90.0
        h12 = next(r for r in rows if r["hour"] == 12)  # empty hour
        assert h12["count"] == 0
        assert h12["mean_mgdl"] is None

    def test_hourly_pattern_percentiles(self):
        """Verify p50 is the median of an hour's readings."""
        entries = [
            {"type": "sgv", "sgv": v, "dateString": f"2025-05-01T03:{i:02d}:00.000Z"}
            for i, v in enumerate([60, 80, 100, 120, 200])
        ]
        rows = self.report.hourly_pattern(entries)
        h3 = next(r for r in rows if r["hour"] == 3)
        # Median of [60,80,100,120,200] = 100
        assert h3["p50_mgdl"] == 100.0
        assert h3["p10_mgdl"] == 60.0  # idx = int(0.1 * 5) = 0
        assert h3["p90_mgdl"] == 200.0

    def test_hourly_pattern_mmol_output(self):
        entries = [
            {"type": "sgv", "sgv": v, "dateString": f"2025-05-01T03:{i:02d}:00.000Z"}
            for i, v in enumerate([90, 99, 108])  # mg/dL
        ]
        rows = self.report.hourly_pattern(entries, units="mmol", input_units="mg/dl")
        h3 = next(r for r in rows if r["hour"] == 3)
        assert h3["mean_mgdl"] == 99.0
        assert h3["mean_mmol"] == 5.49
        assert "p50_mmol" in h3

    # ── hypo_events ───────────────────────────────────────────────────────

    def test_hypo_events_detects_sustained_dip(self):
        """A 20-minute run below threshold = one event."""
        # 5 readings, 5 minutes apart, all below 70 mg/dL
        entries = [
            {"type": "sgv", "sgv": v, "dateString": f"2025-05-01T03:{i * 5:02d}:00.000Z"}
            for i, v in enumerate([65, 60, 55, 58, 62])
        ]
        evts = self.report.hypo_events(entries, min_duration_min=15)
        assert len(evts) == 1
        assert evts[0]["duration_min"] == 20.0
        assert evts[0]["count"] == 5
        assert evts[0]["min_mgdl"] == 55.0

    def test_hypo_events_filters_brief_dips(self):
        """A single 5-min dip is filtered out as likely noise."""
        entries = [
            {"type": "sgv", "sgv": 100, "dateString": "2025-05-01T03:00:00.000Z"},
            {"type": "sgv", "sgv": 65, "dateString": "2025-05-01T03:05:00.000Z"},  # below, alone
            {"type": "sgv", "sgv": 100, "dateString": "2025-05-01T03:10:00.000Z"},
        ]
        evts = self.report.hypo_events(entries, min_duration_min=15)
        assert evts == []

    def test_hypo_events_two_separate_events(self):
        """Returns to in-range between dips → two events, not one."""
        entries = []
        # Event 1: 03:00-03:20 (5 readings below)
        for i in range(5):
            entries.append(
                {"type": "sgv", "sgv": 60, "dateString": f"2025-05-01T03:{i * 5:02d}:00.000Z"}
            )
        # Recovery
        entries.append({"type": "sgv", "sgv": 100, "dateString": "2025-05-01T04:00:00.000Z"})
        # Event 2: 05:00-05:20 (5 readings below)
        for i in range(5):
            entries.append(
                {"type": "sgv", "sgv": 60, "dateString": f"2025-05-01T05:{i * 5:02d}:00.000Z"}
            )
        evts = self.report.hypo_events(entries, min_duration_min=15)
        assert len(evts) == 2

    def test_hypo_events_level_classification(self):
        """level_2 fires below 54 mg/dL (3.0 mmol/L) per Battelino."""
        entries = [
            {"type": "sgv", "sgv": v, "dateString": f"2025-05-01T03:{i * 5:02d}:00.000Z"}
            for i, v in enumerate([50, 48, 52, 55])
        ]
        evts = self.report.hypo_events(entries, min_duration_min=10)
        assert len(evts) == 1
        assert evts[0]["level"] == "level_2"

    def test_hypo_events_level_1_when_min_above_54(self):
        entries = [
            {"type": "sgv", "sgv": v, "dateString": f"2025-05-01T03:{i * 5:02d}:00.000Z"}
            for i, v in enumerate([65, 60, 58, 62])
        ]
        evts = self.report.hypo_events(entries, min_duration_min=10)
        assert len(evts) == 1
        assert evts[0]["level"] == "level_1"

    def test_hypo_events_newest_first(self):
        entries = []
        # Older event (2025-05-01)
        for i in range(5):
            entries.append(
                {"type": "sgv", "sgv": 60, "dateString": f"2025-05-01T03:{i * 5:02d}:00.000Z"}
            )
        # Recovery reading between events (otherwise they merge into one).
        entries.append({"type": "sgv", "sgv": 100, "dateString": "2025-05-01T04:00:00.000Z"})
        # Newer event (2025-05-02)
        for i in range(5):
            entries.append(
                {"type": "sgv", "sgv": 60, "dateString": f"2025-05-02T03:{i * 5:02d}:00.000Z"}
            )
        evts = self.report.hypo_events(entries, min_duration_min=15)
        assert len(evts) == 2
        assert evts[0]["start"].startswith("2025-05-02")
        assert evts[1]["start"].startswith("2025-05-01")

    def test_hypo_events_mmol_threshold(self):
        """mmol threshold is converted to mg/dL internally."""
        entries = [
            {"type": "sgv", "sgv": v, "dateString": f"2025-05-01T03:{i * 5:02d}:00.000Z"}
            for i, v in enumerate([3.5, 3.2, 3.8, 4.2])  # mmol/L values
        ]
        evts = self.report.hypo_events(entries, threshold=3.9, units="mmol", min_duration_min=10)
        assert len(evts) == 1
        # min was 3.2 mmol/L = 57.66 mg/dL
        assert evts[0]["min_mmol"] == 3.2
        assert evts[0]["level"] == "level_1"  # 3.2 > 3.0


# ─── core/loop_report.py — closed-loop automation report ──────────────────


class TestLoopReport:
    def setup_method(self):
        from cli_anything.nightscout.core import loop_report

        self.lr = loop_report

    NOW = None  # set per test via _dt.datetime.now(timezone.utc)

    @staticmethod
    def _ts(mins_ago: float, base):
        from datetime import timedelta

        return (base - timedelta(minutes=mins_ago)).isoformat().replace("+00:00", "Z")

    def _rec(
        self,
        mins_ago,
        base,
        *,
        enacted=True,
        failure=None,
        rate=0.8,
        duration=30,
        iob=1.1,
        cob=5.0,
        device="loop://phone",
        flavour="loop",
        received=True,
    ):
        ts = self._ts(mins_ago, base)
        doc = {"timestamp": ts, "iob": {"iob": iob}, "cob": {"cob": cob}}
        if enacted:
            doc["enacted"] = {"rate": rate, "duration": duration, "received": received}
        else:
            doc["suggested"] = {
                "rate": rate,
                "duration": duration,
                "reason": failure or "temp basal",
            }
        return {"device": device, "created_at": ts, flavour: doc}

    def test_no_loop_records_is_found_false_not_healthy(self):
        from datetime import datetime, timezone

        recs = [
            {
                "device": "pump",
                "created_at": "2025-05-01T00:00:00Z",
                "pump": {"battery": {"percent": 50}},
            }
        ]
        res = self.lr.loop_report(recs, now=datetime.now(timezone.utc))
        assert res["found"] is False
        assert res["level"] == "unknown"
        assert res["cycle_count"] == 0
        assert res["warnings"] == []

    def test_cycles_normalise_loop_dialect(self):
        from datetime import datetime, timezone

        base = datetime(2025, 5, 1, 12, 0, tzinfo=timezone.utc)
        recs = [self._rec(10, base), self._rec(5, base), self._rec(0, base)]
        cycles = self.lr.loop_cycles(recs)
        assert len(cycles) == 3
        assert all(c["flavour"] == "loop" for c in cycles)
        # oldest first
        assert cycles[0]["timestamp"] < cycles[-1]["timestamp"]
        assert cycles[-1]["enacted"] is True
        assert cycles[-1]["iob"] == 1.1
        assert cycles[-1]["rate"] == 0.8

    def test_cycles_normalise_openaps_dialect(self):
        from datetime import datetime, timezone

        base = datetime(2025, 5, 1, 12, 0, tzinfo=timezone.utc)
        ts = self._ts(0, base)
        recs = [
            {
                "device": "openaps://pi",
                "created_at": ts,
                "openaps": {
                    "iob": 0.4,
                    "cob": 0,
                    "enacted": {"rate": 1.4, "duration": 30, "IOB": 0.4, "COB": 0, "timestamp": ts},
                },
            }
        ]
        cycles = self.lr.loop_cycles(recs)
        assert len(cycles) == 1
        assert cycles[0]["flavour"] == "openaps"
        assert cycles[0]["iob"] == 0.4
        assert cycles[0]["cob"] == 0.0
        assert cycles[0]["enacted"] is True

    def test_window_filters_on_cycle_timestamp(self):
        from datetime import datetime, timedelta, timezone

        base = datetime(2025, 5, 1, 12, 0, tzinfo=timezone.utc)
        recs = [self._rec(m, base) for m in (0, 5, 60, 90)]
        start = base - timedelta(minutes=20)
        cycles = self.lr.loop_cycles(recs, start=start, end=base)
        assert len(cycles) == 2  # 5 and 0 minutes ago

    def test_report_aggregates_enactment_and_cadence(self):
        from datetime import datetime, timezone

        base = datetime(2025, 5, 1, 12, 0, tzinfo=timezone.utc)
        recs = [
            self._rec(m, base, enacted=(m != 5), failure="no bolus needed") for m in (20, 15, 5, 0)
        ]
        res = self.lr.loop_report(recs, now=base)
        assert res["found"] is True
        assert res["cycle_count"] == 4
        assert res["enacted"]["count"] == 3
        assert res["enacted"]["pct"] == 75.0
        assert res["suggestion_only"]["count"] == 1
        assert res["cadence"]["count"] == 3
        assert res["cadence"]["median_minutes"] == 5.0
        assert res["cadence"]["max_minutes"] == 10.0
        assert res["span"]["hours"] == 0.3  # 20 minutes across, rounded to 0.3h

    def test_report_failure_histogram_sorted(self):
        from datetime import datetime, timezone

        base = datetime(2025, 5, 1, 12, 0, tzinfo=timezone.utc)
        recs = [self._rec(m, base, enacted=False, failure="no bolus needed") for m in (30, 25, 10)]
        recs.append(self._rec(0, base, enacted=False, failure="could not get data"))
        res = self.lr.loop_report(recs, now=base)
        reasons = res["failures"]["reasons"]
        assert reasons[0]["reason"] == "no bolus needed"
        assert reasons[0]["count"] == 3
        assert res["failures"]["count"] == 4
        assert any("failure reason" in w for w in res["warnings"])

    def test_report_iob_cob_stats_and_commanded_basal(self):
        from datetime import datetime, timezone

        base = datetime(2025, 5, 1, 12, 0, tzinfo=timezone.utc)
        recs = [
            self._rec(10, base, iob=1.0, rate=0.8),
            self._rec(5, base, iob=2.0, rate=1.2),
            self._rec(0, base, iob=3.0, rate=0.9),
        ]
        res = self.lr.loop_report(recs, now=base)
        assert res["iob"]["present"] == 3
        assert res["iob"]["mean"] == 2.0
        assert res["iob"]["median"] == 2.0
        assert res["iob"]["max"] == 3.0
        # 0.8*30/60 + 1.2*30/60 + 0.9*30/60 = 1.45 U
        assert res["commanded_basal"]["units"] == 1.45
        assert res["commanded_basal"]["enacted_temp_minutes"] == 90.0

    def test_report_missing_fields_never_become_zero(self):
        from datetime import datetime, timezone

        base = datetime(2025, 5, 1, 12, 0, tzinfo=timezone.utc)
        ts = self._ts(0, base)
        recs = [
            {"device": "x", "created_at": ts, "loop": {"timestamp": ts, "enacted": {}}}
            for _ in range(2)
        ]
        res = self.lr.loop_report(recs, now=base)
        assert res["iob"]["present"] == 0
        assert res["iob"]["mean"] is None
        assert res["commanded_basal"]["units"] == 0.0

    def test_report_stale_last_cycle_is_urgent(self):
        from datetime import datetime, timedelta, timezone

        base = datetime(2025, 5, 1, 12, 0, tzinfo=timezone.utc)
        now = base + timedelta(hours=2)
        recs = [self._rec(m, base) for m in (125, 120)]
        res = self.lr.loop_report(recs, now=now)
        assert res["last"]["age_minutes"] == 240.0  # 2h ago + 2h since then
        assert res["last"]["stale"] is True
        assert res["level"] == "urgent"
        assert any("urgent" in w for w in res["warnings"])

    def test_report_low_enactment_rate_warns(self):
        from datetime import datetime, timezone

        base = datetime(2025, 5, 1, 12, 0, tzinfo=timezone.utc)
        # 6 cycles, only 1 enacted (< 50%), no failures, recent last cycle
        recs = [self._rec(m, base, enacted=(m == 0)) for m in (25, 20, 15, 10, 5, 0)]
        res = self.lr.loop_report(recs, now=base)
        assert res["level"] == "warn"
        assert any("enacted" in w for w in res["warnings"])

    def test_report_enacted_only_suggestion_dialect_failure(self):
        """OpenAPS 'suggested.reason' is a failure only when not enacted."""
        from datetime import datetime, timezone

        base = datetime(2025, 5, 1, 12, 0, tzinfo=timezone.utc)
        recs = [self._rec(0, base, enacted=False, failure="waiting for carbs")]
        res = self.lr.loop_report(recs, now=base)
        assert res["failures"]["count"] == 1

    def test_devices_and_flavours_reported(self):
        from datetime import datetime, timezone

        base = datetime(2025, 5, 1, 12, 0, tzinfo=timezone.utc)
        recs = [
            self._rec(10, base, device="loop://phone"),
            self._rec(5, base, device="openaps://pi", flavour="openaps"),
        ]
        res = self.lr.loop_report(recs, now=base)
        assert set(res["devices"]) == {"loop://phone", "openaps://pi"}
        assert res["flavours"] == {"loop": 1, "openaps": 1}


# ─── Mongo-style find queries (core/query.py) ─────────────────────────────


class TestParseFind:
    """parse_find: CLI-facing Mongo query construction, fails closed."""

    def setup_method(self):
        from cli_anything.nightscout.core import query

        self.q = query

    def test_plain_field_value(self):
        assert self.q.parse_find(["sgv=180"]) == {"sgv": "180"}

    def test_operator_form(self):
        assert self.q.parse_find(["sgv[$gte]=180"]) == {"sgv[$gte]": "180"}

    def test_multiple_pairs_merge(self):
        res = self.q.parse_find(["sgv[$gte]=180", "device=share2nightscout-bridge"])
        assert res == {"sgv[$gte]": "180", "device": "share2nightscout-bridge"}

    def test_value_kept_verbatim_including_spaces_and_json(self):
        res = self.q.parse_find(["sgv[$in]=[70, 180]", "notes=hello world"])
        assert res["sgv[$in]"] == "[70, 180]"
        assert res["notes"] == "hello world"

    def test_whitespace_around_key_stripped(self):
        assert self.q.parse_find(["  sgv = 120"]) == {"sgv": " 120"}

    def test_nested_field_with_dot(self):
        assert self.q.parse_find(["uploader.battery[$lt]=20"]) == {"uploader.battery[$lt]": "20"}

    def test_all_whitelisted_ops_accepted(self):
        for op in sorted(self.q.ALLOWED_OPS):
            res = self.q.parse_find([f"x[{op}]=1"])
            assert res == {f"x[{op}]": "1"}

    def test_missing_equals_raises(self):
        with pytest.raises(ValueError, match="KEY=VALUE"):
            self.q.parse_find(["sgv180"])

    def test_empty_field_raises(self):
        with pytest.raises(ValueError):
            self.q.parse_find(["=120"])

    def test_field_starting_with_dollar_raises(self):
        with pytest.raises(ValueError):
            self.q.parse_find(["$where=x"])

    def test_unknown_operator_raises(self):
        with pytest.raises(ValueError, match="unsupported operator"):
            self.q.parse_find(["sgv[$frobnicate]=1"])

    def test_where_operator_rejected_explicitly(self):
        """$where executes server-side JS — must never reach the server."""
        with pytest.raises(ValueError, match=r"\$where.*server-side code"):
            self.q.parse_find(["sgv[$where]=return true"])

    def test_each_blocked_op_rejected(self):
        for op in sorted(self.q.BLOCKED_OPS):
            with pytest.raises(ValueError):
                self.q.parse_find([f"x[{op}]=1"])

    def test_non_string_input_raises(self):
        with pytest.raises(ValueError, match="expects strings"):
            self.q.parse_find([42])

    def test_find_params_wraps_keys(self):
        assert self.q.find_params({"sgv[$gte]": "180"}) == {"find[sgv][$gte]": "180"}

    def test_find_params_none_is_empty(self):
        assert self.q.find_params(None) == {}
        assert self.q.find_params({}) == {}


class TestListHelpersFindParam:
    """The typed list helpers must merge parsed find params into the query."""

    def test_list_entries_passes_find_params(self):
        from cli_anything.nightscout.core import entries

        with mock.patch.object(entries.backend, "get", return_value=[]) as pm:
            entries.list_entries(
                conn={"server_url": "http://x"},
                find={"sgv[$gte]": "180", "device": "bridge"},
            )
        params = pm.call_args.kwargs["params"]
        assert params["find[sgv][$gte]"] == "180"
        assert params["find[device]"] == "bridge"

    def test_list_entries_without_find_is_unchanged(self):
        from cli_anything.nightscout.core import entries

        with mock.patch.object(entries.backend, "get", return_value=[]) as pm:
            entries.list_entries(conn={"server_url": "http://x"}, type_="sgv")
        params = pm.call_args.kwargs["params"]
        assert params["find[type]"] == "sgv"
        assert not any(k.startswith("find[sgv") for k in params)

    def test_list_entries_find_overrides_typed_filter(self):
        from cli_anything.nightscout.core import entries

        with mock.patch.object(entries.backend, "get", return_value=[]) as pm:
            entries.list_entries(conn={"server_url": "http://x"}, type_="mbg", find={"type": "sgv"})
        params = pm.call_args.kwargs["params"]
        assert params["find[type]"] == "sgv"

    def test_list_treatments_passes_find_params(self):
        from cli_anything.nightscout.core import treatments

        with mock.patch.object(treatments.backend, "get", return_value=[]) as pm:
            treatments.list_treatments(conn={"server_url": "http://x"}, find={"carbs[$gte]": "30"})
        params = pm.call_args.kwargs["params"]
        assert params["find[carbs][$gte]"] == "30"

    def test_list_devicestatus_find_params_and_date_lte(self):
        from cli_anything.nightscout.core import devicestatus

        with mock.patch.object(devicestatus.backend, "get", return_value=[]) as pm:
            devicestatus.list_devicestatus(
                conn={"server_url": "http://x"},
                date_lte="2025-02-01",
                find={"uploader.battery[$lt]": "20"},
            )
        params = pm.call_args.kwargs["params"]
        assert params["find[uploader.battery][$lt]"] == "20"
        assert params["find[created_at][$lte]"] == "2025-02-01"


# ─── core/sensors — per-session glucose segments ───────────────────────────


def _iso_at(hours_after: float) -> str:
    base = datetime(2025, 3, 1, 12, 0, 0, tzinfo=timezone.utc)
    return (base + timedelta(hours=hours_after)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _sgv_entry(hours_after: float, mgdl: float) -> dict:
    return {
        "type": "sgv",
        "sgv": int(mgdl),
        "dateString": _iso_at(hours_after),
        "date": 1740830400000 + int(hours_after * 3600_000),
    }


class TestSessionSegments:
    """session_segments() summarizes glucose inside each sensor session."""

    def setup_method(self):
        from cli_anything.nightscout.core import sensors as sensors_mod

        self.sensors = sensors_mod

    def _markers(self, *hour_offsets: float) -> list[dict]:
        return [{"eventType": "Sensor Change", "created_at": _iso_at(h)} for h in hour_offsets]

    def test_no_sessions_no_entries_is_empty(self):
        assert self.sensors.session_segments([], []) == []

    def test_no_sessions_entries_lands_in_pre_first_segment(self):
        segs = self.sensors.session_segments([_sgv_entry(0, 100)], [])
        assert len(segs) == 1
        assert segs[0]["session_index"] == 0
        assert segs[0]["session_start"] is None
        assert segs[0]["readings"] == 1

    def test_pre_first_bucket_only_when_entries_exist_before_first_marker(self):
        # Marker at h=0; entries only after it → no pre-first segment.
        sessions = self.sensors.sensor_sessions(self._markers(0, 24))
        entries = [_sgv_entry(2, 100), _sgv_entry(3, 110)]
        segs = self.sensors.session_segments(entries, sessions)
        assert [s["session_index"] for s in segs] == [1, 2]
        assert segs[0]["readings"] == 2

    def test_per_session_statistics(self):
        sessions = self.sensors.sensor_sessions(self._markers(0, 24))
        entries = [
            _sgv_entry(1, 100),
            _sgv_entry(2, 140),
            _sgv_entry(3, 180),
            _sgv_entry(25, 200),
        ]
        segs = self.sensors.session_segments(entries, sessions)
        s1 = next(s for s in segs if s["session_index"] == 1)
        s2 = next(s for s in segs if s["session_index"] == 2)
        assert s1["readings"] == 3
        assert s1["min_mgdl"] == 100.0
        assert s1["max_mgdl"] == 180.0
        assert s1["mean_mgdl"] == round((100 + 140 + 180) / 3, 1)
        assert s1["first_reading"] == _iso_at(1)
        assert s1["last_reading"] == _iso_at(3)
        assert s1["span_minutes"] == round(2 * 60, 1)
        assert s1["in_range"] == 3
        assert s1["in_range_percent"] == 100.0
        assert s2["readings"] == 1
        assert s2["high"] == 1

    def test_distribution_bands(self):
        sessions = self.sensors.sensor_sessions(self._markers(0))
        entries = [
            _sgv_entry(1, 40),  # severe low (<54)
            _sgv_entry(2, 60),  # low (54-69)
            _sgv_entry(3, 120),  # in range (70-180)
            _sgv_entry(4, 200),  # high (181-250)
            _sgv_entry(5, 300),  # very high (>250)
        ]
        seg = self.sensors.session_segments(entries, sessions)[0]
        assert (seg["severe_low"], seg["low"], seg["in_range"], seg["high"], seg["very_high"]) == (
            1,
            1,
            1,
            1,
            1,
        )
        assert seg["in_range_percent"] == 20.0

    def test_ongoing_session_keeps_end_null(self):
        sessions = self.sensors.sensor_sessions(self._markers(0, 24))
        entries = [_sgv_entry(26, 110)]
        segs = self.sensors.session_segments(entries, sessions)
        s2 = next(s for s in segs if s["session_index"] == 2)
        assert s2["ongoing"] is True
        assert s2["session_end"] is None
        assert s2["session_start"] == _iso_at(24)

    def test_entries_without_timestamp_are_skipped_like_the_bucketing(self):
        # split_entries_by_session silently drops entries with no resolvable
        # timestamp (documented behavior); segments inherit that, without crashing.
        sessions = self.sensors.sensor_sessions(self._markers(0))
        entries = [{"type": "sgv"}, {"type": "sgv", "sgv": 100, "dateString": _iso_at(1)}]
        seg = self.sensors.session_segments(entries, sessions)[0]
        assert seg["readings"] == 1
        assert seg["min_mgdl"] == 100.0
        assert seg["in_range"] == 1
        assert seg["span_minutes"] == 0.0

    def test_custom_bands(self):
        sessions = self.sensors.sensor_sessions(self._markers(0))
        entries = [_sgv_entry(1, 100), _sgv_entry(2, 150)]
        seg = self.sensors.session_segments(
            entries, sessions, bands={"severe_low": 0, "low": 0, "in_range": 120, "high": 300}
        )[0]
        assert seg["in_range"] == 1
        assert seg["high"] == 1
        assert seg["very_high"] == 0

    def test_empty_session_is_listed_with_zero_readings(self):
        # Two markers with no readings inside the first session window.
        sessions = self.sensors.sensor_sessions(self._markers(0, 24))
        entries = [_sgv_entry(50, 110)]
        segs = self.sensors.session_segments(entries, sessions)
        s1 = next(s for s in segs if s["session_index"] == 1)
        assert s1["readings"] == 0
        assert s1["min_mgdl"] is None
        assert s1["in_range_percent"] is None
        assert s1["first_reading"] is None

    def test_mmol_style_values_are_still_reported(self):
        # Entries without 'sgv' but with 'value' (some bridges emit this).
        sessions = self.sensors.sensor_sessions(self._markers(0))
        entries = [{"type": "sgv", "value": 99, "dateString": _iso_at(1)}]
        seg = self.sensors.session_segments(entries, sessions)[0]
        assert seg["readings"] == 1
        assert seg["min_mgdl"] == 99.0


class TestSensorsDataCommand:
    """`sensors data` — CLI wiring over mocked core fetches (CliRunner)."""

    def _invoke(self, args, as_json=True):
        from click.testing import CliRunner

        from cli_anything.nightscout import nightscout_cli as mod
        from cli_anything.nightscout.core import sensors as sensors_mod

        runner = CliRunner()
        full_args = ["--url", "https://ns.example.com", "--api-secret", "testsecret12chars"]
        full_args += ["--json"] if as_json else []
        full_args += args
        with (
            mock.patch.object(mod.treatments_mod, "list_treatments", return_value=[]) as tx_mock,
            mock.patch.object(mod.entries_mod, "list_entries", return_value=[]) as sg_mock,
            mock.patch.object(
                sensors_mod,
                "sensor_sessions",
                return_value=[
                    {
                        "session_index": 1,
                        "start": "2025-03-01T12:00:00.000Z",
                        "end": "2025-03-02T12:00:00.000Z",
                        "duration_days": 1.0,
                        "marker_event_type": "Sensor Change",
                        "entries_count": None,
                        "entries_first": None,
                        "entries_last": None,
                    }
                ],
            ),
            mock.patch.object(
                sensors_mod,
                "session_segments",
                return_value=[
                    {
                        "session_index": 1,
                        "session_start": "2025-03-01T12:00:00.000Z",
                        "session_end": "2025-03-02T12:00:00.000Z",
                        "ongoing": False,
                        "marker_event_type": "Sensor Change",
                        "readings": 3,
                        "first_reading": "2025-03-01T13:00:00.000Z",
                        "last_reading": "2025-03-01T15:00:00.000Z",
                        "span_minutes": 120.0,
                        "min_mgdl": 90.0,
                        "max_mgdl": 180.0,
                        "mean_mgdl": 130.0,
                        "severe_low": 0,
                        "low": 1,
                        "in_range": 1,
                        "high": 1,
                        "very_high": 0,
                        "in_range_percent": 33.3,
                    },
                    {
                        "session_index": 2,
                        "session_start": "2025-03-02T12:00:00.000Z",
                        "session_end": None,
                        "ongoing": True,
                        "marker_event_type": "Sensor Start",
                        "readings": 0,
                        "first_reading": None,
                        "last_reading": None,
                        "span_minutes": None,
                        "min_mgdl": None,
                        "max_mgdl": None,
                        "mean_mgdl": None,
                        "severe_low": 0,
                        "low": 0,
                        "in_range": 0,
                        "high": 0,
                        "very_high": 0,
                        "in_range_percent": None,
                    },
                ],
            ) as seg_mock,
        ):
            result = runner.invoke(mod.cli, full_args, standalone_mode=False, catch_exceptions=True)
        return result, tx_mock, sg_mock, seg_mock

    def test_json_output(self):
        result, tx, sg, seg = self._invoke(
            ["sensors", "data", "--days", "7", "--min-readings", "0"]
        )
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert isinstance(data, list) and len(data) == 2
        assert data[0]["session_index"] == 1
        assert data[1]["ongoing"] is True

    def test_human_output(self):
        result, *_ = self._invoke(["sensors", "data", "--days", "7"], as_json=False)
        assert result.exit_code == 0, result.exception
        assert "sensor segment" in result.output
        assert "readings" in result.output
        assert "in-range" in result.output
        assert "min 90" in result.output

    def test_min_readings_filters(self):
        result, *_ = self._invoke(["sensors", "data", "--min-readings", "1"])
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert [s["session_index"] for s in data] == [1]

    def test_from_to_overrides_days(self):
        result, tx, sg, seg = self._invoke(
            ["sensors", "data", "--from", "2025-01-01", "--to", "2025-01-31"]
        )
        assert result.exit_code == 0, result.exception
        assert tx.call_args.kwargs["date_gte"] == "2025-01-01"
        assert sg.call_args.kwargs["date_lte"] == "2025-01-31"


# ─── report day: one-day clinical snapshot (v2.11.0) ───────────────────────


class TestDayWindow:
    """`day_report.day_window` — calendar-day → UTC window resolution."""

    def test_utc_bounds_and_iso_strings(self):
        from cli_anything.nightscout.core import day_report as dr

        w = dr.day_window("2026-09-22", tz="UTC")
        assert w["date"] == "2026-09-22"
        assert w["tz"] == "UTC"
        assert w["date_gte"] == "2026-09-22T00:00:00.000Z"
        assert w["date_lte"] == "2026-09-23T00:00:00.000Z"

    def test_tz_boundary_shifts_the_window(self):
        from cli_anything.nightscout.core import day_report as dr

        w = dr.day_window("2026-09-22", tz="Europe/London")
        # BST = UTC+1 → local midnight is 23:00Z the day before.
        assert w["date_gte"] == "2026-09-21T23:00:00.000Z"
        assert w["date_lte"] == "2026-09-22T23:00:00.000Z"

    def test_day_in_progress_flag(self):
        from cli_anything.nightscout.core import day_report as dr

        now = datetime(2026, 9, 22, 12, 0, tzinfo=timezone.utc)
        w = dr.day_window("2026-09-22", tz="UTC", now=now)
        assert w["day_in_progress"] is True
        w = dr.day_window("2026-09-21", tz="UTC", now=now)
        assert w["day_in_progress"] is False

    def test_invalid_date_raises(self):
        from cli_anything.nightscout.core import day_report as dr

        with pytest.raises(ValueError, match="invalid date"):
            dr.day_window("09/22/2026", tz="UTC")
        with pytest.raises(ValueError):
            dr.day_window("not-a-date", tz="UTC")


class TestDayReport:
    """`day_report.day_report` — the composed one-day snapshot."""

    def _entries(self):
        return [
            {"type": "sgv", "sgv": 140, "dateString": "2026-09-22T01:00:00.000Z"},
            {"type": "sgv", "sgv": 65, "dateString": "2026-09-22T02:00:00.000Z"},
            {"type": "sgv", "sgv": 62, "dateString": "2026-09-22T02:05:00.000Z"},
            {"type": "sgv", "sgv": 60, "dateString": "2026-09-22T02:10:00.000Z"},
            {"type": "sgv", "sgv": 55, "dateString": "2026-09-22T02:15:00.000Z"},
            {"type": "sgv", "sgv": 200, "dateString": "2026-09-22T12:00:00.000Z"},
            {"type": "sgv", "sgv": 260, "dateString": "2026-09-22T12:30:00.000Z"},
            {"type": "sgv", "sgv": 150, "dateString": "2026-09-23T02:00:00.000Z"},
            {"type": "sgv", "sgv": 120, "dateString": "2026-09-21T23:59:00.000Z"},
        ]

    def _txs(self):
        return [
            {
                "eventType": "Meal Bolus",
                "insulin": 4.2,
                "carbs": 42,
                "created_at": "2026-09-22T11:50:00.000Z",
            },
            {
                "eventType": "Meal Bolus",
                "insulin": 3.0,
                "carbs": 30,
                "created_at": "2026-09-22T18:00:00.000Z",
            },
            {"eventType": "Sensor Change", "created_at": "2026-09-22T09:12:00.000Z"},
            {
                "eventType": "Temp Basal",
                "duration": 30,
                "absolute": 0.9,
                "created_at": "2026-09-22T10:00:00.000Z",
            },
            {"eventType": "Note", "notes": "x", "created_at": "2026-09-21T10:00:00.000Z"},
        ]

    def test_glucose_block(self):
        from cli_anything.nightscout.core import day_report as dr

        res = dr.day_report(self._entries(), self._txs(), date="2026-09-22", tz="UTC")
        assert res["found"] is True
        g = res["glucose"]
        assert g["count"] == 7  # the 09-21 23:59 and 09-23 readings are excluded
        assert g["min_mgdl"] == 55.0
        assert g["max_mgdl"] == 260.0
        assert g["first_reading"] == "2026-09-22T01:00:00.000Z"
        assert g["last_reading"] == "2026-09-22T12:30:00.000Z"

    def test_bands_and_level2_extremes(self):
        from cli_anything.nightscout.core import day_report as dr

        res = dr.day_report(self._entries(), self._txs(), date="2026-09-22", tz="UTC")
        b = res["bands"]
        assert b["low_threshold"] == 70 and b["high_threshold"] == 180
        # 65/62/60/55 below 70 → TBR; 140 in range; 200/260 above
        assert b["tbr_pct"] == pytest.approx(57.14, abs=0.01)
        assert b["tir_pct"] == pytest.approx(14.29, abs=0.01)
        assert b["below_54_count"] == 0  # 55 mg/dL is not < 54
        assert b["above_250_count"] == 1

    def test_severe_low_counts_below_54(self):
        from cli_anything.nightscout.core import day_report as dr

        entries = [{"type": "sgv", "sgv": 50, "dateString": "2026-09-22T02:00:00.000Z"}]
        res = dr.day_report(entries, [], date="2026-09-22", tz="UTC")
        assert res["bands"]["below_54_count"] == 1

    def test_hypo_events_need_15_minutes(self):
        from cli_anything.nightscout.core import day_report as dr

        res = dr.day_report(self._entries(), self._txs(), date="2026-09-22", tz="UTC")
        # 02:00→02:15 at 65/62/60/55 = 15 min below 70 → one level-1 event.
        assert res["hypo_count"] == 1
        assert res["hypo_events"][0]["min_mgdl"] == 55.0

    def test_insulin_bolus_only_carbs(self):
        from cli_anything.nightscout.core import day_report as dr

        res = dr.day_report(self._entries(), self._txs(), date="2026-09-22", tz="UTC")
        assert res["insulin"]["bolus_units"] == pytest.approx(7.2)
        assert res["insulin"]["bolus_count"] == 2
        assert res["insulin"]["carbs_g"] == pytest.approx(72.0)
        assert res["insulin"]["includes_basal"] is False

    def test_events_by_type_and_care_events(self):
        from cli_anything.nightscout.core import day_report as dr

        res = dr.day_report(self._entries(), self._txs(), date="2026-09-22", tz="UTC")
        assert res["events_by_type"] == {
            "Meal Bolus": 2,
            "Sensor Change": 1,
            "Temp Basal": 1,
        }
        assert res["treatment_count"] == 4
        assert res["care_events"] == [
            {"event_type": "Sensor Change", "timestamp": "2026-09-22T09:12:00.000Z"}
        ]

    def test_day_slicing_by_tz_boundary(self):
        from cli_anything.nightscout.core import day_report as dr

        # 23:59Z on 09-21 is 00:59 London time on 09-22 → belongs to 09-22.
        res = dr.day_report(self._entries(), [], date="2026-09-22", tz="Europe/London")
        assert res["glucose"]["count"] == 8
        assert res["bands"]["tir_pct"] == pytest.approx(25.0, abs=0.01)

    def test_empty_date_found_false(self):
        from cli_anything.nightscout.core import day_report as dr

        res = dr.day_report(
            self._entries(),
            self._txs(),
            date="2026-09-25",
            tz="UTC",
            now=datetime(2026, 9, 26, tzinfo=timezone.utc),
        )
        assert res["found"] is False
        assert res["glucose"] is None
        assert res["bands"] is None
        assert res["insulin"] is None
        assert res["hypo_events"] == []
        assert res["events_by_type"] == {}

    def test_day_in_progress_warns(self):
        from cli_anything.nightscout.core import day_report as dr

        res = dr.day_report(
            self._entries(),
            self._txs(),
            date="2026-09-22",
            tz="UTC",
            now=datetime(2026, 9, 22, 12, 0, tzinfo=timezone.utc),
        )
        assert res["day_in_progress"] is True
        assert any("partial day" in w for w in res["warnings"])

    def test_warnings_when_one_half_is_missing(self):
        from cli_anything.nightscout.core import day_report as dr

        txs = [
            {"eventType": "Meal Bolus", "insulin": 1.0, "created_at": "2026-09-22T11:50:00.000Z"}
        ]
        res = dr.day_report(
            [], txs, date="2026-09-22", tz="UTC", now=datetime(2026, 9, 23, tzinfo=timezone.utc)
        )
        assert res["found"] is True
        assert any("no CGM readings" in w for w in res["warnings"])

        entries = [{"type": "sgv", "sgv": 100, "dateString": "2026-09-22T11:50:00.000Z"}]
        res = dr.day_report(
            entries, [], date="2026-09-22", tz="UTC", now=datetime(2026, 9, 23, tzinfo=timezone.utc)
        )
        assert any("no treatment records" in w for w in res["warnings"])

    def test_mmol_display_units(self):
        from cli_anything.nightscout.core import day_report as dr

        res = dr.day_report(self._entries(), self._txs(), date="2026-09-22", tz="UTC", units="mmol")
        assert res["glucose"]["units"] == "mmol/l"
        assert "mean_mmol" in res["glucose"]
        assert res["bands"]["units"] == "mmol/l"

    def test_invalid_date_raises(self):
        from cli_anything.nightscout.core import day_report as dr

        with pytest.raises(ValueError, match="invalid date"):
            dr.day_report([], [], date="22-09-2026", tz="UTC")


class TestReportDayCommand:
    """`report day` — CLI wiring over mocked core fetches (CliRunner)."""

    def _invoke(self, args, as_json=True, entries=None, txs=None, basal=None):
        from click.testing import CliRunner

        from cli_anything.nightscout import nightscout_cli as mod

        entries = (
            entries
            if entries is not None
            else [
                {"type": "sgv", "sgv": 140, "dateString": "2026-09-22T01:00:00.000Z"},
                {"type": "sgv", "sgv": 150, "dateString": "2026-09-22T01:05:00.000Z"},
            ]
        )
        txs = (
            txs
            if txs is not None
            else [
                {
                    "eventType": "Meal Bolus",
                    "insulin": 4.2,
                    "carbs": 42,
                    "created_at": "2026-09-22T11:50:00.000Z",
                },
            ]
        )
        basal = (
            basal
            if basal is not None
            else {
                "found": True,
                "profile_name": "Default",
                "warnings": [],
                "days": [
                    {
                        "date": "2026-09-22",
                        "scheduled_units": 21.6,
                        "delivered_units": 21.0,
                        "temp_basal_minutes": 0.0,
                        "suspended_minutes": 0.0,
                        "unknown_minutes": 0.0,
                        "partial": False,
                    }
                ],
            }
        )
        runner = CliRunner()
        full_args = ["--url", "https://ns.example.com", "--api-secret", "testsecret12chars"]
        full_args += ["--json"] if as_json else []
        full_args += args
        with (
            mock.patch.object(mod.entries_mod, "list_entries", return_value=entries) as sg_mock,
            mock.patch.object(mod.treatments_mod, "list_treatments", return_value=txs) as tx_mock,
            mock.patch.object(mod, "_basal_report", return_value=basal) as ba_mock,
        ):
            result = runner.invoke(mod.cli, full_args, standalone_mode=False, catch_exceptions=True)
        return result, sg_mock, tx_mock, ba_mock

    def test_json_shape(self):
        result, sg, tx, _ = self._invoke(["report", "day", "--date", "2026-09-22", "--tz", "UTC"])
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["date"] == "2026-09-22"
        assert data["found"] is True
        assert data["glucose"]["count"] == 2
        assert data["insulin"]["bolus_units"] == pytest.approx(4.2)
        assert data["events_by_type"]["Meal Bolus"] == 1
        # window bounds were pushed to the server queries
        assert sg.call_args.kwargs["date_gte"] == "2026-09-22T00:00:00.000Z"
        assert sg.call_args.kwargs["date_lte"] == "2026-09-23T00:00:00.000Z"
        assert tx.call_args.kwargs["date_gte"] == "2026-09-22T00:00:00.000Z"

    def test_include_basal_adds_basal_block(self):
        result, *_ = self._invoke(
            ["report", "day", "--date", "2026-09-22", "--tz", "UTC", "--include-basal"]
        )
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["basal"]["found"] is True
        assert data["basal"]["scheduled_units"] == pytest.approx(21.6)
        assert data["basal"]["delivered_units"] == pytest.approx(21.0)

    def test_default_date_is_today(self):
        result, sg, *_ = self._invoke(["report", "day", "--tz", "UTC"])
        assert result.exit_code == 0, result.exception
        expected = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        data = json.loads(result.output)
        assert data["date"] == expected

    def test_invalid_date_fails_cleanly(self):
        result, *_ = self._invoke(["report", "day", "--date", "09/22/2026"])
        assert result.exit_code != 0
        assert "invalid date" in (result.output + str(result.exception))

    def test_human_output(self):
        result, *_ = self._invoke(
            ["report", "day", "--date", "2026-09-22", "--tz", "UTC"], as_json=False
        )
        assert result.exit_code == 0, result.exception
        assert "report day 2026-09-22" in result.output
        assert "readings: 2" in result.output
        assert "insulin:" in result.output
        assert "bolus-only" in result.output

    def test_human_empty_day(self):
        result, *_ = self._invoke(
            ["report", "day", "--date", "2026-09-22", "--tz", "UTC"],
            as_json=False,
            entries=[],
            txs=[],
        )
        assert result.exit_code == 0, result.exception
        assert "no CGM readings and no treatments" in result.output

    def test_human_with_basal_line(self):
        result, *_ = self._invoke(
            ["report", "day", "--date", "2026-09-22", "--tz", "UTC", "--include-basal"],
            as_json=False,
        )
        assert result.exit_code == 0, result.exception
        assert "basal" in result.output


# ─── report logbook: the multi-day treatment log (v2.12.0) ─────────────────


class TestEventRow:
    """`logbook.event_row` — compact treatment log row."""

    def test_copies_present_fields_under_logbook_names(self):
        from cli_anything.nightscout.core import logbook as lb

        row = lb.event_row(
            {
                " eventType": None,
                "created_at": "2026-09-22T11:50:00.000Z",
                "eventType": "Meal Bolus",
                "insulin": 4.2,
                "carbs": 42,
                "glucose": 115,
                "duration": 30,
                "rate": 0.9,
                "percent": 50,
                "notes": "post-lunch",
            }
        )
        assert row["time"] == "11:50"
        assert row["event_type"] == "Meal Bolus"
        assert row["insulin"] == 4.2
        assert row["carbs_g"] == 42.0
        assert row["bg_mgdl"] == 115.0
        assert row["duration_minutes"] == 30.0
        assert row["rate"] == 0.9
        assert row["percent"] == 50.0
        assert row["note"] == "post-lunch"

    def test_omits_fields_the_server_did_not_send(self):
        """A bolus without carbs has no carbs_g key — a missing field is not a zero."""
        from cli_anything.nightscout.core import logbook as lb

        row = lb.event_row(
            {
                "created_at": "2026-09-22T11:50:00.000Z",
                "eventType": "Correction Bolus",
                "insulin": 1.1,
            }
        )
        assert "carbs_g" not in row
        assert "bg_mgdl" not in row
        assert "duration_minutes" not in row
        assert "note" not in row
        assert "rate" not in row

    def test_unparseable_timestamp_gives_null_time(self):
        from cli_anything.nightscout.core import logbook as lb

        row = lb.event_row({"eventType": "Note"})
        assert row["time"] is None
        assert row["event_type"] == "Note"

    def test_non_numeric_field_is_kept_verbatim(self):
        from cli_anything.nightscout.core import logbook as lb

        row = lb.event_row({"eventType": "Temp Basal", "duration": "thirty"})
        assert row["duration_minutes"] == "thirty"


class TestBuildLogbook:
    """`logbook.build_logbook` — the composed multi-day logbook."""

    def _entries(self):
        return [
            {"type": "sgv", "sgv": 140, "dateString": "2026-09-21T23:59:00.000Z"},
            {"type": "sgv", "sgv": 150, "dateString": "2026-09-22T01:00:00.000Z"},
            {"type": "sgv", "sgv": 65, "dateString": "2026-09-22T02:00:00.000Z"},
            {"type": "sgv", "sgv": 62, "dateString": "2026-09-22T02:05:00.000Z"},
            {"type": "sgv", "sgv": 60, "dateString": "2026-09-22T02:10:00.000Z"},
            {"type": "sgv", "sgv": 55, "dateString": "2026-09-22T02:15:00.000Z"},
            {"type": "sgv", "sgv": 200, "dateString": "2026-09-22T12:00:00.000Z"},
            {"type": "sgv", "sgv": 260, "dateString": "2026-09-22T12:30:00.000Z"},
            {"type": "sgv", "sgv": 150, "dateString": "2026-09-23T02:00:00.000Z"},
            {"type": "sgv", "sgv": 90, "dateString": "2026-09-24T02:00:00.000Z"},
        ]

    def _txs(self):
        return [
            {
                "eventType": "Meal Bolus",
                "insulin": 4.2,
                "carbs": 42,
                "created_at": "2026-09-22T11:50:00.000Z",
            },
            {
                "eventType": "Meal Bolus",
                "insulin": 3.0,
                "carbs": 30,
                "created_at": "2026-09-22T18:00:00.000Z",
            },
            {
                "eventType": "Temp Basal",
                "duration": 30,
                "absolute": 0.9,
                "created_at": "2026-09-22T10:00:00.000Z",
            },
            {"eventType": "Sensor Change", "created_at": "2026-09-22T09:12:00.000Z"},
            {"eventType": "Note", "notes": "holiday", "created_at": "2026-09-23T09:00:00.000Z"},
            {
                "eventType": "Correction Bolus",
                "insulin": 1.1,
                "created_at": "2026-09-24T08:00:00.000Z",
            },
        ]

    def _build(self, from_date="2026-09-22", to_date="2026-09-24", **kw):
        from cli_anything.nightscout.core import logbook as lb

        now = datetime(2026, 9, 30, 12, 0, tzinfo=timezone.utc)
        return lb.build_logbook(
            self._entries(),
            self._txs(),
            from_date=from_date,
            to_date=to_date,
            now=now,
            tz="UTC",
            **kw,
        )

    def test_day_list_is_inclusive_and_sliced(self):
        res = self._build()
        assert res["day_count"] == 3
        assert [d["date"] for d in res["days"]] == ["2026-09-22", "2026-09-23", "2026-09-24"]
        # the 09-21 23:59 reading belongs to the previous day
        assert res["days"][0]["glucose"]["count"] == 7
        assert res["days"][1]["glucose"]["count"] == 1
        assert res["days"][2]["glucose"]["count"] == 1

    def test_events_are_per_day_and_chronological(self):
        res = self._build()
        day0 = res["days"][0]
        times = [e["time"] for e in day0["events"]]
        assert times == ["09:12", "10:00", "11:50", "18:00"]
        types = {e["event_type"] for e in day0["events"]}
        assert {"Sensor Change", "Temp Basal", "Meal Bolus"} <= types

    def test_events_omit_missing_not_zero(self):
        fix = self._build()
        corr = [e for e in fix["days"][2]["events"] if e["event_type"] == "Correction Bolus"][0]
        assert corr["insulin"] == 1.1
        assert "carbs_g" not in corr

    def test_window_includes_day_before_and_after_bounds(self):
        res = self._build("2026-09-21", "2026-09-23")
        # 09-21 23:59 sgv is inside this range now; the 09-24 bolus is not
        assert res["days"][0]["glucose"]["count"] == 1
        assert res["window"]["bands"]["tir_pct"] > 0
        assert res["window"]["totals"]["insulin_units"] == pytest.approx(7.2)

    def test_window_totals_exclude_basal(self):
        res = self._build()
        assert res["window"]["includes_basal"] is False
        assert res["window"]["totals"]["insulin_units"] == pytest.approx(8.3)

    def test_empty_window_found_false(self):
        res = self._build("2001-01-01", "2001-01-02")
        assert res["found"] is False
        assert res["window"]["bands"] is None
        assert any("no CGM readings and no treatments" in w for w in res["warnings"])
        for d in res["days"]:
            assert d["found"] is False
            assert d["glucose"] is None
            assert d["events"] == []

    def test_entries_without_treatments_warns(self):
        from cli_anything.nightscout.core import logbook as lb

        now = datetime(2026, 9, 30, 12, 0, tzinfo=timezone.utc)
        res = lb.build_logbook(
            self._entries(), [], from_date="2026-09-22", to_date="2026-09-22", tz="UTC", now=now
        )
        assert any("no treatment records" in w for w in res["warnings"])

    def test_to_before_from_raises(self):
        with pytest.raises(ValueError, match="before from_date"):
            self._build("2026-09-24", "2026-09-22")

    def test_invalid_date_in_range_raises(self):
        with pytest.raises(ValueError, match="invalid date in range"):
            self._build("2026-09-xx", "2026-09-22")

    def test_treatments_without_entries_warns(self):
        from cli_anything.nightscout.core import logbook as lb

        now = datetime(2026, 9, 30, 12, 0, tzinfo=timezone.utc)
        res = lb.build_logbook(
            [], self._txs(), from_date="2026-09-22", to_date="2026-09-22", tz="UTC", now=now
        )
        assert any("no CGM readings" in w for w in res["warnings"])

    def test_day_in_progress_flag(self):
        from cli_anything.nightscout.core import logbook as lb

        now = datetime(2026, 9, 22, 12, 0, tzinfo=timezone.utc)
        res = lb.build_logbook(
            self._entries(),
            self._txs(),
            from_date="2026-09-22",
            to_date="2026-09-22",
            tz="UTC",
            now=now,
        )
        assert res["days"][0]["day_in_progress"] is True

    def test_custom_thresholds_feed_bands_and_hypos(self):
        res = self._build(low=80, high=200)
        day0 = res["days"][0]
        # with low=80: 65,62,60,55 below; 140,150 in; 200,260 above
        assert day0["bands"]["tbr_pct"] == pytest.approx(57.14, abs=0.01)
        assert res["window"]["bands"]["low_threshold"] == 80.0
        assert res["days"][0]["hypo_count"] >= 1

    def test_mmol_units_report_both_scales(self):
        res = self._build(units="mmol")
        assert "mmol" in res["days"][0]["glucose"]["units"]
        assert res["days"][0]["glucose"]["mean_mmol"] < 20
        assert res["days"][0]["glucose"]["mean_mgdl"] > 50

    def test_tz_boundary_shifts_day_slices(self):
        from cli_anything.nightscout.core import logbook as lb

        # 2026-09-21T23:59Z is 2026-09-22 00:59 in Europe/London (BST, UTC+1)
        now = datetime(2026, 9, 30, 12, 0, tzinfo=timezone.utc)
        res = lb.build_logbook(
            self._entries(),
            self._txs(),
            from_date="2026-09-22",
            to_date="2026-09-22",
            tz="Europe/London",
            now=now,
        )
        # the 09-21T23:59Z reading is inside London-day 22
        assert res["days"][0]["glucose"]["count"] == 8


class TestReportLogbookCommand:
    """`report logbook` — CLI wiring over mocked core fetches (CliRunner)."""

    def _invoke(self, args, as_json=True, entries=None, txs=None):
        from click.testing import CliRunner

        from cli_anything.nightscout import nightscout_cli as mod

        entries = (
            entries
            if entries is not None
            else [
                {"type": "sgv", "sgv": 140, "dateString": "2026-09-22T01:00:00.000Z"},
                {"type": "sgv", "sgv": 150, "dateString": "2026-09-22T01:05:00.000Z"},
            ]
        )
        txs = (
            txs
            if txs is not None
            else [
                {
                    "eventType": "Meal Bolus",
                    "insulin": 4.2,
                    "carbs": 42,
                    "created_at": "2026-09-22T11:50:00.000Z",
                },
            ]
        )
        runner = CliRunner()
        full_args = ["--url", "https://ns.example.com", "--api-secret", "testsecret12chars"]
        full_args += ["--json"] if as_json else []
        full_args += args
        with (
            mock.patch.object(mod.entries_mod, "list_entries", return_value=entries) as sg_mock,
            mock.patch.object(mod.treatments_mod, "list_treatments", return_value=txs) as tx_mock,
        ):
            result = runner.invoke(mod.cli, full_args, standalone_mode=False, catch_exceptions=True)
        return result, sg_mock, tx_mock

    def test_json_shape_with_explicit_range(self):
        result, sg, tx = self._invoke(
            ["report", "logbook", "--from", "2026-09-22", "--to", "2026-09-24", "--tz", "UTC"]
        )
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["from_date"] == "2026-09-22"
        assert data["to_date"] == "2026-09-24"
        assert data["day_count"] == 3
        assert data["found"] is True
        day0 = data["days"][0]
        assert day0["date"] == "2026-09-22"
        assert day0["events"][0]["event_type"] == "Meal Bolus"
        assert day0["events"][0]["insulin"] == 4.2
        assert data["window"]["includes_basal"] is False
        # the fetch bounds match the requested range
        assert sg.call_args.kwargs["date_gte"] == "2026-09-22T00:00:00.000Z"
        assert sg.call_args.kwargs["date_lte"] == "2026-09-25T00:00:00.000Z"
        assert tx.call_args.kwargs["date_gte"] == "2026-09-22T00:00:00.000Z"

    def test_default_window_is_days_ending_today(self):
        result, sg, *_ = self._invoke(["report", "logbook", "--days", "3", "--tz", "UTC"])
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        expected = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        assert data["to_date"] == expected
        assert data["day_count"] == 3

    def test_days_ending_at_explicit_to(self):
        result, tg, *_ = self._invoke(
            ["report", "logbook", "--days", "5", "--to", "2026-09-24", "--tz", "UTC"]
        )
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["from_date"] == "2026-09-20"
        assert data["to_date"] == "2026-09-24"
        assert tg.call_args.kwargs["date_lte"] == "2026-09-25T00:00:00.000Z"

    def test_invalid_date_fails_cleanly(self):
        result, *_ = self._invoke(["report", "logbook", "--from", "09/22/2026"])
        assert result.exit_code != 0
        assert "invalid date" in (result.output + str(result.exception))

    def test_to_before_from_fails_cleanly(self):
        result, *_ = self._invoke(
            ["report", "logbook", "--from", "2026-09-24", "--to", "2026-09-22"]
        )
        assert result.exit_code != 0
        assert "before from_date" in (result.output + str(result.exception))

    def test_days_must_be_positive(self):
        result, *_ = self._invoke(["report", "logbook", "--days", "0"])
        assert result.exit_code != 0

    def test_human_output_with_events_and_threshold_note(self):
        result, *_ = self._invoke(
            ["report", "logbook", "--from", "2026-09-22", "--to", "2026-09-22", "--tz", "UTC"],
            as_json=False,
        )
        assert result.exit_code == 0, result.exception
        assert "report logbook 2026-09-22" in result.output
        assert "Meal Bolus" in result.output
        assert "4.2U insulin" in result.output
        assert "42.0g carbs" in result.output
        assert "hypo events" in result.output

    def test_human_empty_window(self):
        result, *_ = self._invoke(
            ["report", "logbook", "--from", "2026-09-22", "--to", "2026-09-22", "--tz", "UTC"],
            as_json=False,
            entries=[],
            txs=[],
        )
        assert result.exit_code == 0, result.exception
        assert "no CGM readings and no treatments" in result.output

    def test_human_truncates_long_event_lists(self):
        txs = [
            {
                "eventType": "Note",
                "notes": f"note-{i}",
                "created_at": f"2026-09-22T{i:02d}:00:00.000Z",
            }
            for i in range(5)
        ]
        result, *_ = self._invoke(
            [
                "report",
                "logbook",
                "--from",
                "2026-09-22",
                "--to",
                "2026-09-22",
                "--tz",
                "UTC",
                "--limit",
                "2",
            ],
            as_json=False,
            txs=txs,
        )
        assert result.exit_code == 0, result.exception
        assert "and 3 more events today" in result.output


# ─── report distribution: percentiles + histogram (v2.13.0) ────────────────


class TestDistributionCore:
    """`report.distribution` — window-wide percentiles and fixed-edge histogram."""

    def _entries(self, values, start="2026-09-22T00:00:00.000Z", step_h=1):
        base = datetime.fromisoformat(start.replace("Z", "+00:00"))
        out = []
        for i, v in enumerate(values):
            ts = base + timedelta(hours=step_h * i)
            out.append(
                {"type": "sgv", "sgv": v, "dateString": ts.strftime("%Y-%m-%dT%H:%M:%S.000Z")}
            )
        return out

    def test_percentile_helper_exact_and_interpolated(self):
        from cli_anything.nightscout.core import report as rep

        vals = [60, 70, 80, 90, 100]
        assert rep._percentile(sorted(vals), 50) == 80.0
        assert rep._percentile(sorted(vals), 0) == 60.0
        assert rep._percentile(sorted(vals), 100) == 100.0
        # [100, 200]: p50 lands exactly halfway.
        assert rep._percentile([100, 200], 50) == 150.0

    def test_known_percentiles_ten_readings(self):
        from cli_anything.nightscout.core import report as rep

        vals = [50, 60, 70, 80, 90, 100, 110, 120, 130, 140]
        res = rep.distribution(self._entries(vals), units="mg/dl", input_units="mg/dl")
        assert res["found"] is True
        assert res["count"] == 10
        assert res["percentile_mgdl"]["p50"] == 95.0
        assert res["percentile_mgdl"]["p25"] == 72.5
        assert res["percentile_mgdl"]["p75"] == 117.5
        assert res["iqr_mgdl"] == 45.0
        assert res["percentile_mgdl"]["p5"] == 54.5
        assert res["min_mgdl"] == 50.0
        assert res["max_mgdl"] == 140.0

    def test_single_reading_is_its_own_percentile(self):
        from cli_anything.nightscout.core import report as rep

        res = rep.distribution(self._entries([100]), units="mg/dl", input_units="mg/dl")
        assert res["found"] is True
        assert res["count"] == 1
        assert all(v == 100.0 for v in res["percentile_mgdl"].values())

    def test_empty_window_found_false(self):
        from cli_anything.nightscout.core import report as rep

        res = rep.distribution([], units="mg/dl")
        assert res["found"] is False
        assert res["count"] == 0
        assert res["bins"] == []
        assert res["percentile_mgdl"] == {}

    def test_non_sgv_and_none_sgv_are_ignored(self):
        from cli_anything.nightscout.core import report as rep

        entries = self._entries([100, 120]) + [
            {"type": "mbg", "mbg": 999, "dateString": "2026-09-22T03:00:00.000Z"},
            {"type": "sgv", "sgv": None, "dateString": "2026-09-22T04:00:00.000Z"},
        ]
        res = rep.distribution(entries, units="mg/dl", input_units="mg/dl")
        assert res["count"] == 2

    def test_bins_sum_to_count_and_pct_to_100(self):
        from cli_anything.nightscout.core import report as rep

        vals = [50, 60, 70, 80, 90, 100, 110, 120, 130, 140]
        res = rep.distribution(self._entries(vals), units="mg/dl", input_units="mg/dl")
        assert sum(b["count"] for b in res["bins"]) == 10
        assert sum(b["pct"] for b in res["bins"]) == pytest.approx(100.0)
        labels = [b["count"] for b in res["bins"]]
        # 40–80: 50/60/70; 80–120: 80..110; 120–160: 120..140
        assert labels[1] == 3
        assert labels[2] == 4
        assert labels[3] == 3
        assert labels[0] == 0

    def test_open_top_bin_swallows_high_readings(self):
        from cli_anything.nightscout.core import report as rep

        res = rep.distribution(self._entries([420, 380]), units="mg/dl", input_units="mg/dl")
        top = res["bins"][-1]
        assert top["from_mgdl"] == 400.0
        assert top["to_mgdl"] is None
        assert top["count"] == 1  # the 420
        assert res["max_mgdl"] == 420.0

    def test_custom_bin_width(self):
        from cli_anything.nightscout.core import report as rep

        res = rep.distribution(
            self._entries([50, 150, 350]),
            units="mg/dl",
            input_units="mg/dl",
            bin_width_mgdl=100.0,
        )
        # 0-100 / 100-200 / 200-300 / 300-400 / (no >=400 bins beyond the edge set)
        assert sum(b["count"] for b in res["bins"]) == 3
        assert [b["count"] for b in res["bins"]][:4] == [1, 1, 0, 1]

    def test_mmol_mode_adds_mmol_fields(self):
        from cli_anything.nightscout.core import report as rep

        vals = [50, 60, 70, 80, 90, 100, 110, 120, 130, 140]
        res = rep.distribution(self._entries(vals), units="mmol", input_units="mg/dl")
        assert res["units"] == "mmol/l"
        assert res["percentile_mmol"]["p50"] == round(95.0 / 18.018, 2)
        assert res["iqr_mmol"] == round(45.0 / 18.018, 2)
        assert "mean_mmol" in res and "from_mmol" in res["bins"][0]
        # mg/dL values stay authoritative in the histogram.
        assert res["bins"][0]["from_mgdl"] == 0.0

    def test_ranges_block_uses_the_same_thresholds(self):
        from cli_anything.nightscout.core import report as rep

        res = rep.distribution(self._entries([50, 100, 140, 200]), units="mg/dl")
        assert res["low_threshold"] == 70.0 and res["high_threshold"] == 180.0
        r = res["ranges"]
        assert r["tbr_pct"] == 25.0  # only the 50
        assert r["tar_pct"] == 25.0  # only the 200
        assert r["tir_pct"] == 50.0

    def test_custom_low_high_recompute_ranges(self):
        from cli_anything.nightscout.core import report as rep

        res = rep.distribution(self._entries([50, 100, 140, 200]), units="mg/dl", low=110, high=130)
        r = res["ranges"]
        assert r["low_threshold"] == 110 and r["high_threshold"] == 130
        assert r["tir_pct"] == 0.0
        assert r["tbr_pct"] == 50.0
        assert r["tar_pct"] == 50.0

    def test_negative_reading_is_counts_as_outlier_below(self):
        from cli_anything.nightscout.core import report as rep

        entries = self._entries([100]) + [
            {"type": "sgv", "sgv": -5, "dateString": "2026-09-22T09:00:00.000Z"}
        ]
        res = rep.distribution(entries, units="mg/dl", input_units="mg/dl")
        assert res["outliers"]["below"] == 1
        assert "found" in res and res["found"] is True

    def test_first_and_last_reading_iso(self):
        from cli_anything.nightscout.core import report as rep

        vals = [50, 60, 70, 80, 90, 100, 110, 120, 130, 140]
        res = rep.distribution(self._entries(vals), units="mg/dl", input_units="mg/dl")
        assert res["first_reading_at"] == "2026-09-22T00:00:00.000Z"
        assert res["last_reading_at"] == "2026-09-22T09:00:00.000Z"

    def test_gmi_and_cv_ride_along(self):
        from cli_anything.nightscout.core import report as rep

        vals = [50, 60, 70, 80, 90, 100, 110, 120, 130, 140]
        res = rep.distribution(self._entries(vals), units="mg/dl", input_units="mg/dl")
        assert res["mean_mgdl"] == 95.0
        assert res["gmi_pct"] == pytest.approx(3.31 + 0.02392 * 95, abs=0.01)
        assert res["stdev_mgdl"] == pytest.approx(28.72, abs=0.05)


class TestReportDistributionCommand:
    """`report distribution` — CLI wiring over mocked core fetches (CliRunner)."""

    def _invoke(self, args, as_json=True, entries=None):
        from click.testing import CliRunner

        from cli_anything.nightscout import nightscout_cli as mod

        entries = (
            entries
            if entries is not None
            else [
                {"type": "sgv", "sgv": v, "dateString": f"2026-09-22T{i:02d}:00:00.000Z"}
                for i, v in enumerate([50, 60, 70, 80, 90, 100, 110, 120, 130, 140])
            ]
        )
        runner = CliRunner()
        full_args = ["--url", "https://ns.example.com", "--api-secret", "testsecret12chars"]
        full_args += ["--json"] if as_json else []
        full_args += args
        with (
            mock.patch.object(mod.entries_mod, "list_entries", return_value=entries) as sg_mock,
        ):
            result = runner.invoke(mod.cli, full_args, standalone_mode=False, catch_exceptions=True)
        return result, sg_mock

    def test_json_shape_default_window(self):
        result, sg = self._invoke(["report", "distribution", "--days", "1"])
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["found"] is True
        assert data["count"] == 10
        assert data["percentile_mgdl"]["p50"] == 95.0
        assert data["ranges"]["tir_pct"] == 80.0
        assert sum(b["count"] for b in data["bins"]) == 10

    def test_from_to_window_plumbs_into_fetch(self):
        result, sg = self._invoke(
            ["report", "distribution", "--from", "2026-09-22", "--to", "2026-09-23"]
        )
        assert result.exit_code == 0, result.exception
        assert sg.call_args.kwargs["date_gte"] == "2026-09-22T00:00:00.000Z"
        assert sg.call_args.kwargs["date_lte"] == "2026-09-23T00:00:00.000Z"
        assert sg.call_args.kwargs["type_"] == "sgv"

    def test_low_high_plumb_into_ranges(self):
        result, _ = self._invoke(["report", "distribution", "--low", "100", "--high", "120"])
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["low_threshold"] == 100
        assert data["high_threshold"] == 120

    def test_bin_width_plumbs_through(self):
        result, _ = self._invoke(["report", "distribution", "--bin-width", "100"])
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        # 100 wide bins over 0–400 → top bin is open-ended at >=400.
        assert data["bins"][0]["to_mgdl"] == 100.0
        assert data["bins"][-1]["to_mgdl"] is None

    def test_mmol_mode(self):
        result, _ = self._invoke(["report", "distribution", "--units", "mmol"])
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["units"] == "mmol/l"
        assert data["percentile_mmol"]["p50"] == round(95.0 / 18.018, 2)

    def test_json_empty_window_found_false(self):
        result, _ = self._invoke(["report", "distribution", "--days", "1"], entries=[])
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["found"] is False
        assert data["count"] == 0

    def test_human_output_shows_percentiles_and_bins(self):
        result, _ = self._invoke(["report", "distribution", "--days", "1"], as_json=False)
        assert result.exit_code == 0, result.exception
        assert "readings: 10" in result.output
        assert "p50 95" in result.output
        assert "IQR" in result.output
        assert "80–120 mg/dL" in result.output
        assert "ranges (70–180 mg/dL):  in 80.0%" in result.output

    def test_human_empty_window_says_so(self):
        result, _ = self._invoke(
            ["report", "distribution", "--days", "1"], as_json=False, entries=[]
        )
        assert result.exit_code == 0, result.exception
        assert "no sgv readings" in result.output

    def test_zero_bin_width_falls_back_to_default(self):
        result, _ = self._invoke(["report", "distribution", "--bin-width", "0"])
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert len(data["bins"]) > 5  # fell back to the 40-wide default


# ─── report intraday: day × hour grid (v2.14.0) ────────────────────────────


class TestIntradayGridCore:
    """`report.intraday_grid` — day × hour mean-glucose heatmap."""

    def _e(self, iso: str, sgv):
        return {"type": "sgv", "sgv": sgv, "dateString": iso}

    def test_day_rows_and_hour_cells(self):
        from cli_anything.nightscout.core import report as rep

        entries = [
            self._e("2026-10-14T05:00:00.000Z", 100),
            self._e("2026-10-14T05:30:00.000Z", 200),
            self._e("2026-10-14T08:10:00.000Z", 120),
            self._e("2026-10-15T05:00:00.000Z", 90),
        ]
        res = rep.intraday_grid(entries, units="mg/dl", input_units="mg/dl")
        assert res["found"] is True
        assert res["total_readings"] == 4
        assert [d["date"] for d in res["days"]] == ["2026-10-14", "2026-10-15"]
        assert res["units"] == "mg/dl"

        d1 = res["days"][0]
        assert d1["count"] == 3
        assert d1["mean_mgdl"] == 140.0  # (100+200+120)/3
        assert d1["min_mgdl"] == 100.0
        assert d1["max_mgdl"] == 200.0
        assert d1["tir_pct"] == 66.67  # 100 and 120 in; 200 above 180

        cells = {c["hour"]: c for c in d1["cells"]}
        assert set(cells) == {5, 8}  # only observed hours, sorted
        assert cells[5]["count"] == 2
        assert cells[5]["mean_mgdl"] == 150.0
        assert cells[5]["tir_pct"] == 50.0
        assert cells[5]["above_count"] == 1
        assert cells[8]["count"] == 1
        assert cells[8]["mean_mgdl"] == 120.0

    def test_empty_window_found_false(self):
        from cli_anything.nightscout.core import report as rep

        res = rep.intraday_grid([], units="mg/dl")
        assert res["found"] is False
        assert res["total_readings"] == 0
        assert res["days"] == []

    def test_tz_moves_day_and_hour(self):
        """05:00 UTC on Oct 14 is 14:00 in Tokyo — the cell must move."""
        from cli_anything.nightscout.core import report as rep

        res = rep.intraday_grid(
            [self._e("2026-10-14T05:00:00.000Z", 100)],
            units="mg/dl",
            input_units="mg/dl",
            tz="Asia/Tokyo",
        )
        d = res["days"][0]
        assert d["date"] == "2026-10-14"
        assert [c["hour"] for c in d["cells"]] == [14]

    def test_tz_crosses_day_boundary(self):
        """15:30 UTC on Sep 30 is 00:30 Oct 1 in Tokyo — the day must move."""
        from cli_anything.nightscout.core import report as rep

        res = rep.intraday_grid(
            [self._e("2026-09-30T15:30:00.000Z", 100)],
            units="mg/dl",
            input_units="mg/dl",
            tz="Asia/Tokyo",
        )
        assert [d["date"] for d in res["days"]] == ["2026-10-01"]
        assert res["days"][0]["cells"][0]["hour"] == 0

    def test_mmol_mode_adds_mmol_twins(self):
        from cli_anything.nightscout.core import report as rep

        entries = [
            self._e("2026-10-14T05:00:00.000Z", 80),
            self._e("2026-10-14T05:30:00.000Z", 100),
            self._e("2026-10-14T05:40:00.000Z", 200),
        ]
        res = rep.intraday_grid(entries, units="mmol", input_units="mg/dl")
        assert res["units"] == "mmol/l"
        d = res["days"][0]
        assert d["mean_mmol"] == round(d["mean_mgdl"] / 18.018, 2)
        assert d["min_mmol"] == round(d["min_mgdl"] / 18.018, 2)
        assert d["max_mmol"] == round(d["max_mgdl"] / 18.018, 2)
        assert d["cells"][0]["mean_mmol"] == round(d["cells"][0]["mean_mgdl"] / 18.018, 2)

    def test_custom_thresholds_drive_band_split(self):
        from cli_anything.nightscout.core import report as rep

        entries = [
            self._e("2026-10-14T05:00:00.000Z", 80),
            self._e("2026-10-14T05:30:00.000Z", 120),
            self._e("2026-10-14T05:40:00.000Z", 200),
        ]
        res = rep.intraday_grid(entries, units="mg/dl", input_units="mg/dl", low=100, high=180)
        assert res["low_threshold"] == 100.0
        assert res["high_threshold"] == 180.0
        cell = res["days"][0]["cells"][0]
        assert cell["below_count"] == 1  # the 80
        assert cell["in_range_count"] == 1  # the 120
        assert cell["above_count"] == 1  # the 200
        assert res["days"][0]["tir_pct"] == 33.33

    def test_non_sgv_undated_and_none_sgv_ignored(self):
        from cli_anything.nightscout.core import report as rep

        entries = [
            self._e("2026-10-14T05:00:00.000Z", 100),
            {"type": "mbg", "mbg": 999, "dateString": "2026-10-14T06:00:00.000Z"},
            {"type": "sgv", "sgv": None, "dateString": "2026-10-14T06:30:00.000Z"},
            {"type": "sgv", "sgv": 110},  # no timestamp at all
        ]
        res = rep.intraday_grid(entries, units="mg/dl", input_units="mg/dl")
        assert res["total_readings"] == 1
        assert res["found"] is True

    def test_only_untimed_entries_is_found_false(self):
        from cli_anything.nightscout.core import report as rep

        res = rep.intraday_grid([{"type": "sgv", "sgv": 100}], units="mg/dl", input_units="mg/dl")
        assert res["found"] is False
        assert res["days"] == []


# ─── core/sensors — revoke-last-change (v2.15.0) ─────────────────────────────


class TestFindLastHabridgePair:
    """`find_last_habridge_pair` — pure decision logic, no network."""

    def _tx(self, event, at, entered_by="ha-bridge", _id="a" * 24):
        return {"eventType": event, "enteredBy": entered_by, "created_at": at, "_id": _id}

    def test_found_eligible_pair(self):
        from cli_anything.nightscout.core import sensors as sensors_mod

        now = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)
        txs = [
            self._tx("Sensor Stop", "2026-10-20T11:00:00.000Z"),
            self._tx("Sensor Start", "2026-10-20T11:05:00.000Z", _id="b" * 24),
        ]
        d = sensors_mod.find_last_habridge_pair(txs, now=now)
        assert d["found"] is True
        assert d["status"] == "pair"
        assert d["stop"]["_id"] == "a" * 24
        assert d["start"]["_id"] == "b" * 24
        assert d["pair_gap_minutes"] == 5.0
        assert d["pair_age_hours"] == 0.92

    def test_most_recent_pair_wins(self):
        from cli_anything.nightscout.core import sensors as sensors_mod

        now = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)
        txs = [
            self._tx("Sensor Stop", "2026-10-18T11:00:00.000Z", _id="old" + "1" * 20),
            self._tx("Sensor Start", "2026-10-18T11:05:00.000Z"),
            self._tx("Sensor Stop", "2026-10-20T11:00:00.000Z", _id="new" + "1" * 20),
            self._tx("Sensor Start", "2026-10-20T11:05:00.000Z"),
        ]
        d = sensors_mod.find_last_habridge_pair(txs, now=now)
        assert d["found"] is True
        assert d["stop"]["_id"] == "new" + "1" * 20

    def test_manual_events_ignored(self):
        """Manually-entered sensor events (no ha-bridge prefix) are never candidates."""
        from cli_anything.nightscout.core import sensors as sensors_mod

        now = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)
        txs = [
            self._tx("Sensor Stop", "2026-10-20T11:00:00.000Z", entered_by="manual"),
            self._tx("Sensor Start", "2026-10-20T11:05:00.000Z", entered_by="Jon"),
        ]
        d = sensors_mod.find_last_habridge_pair(txs, now=now)
        assert d["found"] is False
        assert d["status"] == "none"
        assert d["reason"]

    def test_empty_input_is_none_not_crash(self):
        from cli_anything.nightscout.core import sensors as sensors_mod

        d = sensors_mod.find_last_habridge_pair([])
        assert d["found"] is False
        assert d["status"] == "none"
        assert d["stop"] is None and d["start"] is None

    def test_far_apart_records_are_not_a_pair(self):
        from cli_anything.nightscout.core import sensors as sensors_mod

        now = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)
        txs = [
            self._tx("Sensor Stop", "2026-10-20T09:00:00.000Z"),
            self._tx("Sensor Start", "2026-10-20T11:55:00.000Z"),
        ]
        d = sensors_mod.find_last_habridge_pair(txs, now=now, max_pair_gap_minutes=30)
        assert d["found"] is False
        assert d["status"] == "unpaired"
        assert d["pair_gap_minutes"] == 175.0

    def test_stale_pair_refused(self):
        from cli_anything.nightscout.core import sensors as sensors_mod

        now = datetime(2026, 10, 30, 12, 0, tzinfo=timezone.utc)
        txs = [
            self._tx("Sensor Stop", "2026-10-20T11:00:00.000Z"),
            self._tx("Sensor Start", "2026-10-20T11:05:00.000Z"),
        ]
        d = sensors_mod.find_last_habridge_pair(txs, now=now)
        assert d["found"] is False
        assert d["status"] == "too_stale"
        # even at generous gap, age kills it
        d2 = sensors_mod.find_last_habridge_pair(txs, now=now, max_age_hours=48.0)
        assert d2["status"] == "too_stale"

    def test_custom_prefix_and_gap(self):
        from cli_anything.nightscout.core import sensors as sensors_mod

        now = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)
        txs = [
            {
                "eventType": "Sensor Stop",
                "enteredBy": "my-bridge",
                "created_at": "2026-10-20T11:00:00.000Z",
                "_id": "c" * 24,
            },
            {
                "eventType": "Sensor Start",
                "enteredBy": "my-bridge",
                "created_at": "2026-10-20T11:25:00.000Z",
                "_id": "d" * 24,
            },
        ]
        ok = sensors_mod.find_last_habridge_pair(
            txs, now=now, entered_by_prefix="my-bridge", max_pair_gap_minutes=30
        )
        assert ok["found"] is True
        refused = sensors_mod.find_last_habridge_pair(
            txs, now=now, entered_by_prefix="my-bridge", max_pair_gap_minutes=10
        )
        assert refused["status"] == "unpaired"

    def test_naive_timestamps_are_tolerated(self):
        from cli_anything.nightscout.core import sensors as sensors_mod

        now = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)
        txs = [
            {
                "eventType": "Sensor Stop",
                "enteredBy": "ha-bridge",
                "created_at": "2026-10-20T11:00:00",
                "_id": "e" * 24,
            },
            {
                "eventType": "Sensor Start",
                "enteredBy": "ha-bridge",
                "created_at": "2026-10-20T11:05:00",
                "_id": "f" * 24,
            },
        ]
        d = sensors_mod.find_last_habridge_pair(txs, now=now)
        assert d["found"] is True


class TestPlanAndExecuteRevoke:
    """`plan_revoke_last_change` + `execute_revoke` — HTTP layer mocked."""

    def _iso(self, hours_ago: float) -> str:
        now = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)
        return (now - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    def test_plan_fetches_window_and_finds_pair(self):
        from cli_anything.nightscout.core import sensors as sensors_mod

        captured = {}
        fixed_now = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)

        def fake_list(**kwargs):
            captured.update(kwargs)
            return [
                {
                    "eventType": "Sensor Stop",
                    "enteredBy": "ha-bridge",
                    "created_at": "2026-10-20T11:00:00.000Z",
                    "_id": "a" * 24,
                },
                {
                    "eventType": "Sensor Start",
                    "enteredBy": "ha-bridge",
                    "created_at": "2026-10-20T11:05:00.000Z",
                    "_id": "b" * 24,
                },
            ]

        with mock.patch.object(sensors_mod.treatments_mod, "list_treatments", fake_list):
            plan = sensors_mod.plan_revoke_last_change(
                conn={"server_url": "https://x"},
                max_age_hours=24.0,
                now=fixed_now,
            )
        assert captured["count"] == sensors_mod._PAIR_SCAN_COUNT
        assert captured["date_gte"] and captured["date_lte"]
        assert plan["found"] is True
        assert plan["window_from"] and plan["window_to"]
        assert plan["scanned"] == 2

    def test_plan_no_events_found_false(self):
        from cli_anything.nightscout.core import sensors as sensors_mod

        with mock.patch.object(sensors_mod.treatments_mod, "list_treatments", return_value=[]):
            plan = sensors_mod.plan_revoke_last_change(conn={"server_url": "https://x"})
        assert plan["found"] is False
        assert plan["status"] == "none"
        assert plan["reason"]

    def test_execute_deletes_both_records(self):
        from cli_anything.nightscout.core import sensors as sensors_mod

        deleted = []

        def fake_delete(spec, *, conn):
            deleted.append(spec)
            return {"deleted": 1}

        plan = {
            "found": True,
            "status": "pair",
            "stop": {"_id": "stop1", "created_at": "t1"},
            "start": {"_id": "start1", "created_at": "t2"},
        }
        with mock.patch.object(sensors_mod.treatments_mod, "delete_treatment", fake_delete):
            res = sensors_mod.execute_revoke(plan, conn={"server_url": "https://x"})
        assert deleted == ["stop1", "start1"]
        assert res["found"] is True
        assert [r["_id"] for r in res["revoked"]] == ["stop1", "start1"]
        assert res["failed"] == []

    def test_execute_skips_when_plan_not_found(self):
        from cli_anything.nightscout.core import sensors as sensors_mod

        def boom(*_a, **_k):
            raise AssertionError("delete called on a refused plan")

        with mock.patch.object(sensors_mod.treatments_mod, "delete_treatment", boom):
            res = sensors_mod.execute_revoke(
                {"found": False, "status": "unpaired"}, conn={"server_url": "https://x"}
            )
        assert res["revoked"] == []
        assert res["reason"] == "unpaired" or res["status"] == "unpaired"

    def test_execute_reports_partial_failure(self):
        from cli_anything.nightscout.core import sensors as sensors_mod

        def fake_delete(spec, *, conn):
            if spec == "stop1":
                raise RuntimeError("503")
            return {}

        plan = {
            "found": True,
            "status": "pair",
            "stop": {"_id": "stop1"},
            "start": {"_id": "start1"},
        }
        with mock.patch.object(sensors_mod.treatments_mod, "delete_treatment", fake_delete):
            res = sensors_mod.execute_revoke(plan, conn={"server_url": "https://x"})
        assert res["revoked"] == [{"label": "Sensor Start", "_id": "start1", "created_at": None}]
        assert res["failed"][0]["_id"] == "stop1"
        assert "503" in res["failed"][0]["error"]

    def test_revoke_last_sensor_change_dry_run_touches_nothing(self):
        from cli_anything.nightscout.core import sensors as sensors_mod

        def fake_list(**kwargs):
            return [
                {
                    "eventType": "Sensor Stop",
                    "enteredBy": "ha-bridge",
                    "created_at": "2026-10-20T11:00:00.000Z",
                    "_id": "a" * 24,
                },
                {
                    "eventType": "Sensor Start",
                    "enteredBy": "ha-bridge",
                    "created_at": "2026-10-20T11:05:00.000Z",
                    "_id": "b" * 24,
                },
            ]

        def boom(*_a, **_k):
            raise AssertionError("delete called during dry-run")

        with (
            mock.patch.object(sensors_mod.treatments_mod, "list_treatments", fake_list),
            mock.patch.object(sensors_mod.treatments_mod, "delete_treatment", boom),
        ):
            res = sensors_mod.revoke_last_sensor_change(
                conn={"server_url": "https://x"},
                dry_run=True,
                now=datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc),
            )
        assert res["dry_run"] is True
        assert sorted(res["would_delete"]) == sorted(["a" * 24, "b" * 24])
        assert res["found"] is True

    def test_revoke_last_sensor_change_refused_leaves_records(self):
        from cli_anything.nightscout.core import sensors as sensors_mod

        def boom(*_a, **_k):
            raise AssertionError("delete called on a refused plan")

        with (
            mock.patch.object(sensors_mod.treatments_mod, "list_treatments", return_value=[]),
            mock.patch.object(sensors_mod.treatments_mod, "delete_treatment", boom),
        ):
            res = sensors_mod.revoke_last_sensor_change(conn={"server_url": "https://x"})
        assert res["found"] is False
        assert res["status"] == "none"


class TestSensorsRevokeLastChangeCommand:
    """`sensors revoke-last-change` — CLI wiring over mocked core (CliRunner)."""

    def _invoke(self, args, as_json=True):
        from click.testing import CliRunner

        from cli_anything.nightscout import nightscout_cli as mod
        from cli_anything.nightscout.core import sensors as sensors_mod

        runner = CliRunner()
        full_args = ["--url", "https://ns.example.com", "--api-secret", "testsecret12chars"]
        full_args += ["--json"] if as_json else []
        full_args += args
        plan = {
            "found": True,
            "status": "pair",
            "reason": None,
            "stop": {
                "_id": "a" * 24,
                "eventType": "Sensor Stop",
                "enteredBy": "ha-bridge",
                "created_at": "2026-10-20T11:00:00.000Z",
            },
            "start": {
                "_id": "b" * 24,
                "eventType": "Sensor Start",
                "enteredBy": "ha-bridge",
                "created_at": "2026-10-20T11:05:00.000Z",
            },
            "pair_gap_minutes": 5.0,
            "pair_age_hours": 1.0,
            "window_from": "2026-10-20T00:00:00.000Z",
            "window_to": "2026-10-20T12:00:00.000Z",
            "scanned": 3,
        }
        with (
            mock.patch.object(
                sensors_mod, "plan_revoke_last_change", return_value=dict(plan)
            ) as plan_mock,
            mock.patch.object(
                sensors_mod,
                "execute_revoke",
                return_value={
                    "found": True,
                    "status": "pair",
                    "revoked": [
                        {"label": "Sensor Stop", "_id": "a" * 24, "created_at": "t1"},
                        {"label": "Sensor Start", "_id": "b" * 24, "created_at": "t2"},
                    ],
                    "failed": [],
                },
            ) as exec_mock,
        ):
            result = runner.invoke(mod.cli, full_args, standalone_mode=False, catch_exceptions=True)
        return result, plan_mock, exec_mock

    def test_json_flow_with_yes(self):
        result, plan_mock, exec_mock = self._invoke(["sensors", "revoke-last-change", "--yes"])
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["found"] is True
        assert [r["_id"] for r in data["revoked"]] == ["a" * 24, "b" * 24]
        assert plan_mock.call_args.kwargs["max_age_hours"] == 24.0
        assert exec_mock.call_args is not None

    def test_options_propagate(self):
        result, plan_mock, _ = self._invoke(
            [
                "sensors",
                "revoke-last-change",
                "--yes",
                "--max-age-hours",
                "6",
                "--max-pair-gap",
                "10",
                "--entered-by-prefix",
                "my-bridge",
            ]
        )
        assert result.exit_code == 0, result.exception
        assert plan_mock.call_args.kwargs["max_age_hours"] == 6.0
        assert plan_mock.call_args.kwargs["max_pair_gap_minutes"] == 10
        assert plan_mock.call_args.kwargs["entered_by_prefix"] == "my-bridge"

    def test_without_yes_aborts_on_noninteractive_stdin(self):
        result, _, exec_mock = self._invoke(["sensors", "revoke-last-change"])
        assert result.exit_code != 0
        assert exec_mock.call_args is None

    def test_nothing_to_revoke_emits_plan(self):
        from click.testing import CliRunner

        from cli_anything.nightscout import nightscout_cli as mod
        from cli_anything.nightscout.core import sensors as sensors_mod

        runner = CliRunner()
        with mock.patch.object(
            sensors_mod,
            "plan_revoke_last_change",
            return_value={
                "found": False,
                "status": "none",
                "reason": "no ha-bridge Stop/Start events",
                "stop": None,
                "start": None,
            },
        ) as plan_mock:
            result = runner.invoke(
                mod.cli,
                [
                    "--url",
                    "https://ns.example.com",
                    "--json",
                    "sensors",
                    "revoke-last-change",
                    "--yes",
                ],
                standalone_mode=False,
                catch_exceptions=True,
            )
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["found"] is False
        assert "no ha-bridge" in data["reason"]

    def test_dry_run_sends_nothing(self):
        from click.testing import CliRunner

        from cli_anything.nightscout import nightscout_cli as mod
        from cli_anything.nightscout.core import sensors as sensors_mod

        runner = CliRunner()

        def boom(*_a, **_k):
            raise AssertionError("network call made during --dry-run")

        with (
            mock.patch.object(sensors_mod, "plan_revoke_last_change", boom),
            mock.patch.object(sensors_mod, "execute_revoke", boom),
        ):
            result = runner.invoke(
                mod.cli,
                [
                    "--url",
                    "https://ns.example.com",
                    "--json",
                    "--dry-run",
                    "sensors",
                    "revoke-last-change",
                ],
                standalone_mode=False,
                catch_exceptions=True,
            )
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output) if result.output.strip() else {}
        assert data.get("dry_run") is True
        assert "DELETE" in data.get("would", "")

    def test_human_flow(self):
        result, *_ = self._invoke(["sensors", "revoke-last-change", "--yes"], as_json=False)
        assert result.exit_code == 0, result.exception
        assert "revoked 2 record(s)" in result.output
        assert "a" * 24 in result.output


class TestSensorsRevokeEdgeCases:
    """Remaining branches: unparseable timestamps, missing ids, full wrapper."""

    def test_unparseable_timestamps_refused(self):
        from cli_anything.nightscout.core import sensors as sensors_mod

        now = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)
        txs = [
            {
                "eventType": "Sensor Stop",
                "enteredBy": "ha-bridge",
                "created_at": "not-a-timestamp",
                "_id": "a" * 24,
            },
            {
                "eventType": "Sensor Start",
                "enteredBy": "ha-bridge",
                "created_at": "also-not-a-timestamp",
                "_id": "b" * 24,
            },
        ]
        d = sensors_mod.find_last_habridge_pair(txs, now=now)
        assert d["found"] is False
        assert d["status"] == "unparseable"
        assert " refusing" in d["reason"] or "refus" in d["reason"]

    def test_execute_reports_missing_id(self):
        from cli_anything.nightscout.core import sensors as sensors_mod

        deleted = []

        def fake_delete(spec, *, conn):
            deleted.append(spec)
            return {"deleted": 1}

        plan = {
            "found": True,
            "status": "pair",
            "stop": {"_id": "stop1"},
            "start": {"eventType": "Sensor Start"},  # no _id
        }
        with mock.patch.object(sensors_mod.treatments_mod, "delete_treatment", fake_delete):
            res = sensors_mod.execute_revoke(plan, conn={"server_url": "https://x"})
        # Only the record WITH an id is deleted; the other is reported.
        assert deleted == ["stop1"]
        assert [r["_id"] for r in res["revoked"]] == ["stop1"]
        assert res["failed"][0]["_id"] is None
        assert res["failed"][0]["error"] == "missing _id"

    def test_revoke_last_sensor_change_executes_when_found(self):
        from cli_anything.nightscout.core import sensors as sensors_mod

        fixed_now = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)

        def fake_list(**_kwargs):
            return [
                {
                    "eventType": "Sensor Stop",
                    "enteredBy": "ha-bridge",
                    "created_at": "2026-10-20T11:00:00.000Z",
                    "_id": "a" * 24,
                },
                {
                    "eventType": "Sensor Start",
                    "enteredBy": "ha-bridge",
                    "created_at": "2026-10-20T11:05:00.000Z",
                    "_id": "b" * 24,
                },
            ]

        deleted = []

        def fake_delete(spec, *, conn):
            deleted.append(spec)
            return {"deleted": 1}

        with (
            mock.patch.object(sensors_mod.treatments_mod, "list_treatments", fake_list),
            mock.patch.object(sensors_mod.treatments_mod, "delete_treatment", fake_delete),
        ):
            res = sensors_mod.revoke_last_sensor_change(
                conn={"server_url": "https://x"}, now=fixed_now
            )
        assert deleted == ["a" * 24, "b" * 24]
        assert res["dry_run"] is False
        assert len(res["revoked"]) == 2
        assert res["plan"]["found"] is True


# ─── core/import_data (v2.16.0 bulk backfill import) ───────────────────────


class TestParseRecords:
    def setup_method(self):
        from cli_anything.nightscout.core import import_data

        self.mod = import_data

    def test_json_array(self):
        rows = self.mod.parse_records('[{"sgv": 100}, {"sgv": 120}]', source="f.json")
        assert len(rows) == 2 and rows[0]["sgv"] == 100

    def test_json_single_object_becomes_one_row(self):
        rows = self.mod.parse_records('{"sgv": 100}', source="f.json")
        assert rows == [{"sgv": 100}]

    def test_ndjson(self):
        rows = self.mod.parse_records('{"sgv": 100}\n\n{"sgv": 120}\n', fmt="ndjson")
        assert len(rows) == 2 and rows[1]["sgv"] == 120

    def test_ndjson_bad_line_names_line(self):
        with pytest.raises(ValueError, match="line 2"):
            self.mod.parse_records('{"sgv": 100}\nnot json\n', fmt="ndjson")

    def test_csv(self):
        rows = self.mod.parse_records("sgv,dateString\n100,2024-01-15T08:00:00Z\n", fmt="csv")
        assert len(rows) == 1 and rows[0]["sgv"] == "100"

    def test_csv_none_keys_dropped(self):
        rows = self.mod.parse_records("sgv\n100\n", fmt="csv")
        assert rows == [{"sgv": "100"}]

    def test_auto_detects_csv(self):
        rows = self.mod.parse_records("sgv\n100\n120\n")
        assert len(rows) == 2

    def test_auto_detects_json(self):
        rows = self.mod.parse_records('[{"sgv": 100}]')
        assert rows == [{"sgv": 100}]

    def test_empty_raises(self):
        with pytest.raises(ValueError, match="empty"):
            self.mod.parse_records("   \n", source="f")

    def test_unsupported_fmt_raises(self):
        with pytest.raises(ValueError, match="unsupported format"):
            self.mod.parse_records("[1]", fmt="yaml")

    def test_non_object_row_raises(self):
        with pytest.raises(ValueError, match="expected a JSON object"):
            self.mod.parse_records("[42]", fmt="json")


class TestParseDateToMs:
    def setup_method(self):
        from cli_anything.nightscout.core import import_data

        self.mod = import_data

    def test_epoch_ms(self):
        assert self.mod.parse_date_to_ms(1705305600000, row=0) == 1705305600000

    def test_epoch_seconds_becomes_ms(self):
        assert self.mod.parse_date_to_ms(1705305600, row=0) == 1705305600000

    def test_numeric_string(self):
        assert self.mod.parse_date_to_ms(" 1705305600 ", row=0) == 1705305600000

    def test_iso_string_with_z(self):
        assert self.mod.parse_date_to_ms("2024-01-15T08:00:00Z", row=0) == 1705305600000

    def test_naive_iso_taken_as_utc(self):
        assert self.mod.parse_date_to_ms("2024-01-15T08:00:00", row=0) == 1705305600000

    def test_invalid_string_raises(self):
        with pytest.raises(ValueError, match="unparseable date"):
            self.mod.parse_date_to_ms("not a date", row=3)

    def test_none_raises(self):
        with pytest.raises(ValueError, match="missing or invalid date"):
            self.mod.parse_date_to_ms(None, row=0)

    def test_bool_raises(self):
        with pytest.raises(ValueError, match="missing or invalid"):
            self.mod.parse_date_to_ms(True, row=0)

    def test_list_raises(self):
        with pytest.raises(ValueError, match="unsupported date type"):
            self.mod.parse_date_to_ms([1], row=0)


class TestCoerceEntryRow:
    def setup_method(self):
        from cli_anything.nightscout.core import import_data

        self.mod = import_data

    def test_valid_sgv_wire_shape(self):
        rec = self.mod.coerce_entry_row(
            {"sgv": 112, "dateString": "2024-01-15T08:00:00Z", "direction": "Flat"},
            row=0,
            device="dev",
        )
        assert rec["type"] == "sgv"
        assert rec["sgv"] == 112.0
        assert rec["date"] == 1705305600000
        assert rec["dateString"] == "2024-01-15T08:00:00.000Z"
        assert rec["device"] == "dev"
        assert rec["direction"] == "Flat"

    def test_type_defaults_to_sgv(self):
        rec = self.mod.coerce_entry_row({"sgv": 90, "date": 1705305600000}, row=0, device="d")
        assert rec["type"] == "sgv"

    def test_mbg_reads_mbg_key(self):
        rec = self.mod.coerce_entry_row(
            {"type": "mbg", "mbg": 105, "date": 1705305600000}, row=0, device="d"
        )
        assert rec["mbg"] == 105 and "sgv" not in rec

    def test_cal_is_refused(self):
        with pytest.raises(ValueError, match="not supported for bulk import"):
            self.mod.coerce_entry_row(
                {"type": "cal", "sgv": 1, "date": 1705305600000}, row=0, device="d"
            )

    def test_bogus_type_refused(self):
        with pytest.raises(ValueError, match="type must be one of"):
            self.mod.coerce_entry_row(
                {"type": "bogus", "sgv": 1, "date": 1705305600000}, row=0, device="d"
            )

    def test_value_fallback_key(self):
        rec = self.mod.coerce_entry_row({"value": 88, "date": 1705305600000}, row=0, device="d")
        assert rec["sgv"] == 88.0

    def test_missing_glucose_refused(self):
        with pytest.raises(ValueError, match="no glucose value"):
            self.mod.coerce_entry_row({"date": 1705305600000}, row=0, device="d")

    def test_missing_date_refused(self):
        with pytest.raises(ValueError, match="no date"):
            self.mod.coerce_entry_row({"sgv": 100}, row=0, device="d")

    def test_invalid_direction_refused(self):
        with pytest.raises(ValueError, match="invalid direction"):
            self.mod.coerce_entry_row(
                {"sgv": 100, "date": 1705305600000, "direction": "Sideways"}, row=0, device="d"
            )

    def test_direction_may_be_omitted(self):
        rec = self.mod.coerce_entry_row({"sgv": 100, "date": 1705305600000}, row=0, device="d")
        assert "direction" not in rec

    def test_non_positive_glucose_refused(self):
        with pytest.raises(ValueError, match="must be > 0"):
            self.mod.coerce_entry_row({"sgv": 0, "date": 1705305600000}, row=0, device="d")

    def test_numeric_string_glucose(self):
        rec = self.mod.coerce_entry_row({"sgv": "112", "date": 1705305600000}, row=0, device="d")
        assert rec["sgv"] == 112.0

    def test_non_dict_refused(self):
        with pytest.raises(ValueError, match="expected a JSON object"):
            self.mod.coerce_entry_row([1, 2], row=7, device="d")  # type: ignore[arg-type]

    def test_row_index_in_error(self):
        with pytest.raises(ValueError, match="row 4"):
            self.mod.coerce_entry_row({"date": "nonsense"}, row=4, device="d")


class TestCoerceTreatmentRow:
    def setup_method(self):
        from cli_anything.nightscout.core import import_data

        self.mod = import_data

    def test_valid_row(self):
        rec = self.mod.coerce_treatment_row(
            {
                "eventType": "Meal Bolus",
                "carbs": 30,
                "insulin": 3.0,
                "timestamp": "2024-01-15T12:00:00Z",
            },
            row=0,
        )
        assert rec["eventType"] == "Meal Bolus"
        assert rec["created_at"] == "2024-01-15T12:00:00.000Z"
        assert rec["carbs"] == 30.0 and rec["insulin"] == 3.0

    def test_missing_event_type_refused(self):
        with pytest.raises(ValueError, match="no eventType"):
            self.mod.coerce_treatment_row({"carbs": 30, "date": 1705305600000}, row=0)

    def test_missing_timestamp_refused(self):
        with pytest.raises(ValueError, match="no timestamp"):
            self.mod.coerce_treatment_row({"eventType": "Meal Bolus", "carbs": 30}, row=0)

    def test_carbs_string_coerced(self):
        rec = self.mod.coerce_treatment_row(
            {"eventType": "Carb Correction", "carbs": "15", "date_ms": 1705305600000}, row=0
        )
        assert rec["carbs"] == 15.0

    def test_negative_carbs_refused(self):
        with pytest.raises(ValueError, match="carbs must be >= 0"):
            self.mod.coerce_treatment_row(
                {"eventType": "Meal Bolus", "carbs": -5, "date": 1705305600000}, row=0
            )

    def test_negative_insulin_refused(self):
        with pytest.raises(ValueError, match="insulin must be >= 0"):
            self.mod.coerce_treatment_row(
                {"eventType": "Correction Bolus", "insulin": -1, "date": 1705305600000}, row=0
            )

    def test_invalid_glucose_type_refused(self):
        with pytest.raises(ValueError, match="invalid glucoseType"):
            self.mod.coerce_treatment_row(
                {
                    "eventType": "BG Check",
                    "glucose": 90,
                    "glucoseType": "Toe",
                    "date": 1705305600000,
                },
                row=0,
            )

    def test_valid_glucose_type(self):
        rec = self.mod.coerce_treatment_row(
            {
                "eventType": "BG Check",
                "glucose": 90,
                "glucoseType": "Finger",
                "date": 1705305600000,
            },
            row=0,
        )
        assert rec["glucoseType"] == "Finger"

    def test_extra_scalar_passthrough(self):
        rec = self.mod.coerce_treatment_row(
            {"eventType": "Temp Basal", "date": 1705305600000, "percent": 50, "duration": 60},
            row=0,
        )
        assert rec["percent"] == 50 and rec["duration"] == 60

    def test_extra_non_scalar_refused(self):
        with pytest.raises(ValueError, match="unsupported extra field"):
            self.mod.coerce_treatment_row(
                {"eventType": "Note", "date": 1705305600000, "junk": {"a": 1}}, row=0
            )

    def test_notes_must_be_string(self):
        with pytest.raises(ValueError, match="notes must be a string"):
            self.mod.coerce_treatment_row(
                {"eventType": "Note", "notes": 5, "date": 1705305600000}, row=0
            )

    def test_entered_by_override(self):
        rec = self.mod.coerce_treatment_row(
            {"eventType": "Note", "enteredBy": "phone-app", "date": 1705305600000}, row=0
        )
        assert rec["enteredBy"] == "phone-app"

    def test_system_keys_are_not_passthrough(self):
        rec = self.mod.coerce_treatment_row(
            {"eventType": "Note", "date": 1705305600000, "sysTime": "x", "_id": "y"},
            row=0,
        )
        assert "sysTime" not in rec and "_id" not in rec


class TestImportUploads:
    def setup_method(self):
        from cli_anything.nightscout.core import import_data

        self.mod = import_data

    def _rows(self, n):
        return [
            {"sgv": 100 + i, "date": 1705305600000 + i * 300000, "device": "d"} for i in range(n)
        ]

    def test_chunking_and_payload_shape(self):
        rows = [
            self.mod.coerce_entry_row(r, row=i, device="d") for i, r in enumerate(self._rows(5))
        ]
        calls: list[list] = []

        def fake_post(path, *, data, **_):
            calls.append(data)
            return data

        with mock.patch.object(self.mod.backend, "post", fake_post):
            res = self.mod.import_entries(rows, conn={"server_url": "https://x"}, chunk_size=2)
        assert res["count"] == 5 and res["posted"] == 5
        assert [c["rows"] for c in res["chunks"]] == [2, 2, 1]
        assert len(calls) == 3
        # Every call must be a JSON array, not a single dict — the array form
        # is the whole point of the bulk import.
        assert all(isinstance(c, list) for c in calls)
        assert calls[0][0]["sgv"] == 100.0
        assert all(c["ok"] for c in res["chunks"])

    def test_failed_chunk_is_visible_and_does_not_stop_later_chunks(self):
        rows = [
            self.mod.coerce_entry_row(r, row=i, device="d") for i, r in enumerate(self._rows(4))
        ]
        attempted: list[int] = []

        def fake_post(path, *, data, **_):
            attempted.append(data[0]["date"])
            if data[0]["date"] == rows[1]["date"]:
                raise RuntimeError("server exploded")
            return data

        with mock.patch.object(self.mod.backend, "post", fake_post):
            res = self.mod.import_entries(rows, conn={"server_url": "https://x"}, chunk_size=1)
        assert len(attempted) == 4  # chunk 2 failed but chunk 3+ still ran
        assert res["posted"] == 3
        assert res["chunks"][1]["ok"] is False
        assert "server exploded" in res["chunks"][1]["error"]
        assert [c["ok"] for c in res["chunks"]] == [True, False, True, True]

    def test_treatments_upload_path(self):
        rows = [
            self.mod.coerce_treatment_row({"eventType": "Note", "date": 1705305600000 + i}, row=i)
            for i in range(3)
        ]
        calls: list[tuple] = []

        def fake_post(path, *, data, **_):
            calls.append((path, data))
            return data

        with mock.patch.object(self.mod.backend, "post", fake_post):
            res = self.mod.import_treatments(rows, conn={"server_url": "https://x"}, chunk_size=10)
        assert len(calls) == 1
        assert calls[0][0] == "/treatments.json"
        assert calls[0][1][0]["eventType"] == "Note"
        assert res["posted"] == 3

    def test_empty_records_post_nothing(self):
        def fake_post(path, **_):
            raise AssertionError("must not post")

        with mock.patch.object(self.mod.backend, "post", fake_post):
            res = self.mod.import_entries([], conn={"server_url": "https://x"})
        assert res == {"count": 0, "posted": 0, "chunks": []}

    def test_bad_chunk_size_raises(self):
        with pytest.raises(ValueError, match="chunk_size"):
            self.mod.import_entries(self._rows(1), conn={"server_url": "x"}, chunk_size=0)


class TestBulkImportCommands:
    """`entries import` / `treatments import` — CLI wiring (CliRunner)."""

    def _invoke(self, args, as_json=True):
        from click.testing import CliRunner

        from cli_anything.nightscout import nightscout_cli as mod

        runner = CliRunner()
        full_args = ["--url", "https://ns.example.com", "--api-secret", "testsecret12chars"]
        full_args += ["--json"] if as_json else []
        full_args += args
        return runner.invoke(mod.cli, full_args, standalone_mode=False, catch_exceptions=True)

    def _write(self, tmp_path, name, text):
        p = tmp_path / name
        p.write_text(text, encoding="utf-8")
        return str(p)

    def _patch_posts(self, capture):
        from cli_anything.nightscout.core import import_data as im

        def fake_post(path, *, data, **_):
            capture.append((path, data))
            return data

        return mock.patch.object(im.backend, "post", fake_post)

    def test_entries_preview_posts_nothing(self, tmp_path):
        f = self._write(tmp_path, "rows.json", '[{"sgv": 100, "date": 1705305600000}]')
        capture: list = []
        with self._patch_posts(capture):
            result = self._invoke(["entries", "import", "--file", f])
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["dry_run"] is True
        assert data["valid"] == 1 and data["chunks"] == 1
        assert data["rows_preview"][0]["type"] == "sgv"
        assert data["hint"] == "pass --apply to upload"
        assert capture == []  # preview must not touch the network

    def test_entries_apply_uploads_array(self, tmp_path):
        f = self._write(
            tmp_path,
            "rows.json",
            '[{"sgv": 100, "date": 1705305600000}, {"sgv": 110, "date": 1705305900000}]',
        )
        capture: list = []
        with self._patch_posts(capture):
            result = self._invoke(["entries", "import", "--file", f, "--apply"])
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["posted"] == 2 and data["count"] == 2
        assert capture and capture[0][0] == "/entries.json"
        assert isinstance(capture[0][1], list)

    def test_entries_invalid_rows_refused_without_skip(self, tmp_path):
        f = self._write(
            tmp_path, "rows.json", '[{"sgv": 100, "date": 1705305600000}, {"sgv": "x"}]'
        )
        capture: list = []
        with self._patch_posts(capture):
            result = self._invoke(["entries", "import", "--file", f, "--apply"])
        assert result.exit_code == 1
        assert "invalid row" in str(result.exception)
        assert capture == []

    def test_entries_skip_invalid_posts_valid_rows_only(self, tmp_path):
        f = self._write(
            tmp_path,
            "rows.ndjson",
            '{"sgv": 100, "date": 1705305600000}\n{"sgv": "bad", "date": 1705305900000}\n',
        )
        capture: list = []
        with self._patch_posts(capture):
            result = self._invoke(["entries", "import", "--file", f, "--apply", "--skip-invalid"])
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["posted"] == 1 and data["count"] == 1
        assert data["skipped"][0]["error"]

    def test_entries_stdin_and_csv(self):
        from click.testing import CliRunner

        from cli_anything.nightscout import nightscout_cli as mod

        capture: list = []
        runner = CliRunner()
        full_args = [
            "--url",
            "https://ns.example.com",
            "--api-secret",
            "testsecret12chars",
            "--json",
            "entries",
            "import",
            "--file",
            "-",
            "--format",
            "csv",
            "--apply",
        ]
        with self._patch_posts(capture):
            result = runner.invoke(
                mod.cli,
                full_args,
                input="sgv,dateString\n101,2024-01-15T08:00:00Z\n",
                standalone_mode=False,
                catch_exceptions=True,
            )
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["posted"] == 1
        assert capture[0][1][0]["sgv"] == 101.0

    def test_entries_dry_run_blocks_apply(self, tmp_path):
        f = self._write(tmp_path, "rows.json", '[{"sgv": 100, "date": 1705305600000}]')
        capture: list = []
        with self._patch_posts(capture):
            result = self._invoke(["--dry-run", "entries", "import", "--file", f, "--apply"])
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["dry_run"] is True
        assert "bulk" in data["would"]
        assert capture == []

    def test_missing_file_is_click_exception(self, tmp_path):
        result = self._invoke(
            ["entries", "import", "--file", str(tmp_path / "nope.json"), "--apply"]
        )
        assert result.exit_code == 1
        assert "cannot read" in str(result.exception)

    def test_malformed_file_is_click_exception(self, tmp_path):
        f = self._write(tmp_path, "bad.json", "{not json")
        result = self._invoke(["entries", "import", "--file", f])
        assert result.exit_code == 1
        assert "invalid JSON" in str(result.exception)

    def test_treatments_preview_and_apply(self, tmp_path):
        f = self._write(
            tmp_path,
            "tx.ndjson",
            '{"eventType": "Meal Bolus", "carbs": 30, "timestamp": "2024-01-15T12:00:00Z"}\n'
            '{"eventType": "Note", "timestamp": "2024-01-15T13:00:00Z"}',
        )
        capture: list = []
        with self._patch_posts(capture):
            preview = self._invoke(["treatments", "import", "--file", f])
            assert preview.exit_code == 0, preview.exception
            pdata = json.loads(preview.output)
            assert pdata["valid"] == 2 and pdata["dry_run"] is True
            assert capture == []
            applied = self._invoke(
                ["treatments", "import", "--file", f, "--apply", "--entered-by", "agent"]
            )
        assert applied.exit_code == 0, applied.exception
        data = json.loads(applied.output)
        assert data["posted"] == 2
        sent = capture[0][1]
        assert sent[0]["created_at"] == "2024-01-15T12:00:00.000Z"
        assert sent[1]["enteredBy"] == "agent"

    def test_treatments_unknown_event_type_warns(self, tmp_path):
        f = self._write(
            tmp_path,
            "tx.json",
            '[{"eventType": "Dinner Time", "timestamp": "2024-01-15T12:00:00Z"}]',
        )
        capture: list = []
        with self._patch_posts(capture):
            result = self._invoke(["treatments", "import", "--file", f, "--apply"])
        assert result.exit_code == 0, result.exception
        assert "Dinner Time" in result.stderr or "Dinner Time" in result.output

    def test_treatments_invalid_default_refused(self, tmp_path):
        f = self._write(tmp_path, "tx.json", '[{"carbs": 30, "timestamp": "2024-01-15T12:00:00Z"}]')
        result = self._invoke(["treatments", "import", "--file", f, "--apply"])
        assert result.exit_code == 1
        assert "eventType" in str(result.exception)


# ─── profile store export / import (v2.17.0) ───────────────────────────────


class TestProfileExport:
    """`profile.export_records` — read-only envelope dump."""

    def setup_method(self):
        from cli_anything.nightscout.core import profile as pm

        self.mod = pm

    def _seed(self, records):
        return mock.patch.object(
            self.mod,
            "list_profiles",
            lambda *, conn: records,
        )

    def _store_record(self, name="Default"):
        return {
            "_id": "abc" * 8,
            "defaultProfile": name,
            "startDate": "2025-04-01T00:00:00.000Z",
            "store": {
                name: {
                    "basal": [{"time": "00:00", "value": 0.8}],
                    "carbratio": [{"time": "00:00", "value": 10}],
                    "sens": [{"time": "00:00", "value": 50}],
                    "timezone": "UTC",
                }
            },
        }

    def test_envelope_shape_and_count(self, isolated_home):
        recs = [self._store_record(), self._store_record("Weekday")]
        with self._seed(recs):
            env = self.mod.export_records(conn={"server_url": "https://x"})
        assert env["kind"] == self.mod.EXPORT_KIND
        assert env["count"] == 2
        assert env["records"] == recs
        assert env["exported_at"].endswith("Z")
        assert "T" in env["exported_at"]
        assert env["version"] == "2.22.0"

    def test_export_is_read_only(self, isolated_home):
        posted = []
        with mock.patch.object(self.mod.backend, "post", lambda *a, **k: posted.append(a)):
            with self._seed([self._store_record()]):
                self.mod.export_records(conn={"server_url": "https://x"})
        assert posted == []  # export must never touch the network

    def test_empty_server_exports_empty_envelope(self, isolated_home):
        with self._seed([]):
            env = self.mod.export_records(conn={"server_url": "https://x"})
        assert env["count"] == 0 and env["records"] == []


class TestCoerceProfileRecord:
    """`profile.coerce_profile_record` — per-record validation rules."""

    def setup_method(self):
        from cli_anything.nightscout.core import profile as pm

        self.mod = pm

    @staticmethod
    def _record():
        return {
            "_id": "0123456789abcdef01234567",
            "defaultProfile": "Default",
            "startDate": "2025-04-01T00:00:00.000Z",
            "store": {
                "Default": {
                    "basal": [{"time": "00:00", "value": 0.8}],
                    "timezone": "UTC",
                }
            },
        }

    def test_valid_record_round_trips_without_id(self):
        rec = self.mod.coerce_profile_record(self._record(), row=0)
        assert rec["defaultProfile"] == "Default"
        assert "_id" not in rec  # append-only: never carry a source _id
        assert rec["startDate"] == "2025-04-01T00:00:00.000Z"

    def test_missing_default_profile_refused(self):
        raw = self._record()
        del raw["defaultProfile"]
        with pytest.raises(ValueError, match="missing defaultProfile"):
            self.mod.coerce_profile_record(raw, row=3)

    def test_default_profile_missing_from_store_refused(self):
        raw = self._record()
        raw["defaultProfile"] = "Weekend"
        with pytest.raises(ValueError, match="not a store key"):
            self.mod.coerce_profile_record(raw, row=1)

    def test_empty_store_refused(self):
        raw = self._record()
        raw["store"] = {}
        with pytest.raises(ValueError, match="non-empty object"):
            self.mod.coerce_profile_record(raw, row=2)

    def test_store_body_must_be_object(self):
        raw = self._record()
        raw["store"] = {"Default": "not-a-body"}
        with pytest.raises(ValueError, match="body must be an object"):
            self.mod.coerce_profile_record(raw, row=0)

    def test_body_without_basal_refused(self):
        raw = self._record()
        raw["store"]["Default"] = {"sens": [{"time": "00:00", "value": 50}]}
        with pytest.raises(ValueError, match="no usable basal schedule"):
            self.mod.coerce_profile_record(raw, row=0)

    def test_basal_slot_without_anchor_refused(self):
        raw = self._record()
        raw["store"]["Default"]["basal"] = [{"value": 0.8}]
        with pytest.raises(ValueError, match="no time/timeAsSeconds"):
            self.mod.coerce_profile_record(raw, row=0)

    def test_basal_slot_non_numeric_rate_refused(self):
        raw = self._record()
        raw["store"]["Default"]["basal"] = [{"time": "00:00", "value": "high"}]
        with pytest.raises(ValueError, match="rate must be a number"):
            self.mod.coerce_profile_record(raw, row=0)

    def test_basal_slot_negative_rate_refused(self):
        raw = self._record()
        raw["store"]["Default"]["basal"] = [{"time": "00:00", "rate": -1}]
        with pytest.raises(ValueError, match="rate must be >= 0"):
            self.mod.coerce_profile_record(raw, row=0)

    def test_rate_alias_and_string_number_accepted(self):
        raw = self._record()
        raw["store"]["Default"]["basal"] = [{"time": "00:00", "rate": "0.75"}]
        rec = self.mod.coerce_profile_record(raw, row=0)
        assert rec["store"]["Default"]["basal"][0]["rate"] == "0.75"  # kept as-is

    def test_missing_start_date_stamped_with_now(self):
        raw = self._record()
        del raw["startDate"]
        rec = self.mod.coerce_profile_record(raw, row=0)
        assert rec["startDate"].endswith("Z")

    def test_start_date_epoch_ms_normalized_to_iso(self):
        raw = self._record()
        raw["startDate"] = 1743465600000  # 2025-04-01T00:00:00Z
        rec = self.mod.coerce_profile_record(raw, row=0)
        assert rec["startDate"] == "2025-04-01T00:00:00.000Z"

    def test_non_scalar_extra_field_refused(self):
        raw = self._record()
        raw["carbratio"] = {"oops": 1}
        with pytest.raises(ValueError, match="unexpected object value"):
            self.mod.coerce_profile_record(raw, row=0)

    def test_entered_by_stamped_when_missing(self):
        rec = self.mod.coerce_profile_record(self._record(), row=0, entered_by="migration-bridge")
        assert rec["enteredBy"] == "migration-bridge"

    def test_existing_entered_by_not_overridden(self):
        raw = self._record()
        raw["enteredBy"] = "someone"
        rec = self.mod.coerce_profile_record(raw, row=0, entered_by="bridge")
        assert rec["enteredBy"] == "someone"

    def test_non_dict_row_refused(self):
        with pytest.raises(ValueError, match="expected a JSON object"):
            self.mod.coerce_profile_record([1, 2], row=5)  # type: ignore[arg-type]


class TestProfileImportUploads:
    """`profile.import_records` — chunked array POST wiring."""

    def setup_method(self):
        from cli_anything.nightscout.core import profile as pm

        self.mod = pm

    def test_posted_as_json_arrays_per_chunk(self):
        recs = [self.mod.coerce_profile_record({**TestCoerceProfileRecord._record()}, row=0)]
        recs[0]["store"]["Default"] = {k: v for k, v in recs[0]["store"]["Default"].items()}
        calls: list = []

        def fake_post(path, *, data, **_):
            calls.append((path, data))
            return data

        with mock.patch.object(self.mod.backend, "post", fake_post):
            res = self.mod.import_records(recs, conn={"server_url": "https://x"})
        assert res["count"] == 1 and res["posted"] == 1
        assert calls == [("/profile.json", [recs[0]])]
        assert res["chunks"][0]["ok"] is True

    def test_failed_chunk_reported_not_silent(self):
        rec = TestCoerceProfileRecord._record()

        def fake_post(path, *, data, **_):
            raise RuntimeError("server said no")

        with mock.patch.object(self.mod.backend, "post", fake_post):
            res = self.mod.import_records([rec], conn={"server_url": "https://x"})
        assert res["posted"] == 0
        assert res["chunks"][0]["ok"] is False
        assert "server said no" in res["chunks"][0]["error"]

    def test_empty_records_refused(self):
        with pytest.raises(ValueError, match="no profile records"):
            self.mod.import_records([], conn={"server_url": "https://x"})

    def test_bad_chunk_size_refused(self):
        rec = TestCoerceProfileRecord._record()
        with pytest.raises(ValueError, match="chunk_size must be >= 1"):
            self.mod.import_records([rec], conn={"server_url": "https://x"}, chunk_size=0)


class TestProfileImportCommands:
    """`profile export` / `profile import` — CLI wiring (CliRunner)."""

    def _invoke(self, args, as_json=True):
        from click.testing import CliRunner

        from cli_anything.nightscout import nightscout_cli as mod

        runner = CliRunner()
        full_args = ["--url", "https://ns.example.com", "--api-secret", "testsecret12chars"]
        full_args += ["--json"] if as_json else []
        full_args += args
        return runner.invoke(mod.cli, full_args, standalone_mode=False, catch_exceptions=True)

    def _seed_profile(self):
        from cli_anything.nightscout.core import profile as pm

        data = [
            {
                "_id": "0123456789abcdef01234567",
                "defaultProfile": "Default",
                "startDate": "2025-04-01T00:00:00.000Z",
                "store": {
                    "Default": {
                        "basal": [{"time": "00:00", "value": 0.8}],
                        "timezone": "UTC",
                    }
                },
            }
        ]
        return mock.patch.object(pm, "list_profiles", lambda *, conn: data)

    def _patch_posts(self, capture):
        from cli_anything.nightscout.core import profile as pm

        def fake_post(path, *, data, **_):
            capture.append((path, data))
            return data

        return mock.patch.object(pm.backend, "post", fake_post)

    def test_export_writes_file_and_summary(self, tmp_path):
        out = tmp_path / "profiles.json"
        with self._seed_profile():
            result = self._invoke(["profile", "export", "--file", str(out)])
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["count"] == 1
        assert data["exported"] == str(out)
        env = json.loads(out.read_text())
        assert env["kind"].endswith("profile export")
        assert env["records"][0]["defaultProfile"] == "Default"

    def test_export_to_stdout_prints_envelope(self):
        with self._seed_profile():
            result = self._invoke(["profile", "export", "--file", "-"])
        assert result.exit_code == 0, result.exception
        env = json.loads(result.output)
        assert env["count"] == 1

    def test_export_empty_server_refused(self):
        with mock.patch.object(
            __import__("cli_anything.nightscout.core.profile", fromlist=["x"]),
            "list_profiles",
            lambda *, conn: [],
        ):
            result = self._invoke(["profile", "export", "--file", "-"])
        assert result.exit_code == 1
        assert "no profile records" in str(result.exception)

    def test_import_preview_posts_nothing(self, tmp_path):
        f = tmp_path / "p.json"
        f.write_text(
            json.dumps(
                {
                    "defaultProfile": "Default",
                    "store": {"Default": {"basal": [{"time": "00:00", "value": 0.9}]}},
                }
            )
        )
        capture: list = []
        with self._patch_posts(capture):
            result = self._invoke(["profile", "import", "--file", str(f)])
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["dry_run"] is True and data["valid"] == 1
        assert data["rows_preview"][0]["default"] == "Default"
        assert data["hint"] == "pass --apply to upload"
        assert capture == []

    def test_import_apply_posts_canonical_record(self, tmp_path):
        f = tmp_path / "p.json"
        f.write_text(json.dumps(TestCoerceProfileRecord._record()))
        capture: list = []
        with self._patch_posts(capture):
            result = self._invoke(["profile", "import", "--file", str(f), "--apply"])
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["posted"] == 1 and data["count"] == 1
        sent = capture[0][1]
        assert isinstance(sent, list)  # array POST, the bulk form
        assert sent[0]["defaultProfile"] == "Default"
        assert "_id" not in sent[0]
        assert sent[0]["enteredBy"] == "cli-anything-nightscout"

    def test_import_refuses_bad_record_with_row_index(self, tmp_path):
        f = tmp_path / "p.json"
        f.write_text(
            json.dumps(
                [
                    {
                        "defaultProfile": "Default",
                        "store": {"Default": {"basal": [{"time": "00:00", "value": 1}]}},
                    },
                    {"store": {"X": {"basal": [{"time": "00:00", "value": 1}]}}},
                ]
            )
        )
        capture: list = []
        with self._patch_posts(capture):
            result = self._invoke(["profile", "import", "--file", str(f), "--apply"])
        assert result.exit_code == 1
        assert "missing defaultProfile" in str(result.exception)
        assert capture == []

    def test_import_skip_invalid_uploads_valid_rows(self, tmp_path):
        f = tmp_path / "p.json"
        f.write_text(
            json.dumps(
                [
                    {
                        "defaultProfile": "Default",
                        "store": {"Default": {"basal": [{"time": "00:00", "value": 1}]}},
                    },
                    {"defaultProfile": "Bad", "store": {}},
                ]
            )
        )
        capture: list = []
        with self._patch_posts(capture):
            result = self._invoke(
                ["profile", "import", "--file", str(f), "--apply", "--skip-invalid"]
            )
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["posted"] == 1 and len(data["skipped"]) == 1

    def test_import_accepts_export_envelope_round_trip(self, tmp_path):
        f = tmp_path / "p.json"
        env = {
            "kind": "cli-anything-nightscout profile export",
            "version": "2.22.0",
            "exported_at": "2026-11-07T00:00:00.000Z",
            "count": 1,
            "records": [TestCoerceProfileRecord._record()],
        }
        f.write_text(json.dumps(env))
        capture: list = []
        with self._patch_posts(capture):
            result = self._invoke(["profile", "import", "--file", str(f), "--apply"])
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["parsed"] == 1 and data["posted"] == 1

    def test_import_refuses_foreign_envelope_kind(self, tmp_path):
        f = tmp_path / "p.json"
        f.write_text(json.dumps({"kind": "some-other-tool export", "records": []}))
        result = self._invoke(["profile", "import", "--file", str(f)])
        assert result.exit_code == 1
        assert "unrecognized envelope kind" in str(result.exception)

    def test_import_single_record_object_accepted(self, tmp_path):
        f = tmp_path / "p.json"
        f.write_text(
            json.dumps(TestCoerceProfileRecord._record())  # a bare record, not an array
        )
        capture: list = []
        with self._patch_posts(capture):
            result = self._invoke(["profile", "import", "--file", str(f), "--apply"])
        assert result.exit_code == 0, result.exception
        assert json.loads(result.output)["count"] == 1

    def test_import_ndjson_accepted(self, tmp_path):
        f = tmp_path / "p.json"
        r = TestCoerceProfileRecord._record()
        f.write_text(json.dumps(r) + "\n" + json.dumps(r) + "\n")
        capture: list = []
        with self._patch_posts(capture):
            result = self._invoke(["profile", "import", "--file", str(f), "--apply"])
        assert result.exit_code == 0, result.exception
        assert json.loads(result.output)["count"] == 2

    def test_import_csv_refused_with_export_hint(self, tmp_path):
        f = tmp_path / "p.csv"
        f.write_text("defaultProfile,store\nDefault,x\n")
        result = self._invoke(["profile", "import", "--file", str(f)])
        assert result.exit_code == 1
        assert "no CSV" in str(result.exception) and "profile export" in str(result.exception)

    def test_import_global_dry_run_network_safe(self, tmp_path):
        f = tmp_path / "p.json"
        f.write_text(json.dumps(TestCoerceProfileRecord._record()))
        capture: list = []
        with self._patch_posts(capture):
            result = self._invoke(["--dry-run", "profile", "import", "--file", str(f), "--apply"])
        assert result.exit_code == 0, result.exception
        assert capture == []  # global --dry-run must never send anything


# ─── report.compare_windows (v2.18.0 window comparison) ────────────────────


class TestCompareWindows:
    """`report.compare_windows` — baseline vs current head-to-head report."""

    def setup_method(self):
        from cli_anything.nightscout.core import report

        self.report = report

    def _entries(self, values, day_iso="2025-05-01"):
        return [
            {
                "type": "sgv",
                "sgv": v,
                "dateString": f"{day_iso}T00:0{i}:00.000Z",
            }
            for i, v in enumerate(values)
        ]

    def test_deltas_are_current_minus_baseline(self):
        base = self._entries([100, 100, 100])
        cur = self._entries([120, 120, 120], day_iso="2025-05-08")
        r = self.report.compare_windows(base, cur)
        assert r["found"] is True
        assert r["baseline"]["glucose"]["mean_mgdl"] == 100.0
        assert r["current"]["glucose"]["mean_mgdl"] == 120.0
        assert r["deltas"]["mean_mgdl"] == 20.0
        assert r["deltas"]["mean_pct_change"] == 20.0
        # GMI moves with the mean: 6.18 - 5.70
        assert r["deltas"]["gmi_pct"] == round(6.18 - 5.7, 4)

    def test_band_split_deltas_in_percentage_points(self):
        base = self._entries([100, 100, 200, 60])
        cur = self._entries([100, 100, 100, 110], day_iso="2025-05-08")
        r = self.report.compare_windows(base, cur)
        # baseline TIR = 2/4, current TIR = 4/4
        assert r["baseline"]["glucose"]["tir_pct"] == 50.0
        assert r["current"]["glucose"]["tir_pct"] == 100.0
        assert r["deltas"]["tir_pct"] == 50.0
        # TAR drops 25 → 0
        assert r["deltas"]["tar_pct"] == -25.0

    def test_found_false_when_baseline_window_is_empty(self):
        cur = self._entries([100, 110], day_iso="2025-05-08")
        r = self.report.compare_windows([], cur)
        assert r["found"] is False
        assert r["baseline"]["found"] is False
        assert r["current"]["found"] is True
        assert r["deltas"]["mean_mgdl"] is None
        assert r["deltas"]["gmi_pct"] is None

    def test_found_false_when_both_windows_are_empty(self):
        r = self.report.compare_windows([], [])
        assert r["found"] is False
        assert r["baseline"]["found"] is False
        assert r["current"]["found"] is False
        # the band split must still be a well-formed zero result
        assert r["baseline"]["glucose"]["tir_pct"] == 0.0
        # readings delta of two zeros is 0, never a crash
        assert r["deltas"]["readings"] == 0

    def test_custom_thresholds_apply_to_both_windows(self):
        base = self._entries([100, 100])
        cur = self._entries([100, 100], day_iso="2025-05-08")
        r = self.report.compare_windows(base, cur, low=90, high=110)
        assert r["baseline"]["thresholds"]["low"] == 90.0
        assert r["current"]["thresholds"]["high"] == 110.0
        assert r["baseline"]["thresholds"] == r["current"]["thresholds"]

    def test_mmol_display_adds_mmol_twins(self):
        # Server sgv is always mg/dL — pass input_units explicitly, as the
        # CLI does (units is display only).
        base = self._entries([100, 140])
        cur = self._entries([110, 150], day_iso="2025-05-08")
        r = self.report.compare_windows(base, cur, units="mmol", input_units="mg/dl")
        bgl = r["baseline"]["glucose"]
        assert bgl["mean_mgdl"] == 120.0
        assert bgl["mean_mmol"] == round(120.0 / 18.018, 2)
        assert r["deltas"]["mean_mmol"] == round(130.0 / 18.018 - 120.0 / 18.018, 2)
        # mg/dl fields are always present alongside
        assert r["deltas"]["mean_mgdl"] == 10.0

    def test_treatment_totals_and_deltas(self):
        base_tx = [
            {
                "eventType": "Meal Bolus",
                "insulin": 5.0,
                "carbs": 60,
                "created_at": "2025-05-01T10:00:00.000Z",
            },
            {"eventType": "Temp Basal", "insulin": 99, "created_at": "2025-05-01T11:00:00.000Z"},
        ]
        cur_tx = [
            {
                "eventType": "Correction Bolus",
                "insulin": 2.0,
                "created_at": "2025-05-08T10:00:00.000Z",
            },
        ]
        base = self._entries([100, 110])
        cur = self._entries([105, 115], day_iso="2025-05-08")
        r = self.report.compare_windows(
            base,
            cur,
            baseline_treatments=base_tx,
            current_treatments=cur_tx,
        )
        assert r["baseline"]["treatments"]["totals"]["insulin_units"] == 5.0
        assert r["baseline"]["treatments"]["totals"]["carbs_g"] == 60.0
        # Temp Basal is a rate, not a dose: the 99 U must NOT be counted
        assert r["deltas"]["insulin_units"] == -3.0
        assert r["deltas"]["carbs_g"] == -60.0
        assert r["baseline"]["treatments"]["includes_basal"] is False

    def test_treatments_may_be_omitted(self):
        base = self._entries([100])
        cur = self._entries([110], day_iso="2025-05-08")
        r = self.report.compare_windows(base, cur)
        assert "treatments" not in r["baseline"]
        assert "treatments" not in r["current"]
        assert "insulin_units" not in r["deltas"]

    def test_non_sgv_entries_are_filtered(self):
        base = [{"type": "mbg", "mbg": 100, "dateString": "2025-05-01T00:00:00.000Z"}]
        cur = self._entries([120], day_iso="2025-05-08")
        r = self.report.compare_windows(base, cur)
        # mbg entries are NOT counted: a window of only meter calibrations is
        # a dataless CGM window, never a found one.
        assert r["baseline"]["glucose"]["total_readings"] == 0
        assert r["baseline"]["glucose"]["count"] == 0
        assert r["baseline"]["found"] is False

    def test_labels_carry_through(self):
        base = self._entries([100])
        cur = self._entries([110], day_iso="2025-05-08")
        r = self.report.compare_windows(
            base, cur, label_baseline="last week", label_current="this week"
        )
        assert r["baseline"]["label"] == "last week"
        assert r["current"]["label"] == "this week"

    def test_units_field_reports_display_units(self):
        base = self._entries([100])
        cur = self._entries([110], day_iso="2025-05-08")
        assert self.report.compare_windows(base, cur)["units"] == "mg/dl"
        assert self.report.compare_windows(base, cur, units="mmol/l")["units"] == "mmol/l"

    def test_pct_change_defined_even_for_tiny_baseline_mean(self):
        base = self._entries([0.5])
        cur = self._entries([110], day_iso="2025-05-08")
        r = self.report.compare_windows(base, cur)
        # baseline mean > 0 → pct change is defined, and it is huge.
        assert r["found"] is True
        assert r["deltas"]["mean_pct_change"] == round((110.0 - 0.5) / 0.5 * 100, 2)


# ─── export_data (v2.20.0 history export) ──────────────────────────────────


class TestExportData:
    """Unit tests for the v2.20.0 bulk history exporter (entries/treatments)."""

    def setup_method(self):
        from cli_anything.nightscout.core import export_data as export_mod

        self.export_mod = export_mod

    @staticmethod
    def _entries(n, *, step_minutes=5, base=None):
        from datetime import datetime as dt, timedelta, timezone

        b = base or dt(2025, 1, 1, tzinfo=timezone.utc)
        recs = []
        for i in range(n):
            ts = b + timedelta(minutes=step_minutes * i)
            ms = int(ts.timestamp() * 1000)
            recs.append(
                {
                    "_id": f"objid{i:03d}" + "0" * 18,
                    "type": "sgv",
                    "sgv": 100 + i,
                    "date": ms,
                    "dateString": ts.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                    "device": "unit-test",
                    "direction": "Flat",
                }
            )
        return recs

    @staticmethod
    def _treatments(n, *, base=None):
        from datetime import datetime as dt, timedelta, timezone

        b = base or dt(2025, 1, 1, tzinfo=timezone.utc)
        recs = []
        for i in range(n):
            ts = b + timedelta(minutes=15 * i)
            recs.append(
                {
                    "_id": f"tx{i:03d}" + "0" * 19,
                    "eventType": "Meal Bolus" if i % 2 else "Correction Bolus",
                    "created_at": ts.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                    "carbs": 30 if i % 2 else None,
                    "insulin": 2.5 + 0.1 * i,
                    "enteredBy": "unit-test",
                }
            )
        return recs

    class _NewestFirstFake:
        """A newest-first v1 list endpoint honoring count + date cursors.

        Filters on whichever cursor field is in play (dateString for
        entries, created_at for treatments) plus optional extra find keys.
        """

        def __init__(self, records, *, ignore_cursor=False, ts_key="date"):
            self.records = list(records)
            self.ignore_cursor = ignore_cursor
            self.ts_key = ts_key
            self.requests: list[dict] = []

        def __call__(self, conn, path, params):
            self.requests.append(dict(params))
            if self.ts_key == "date":
                items = sorted(self.records, key=lambda r: r["date"], reverse=True)
                date_field = "dateString"
            else:
                items = sorted(self.records, key=lambda r: r["created_at"], reverse=True)
                date_field = "created_at"
            gte = params.get(f"find[{date_field}][$gte]")
            lte = params.get(f"find[{date_field}][$lte]")
            ftype = params.get("find[type]")
            etype = params.get("find[eventType]")
            floor_ms = params.get("find[date][$gte]")
            lt = None
            for key in params:
                if key.endswith("][$lt]"):
                    lt = params[key]
            if gte:
                items = [r for r in items if str(r[date_field]) >= gte]
            if lte:
                items = [r for r in items if str(r[date_field]) <= lte]
            if floor_ms:
                items = [r for r in items if float(r.get("date", 0)) >= float(floor_ms)]
            if ftype:
                items = [r for r in items if r.get("type") == ftype]
            if etype:
                items = [r for r in items if r.get("eventType") == etype]
            if lt and not self.ignore_cursor:
                items = [r for r in items if str(r[date_field]) < lt]
            items = items[: int(params.get("count", 10))]
            return items

    CONN = {"server_url": "http://unit-test", "api_secret": "s", "api_token": ""}

    # -- fetch_all paging --------------------------------------------------

    def test_fetch_all_walks_backwards_and_returns_ascending(self, monkeypatch):
        recs = self._entries(7)
        fake = self._NewestFirstFake(recs)
        monkeypatch.setattr(self.export_mod, "_fetch_page", fake)
        res = self.export_mod.fetch_all(
            self.CONN,
            path="/entries.json",
            ts_getter=self.export_mod._entry_ts,
            cursor_field="dateString",
            page_size=3,
            max_records=None,
        )
        assert res["fetched"] == 7
        assert res["pages"] == 3
        assert res["truncated"] is False
        # oldest-first ordering
        stamps = [r["date"] for r in res["records"]]
        assert stamps == sorted(stamps)
        # cursors advanced: every page after the first carries an $lt cursor
        assert "find[dateString][$lt]" not in fake.requests[0]
        assert fake.requests[1]["find[dateString][$lt]"] == "2025-01-01T00:20:00.000Z"

    def test_fetch_all_dedupes_when_cursor_is_ignored(self, monkeypatch):
        """A server that ignores $lt must not loop forever or duplicate rows."""
        recs = self._entries(5)
        fake = self._NewestFirstFake(recs, ignore_cursor=True)
        monkeypatch.setattr(self.export_mod, "_fetch_page", fake)
        res = self.export_mod.fetch_all(
            self.CONN,
            path="/entries.json",
            ts_getter=self.export_mod._entry_ts,
            cursor_field="dateString",
            page_size=2,
            max_records=None,
        )
        assert res["fetched"] == 2  # first page only, deduped afterwards
        assert res["pages"] == 2

    def test_fetch_all_marks_truncated_when_cap_cuts_a_page(self, monkeypatch):
        recs = self._entries(8)
        fake = self._NewestFirstFake(recs)
        monkeypatch.setattr(self.export_mod, "_fetch_page", fake)
        res = self.export_mod.fetch_all(
            self.CONN,
            path="/entries.json",
            ts_getter=self.export_mod._entry_ts,
            cursor_field="dateString",
            page_size=3,
            max_records=5,
        )
        assert res["fetched"] == 5
        assert res["truncated"] is True

    def test_fetch_all_probe_clears_false_truncation_at_boundary(self, monkeypatch):
        """Cap == store size and the page ends exactly there: NOT truncated."""
        recs = self._entries(6)
        fake = self._NewestFirstFake(recs)
        monkeypatch.setattr(self.export_mod, "_fetch_page", fake)
        res = self.export_mod.fetch_all(
            self.CONN,
            path="/entries.json",
            ts_getter=self.export_mod._entry_ts,
            cursor_field="dateString",
            page_size=3,
            max_records=6,
        )
        assert res["fetched"] == 6
        assert res["truncated"] is False

    def test_fetch_all_probe_confirms_truncation_at_boundary(self, monkeypatch):
        """Cap lands on a page boundary but more records remain → truncated."""
        recs = self._entries(8)
        fake = self._NewestFirstFake(recs)
        monkeypatch.setattr(self.export_mod, "_fetch_page", fake)
        res = self.export_mod.fetch_all(
            self.CONN,
            path="/entries.json",
            ts_getter=self.export_mod._entry_ts,
            cursor_field="dateString",
            page_size=4,
            max_records=4,
        )
        assert res["fetched"] == 4
        assert res["truncated"] is True

    def test_fetch_all_stops_on_short_first_page(self, monkeypatch):
        recs = self._entries(2)
        fake = self._NewestFirstFake(recs)
        monkeypatch.setattr(self.export_mod, "_fetch_page", fake)
        res = self.export_mod.fetch_all(
            self.CONN,
            path="/entries.json",
            ts_getter=self.export_mod._entry_ts,
            cursor_field="dateString",
            page_size=10,
            max_records=None,
        )
        assert res["fetched"] == 2
        assert res["pages"] == 1
        assert res["truncated"] is False

    def test_fetch_all_validates_page_size_and_cap(self):
        for kwargs in ({"page_size": 0}, {"max_records": 0}):
            with pytest.raises(ValueError):
                self.export_mod.fetch_all(
                    self.CONN,
                    path="/entries.json",
                    ts_getter=self.export_mod._entry_ts,
                    cursor_field="dateString",
                    **kwargs,
                )

    # -- envelopes ---------------------------------------------------------

    def test_export_entries_envelope_shape_and_undated_floor(self, monkeypatch):
        from datetime import datetime as dt, timedelta, timezone

        # Records NEAR now so the undated floor (computed from the cap at
        # 5-minute cadence, 2x headroom) actually covers them.
        recs = self._entries(
            4,
            base=dt.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=10),
        )
        fake = self._NewestFirstFake(recs)
        monkeypatch.setattr(self.export_mod, "_fetch_page", fake)
        env = self.export_mod.export_entries(self.CONN, page_size=3, max_records=50)
        assert env["kind"] == self.export_mod.ENTRY_EXPORT_KIND
        assert env["count"] == 4
        assert env["pages"] == 2  # 3 + 1 with the short-page stop
        assert env["truncated"] is False
        assert env["records"][0]["_id"] == recs[0]["_id"]
        assert env["exported_at"].endswith("Z")
        assert isinstance(env["version"], str)
        # undated export: a floor was computed and echoed honestly
        assert "undated_floor" in env["filters"]
        assert "find[date][$gte]" in fake.requests[0]

    def test_export_entries_explicit_window_skips_floor_and_echoes_filters(self, monkeypatch):
        recs = self._entries(4)
        fake = self._NewestFirstFake(recs)
        monkeypatch.setattr(self.export_mod, "_fetch_page", fake)
        env = self.export_mod.export_entries(
            self.CONN,
            page_size=2,
            max_records=50,
            type_="sgv",
            date_gte="2025-01-01T00:00:00.000Z",
            date_lte="2025-01-01T00:30:00.000Z",
        )
        assert env["filters"] == {
            "type": "sgv",
            "from": "2025-01-01T00:00:00.000Z",
            "to": "2025-01-01T00:30:00.000Z",
            "find": None,
        }
        assert "undated_floor" not in env["filters"]
        assert "find[date][$gte]" not in fake.requests[0]

    def test_export_entries_refuses_bad_type(self):
        with pytest.raises(ValueError):
            self.export_mod.export_entries(self.CONN, type_="bogus")

    def test_export_entries_refuses_non_string_bound(self):
        with pytest.raises(ValueError):
            self.export_mod.export_entries(self.CONN, date_gte=12345)

    def test_export_treatments_envelope_and_event_filter(self, monkeypatch):
        recs = self._treatments(6)
        fake = self._NewestFirstFake(recs, ts_key="created_at")
        monkeypatch.setattr(self.export_mod, "_fetch_page", fake)
        env = self.export_mod.export_treatments(
            self.CONN, page_size=4, max_records=100, event_type="Meal Bolus"
        )
        assert env["kind"] == self.export_mod.TREATMENT_EXPORT_KIND
        assert env["count"] == 3  # the even-indexed eventType filter matched
        assert env["filters"]["event_type"] == "Meal Bolus"
        assert all(r["eventType"] == "Meal Bolus" for r in env["records"])
        # treatments carry no undated floor (no 4-day window server-side)
        assert "undated_floor" not in env["filters"]

    # -- serialization round-trips ----------------------------------------

    def test_to_ndjson_round_trips_through_import(self):
        import cli_anything.nightscout.core.import_data as import_mod

        recs = self._entries(3)
        text = self.export_mod.to_ndjson(recs)
        rows = import_mod.parse_records(text, fmt="ndjson")
        assert rows == recs

    def test_to_ndjson_refuses_non_dict(self):
        with pytest.raises(TypeError):
            self.export_mod.to_ndjson([{"ok": 1}, 42])

    def test_to_csv_entries_round_trips_through_coerce(self):
        import cli_anything.nightscout.core.import_data as import_mod

        recs = self._entries(4)
        # make row types heterogeneous to exercise the sgv/mbg columns
        recs[2]["type"] = "mbg"
        recs[2]["mbg"] = recs[2].pop("sgv")
        text = self.export_mod.to_csv(recs, kind="entries")
        rows = import_mod.parse_records(text, fmt="csv")
        assert len(rows) == 4
        for i, raw in enumerate(rows):
            rec = import_mod.coerce_entry_row(raw, row=i, device="reimport")
            assert rec["type"] == recs[i]["type"]
            assert float(rec["date"]) == float(recs[i]["date"])

    def test_to_csv_treatments_extra_scalars_and_dropped_nonscalar(self):
        import cli_anything.nightscout.core.import_data as import_mod

        recs = self._treatments(2)
        recs[0]["absorptionTime"] = 180  # extra scalar → extra CSV column
        recs[1]["store"] = {"Default": {}}  # container → dropped, but named
        text = self.export_mod.to_csv(recs, kind="treatments")
        rows = import_mod.parse_records(text, fmt="csv")
        assert rows[0]["absorptionTime"] == "180"
        assert rows[0].get("dropped_nonscalar_columns") in (None, "")
        assert rows[1]["dropped_nonscalar_columns"] == "store"
        # dropped columns carry no silent loss: the name is in the cell
        canonic = import_mod.coerce_treatment_row(rows[0], row=0)
        assert canonic["eventType"] == "Correction Bolus"
        # CSV values re-enter as strings — the passthrough keeps them verbatim
        assert canonic["absorptionTime"] == "180"

    def test_to_csv_refuses_bad_kind(self):
        with pytest.raises(ValueError):
            self.export_mod.to_csv([], kind="profiles")

    def test_parse_records_unwraps_export_envelopes(self):
        import cli_anything.nightscout.core.import_data as import_mod

        recs = self._entries(3)
        env = {
            "kind": self.export_mod.ENTRY_EXPORT_KIND,
            "version": "2.22.0",
            "count": 3,
            "records": recs,
        }
        import json

        assert import_mod.parse_records(json.dumps(env), fmt="json") == recs
        assert import_mod.parse_records(json.dumps(env)) == recs  # auto too
        tx_env = dict(env, kind=self.export_mod.TREATMENT_EXPORT_KIND)
        assert import_mod.parse_records(json.dumps(tx_env), fmt="json") == recs

    def test_parse_records_does_not_unwrap_profile_envelopes(self):
        import cli_anything.nightscout.core.import_data as import_mod

        env = {"kind": "cli-anything-nightscout profile export", "records": [{}]}
        import json

        rows = import_mod.parse_records(json.dumps(env), fmt="json")
        assert len(rows) == 1  # passed through as a single object row
        assert "records" in rows[0]

    def test_parse_records_does_not_unwrap_unknown_export_kind(self):
        import cli_anything.nightscout.core.import_data as import_mod
        import json

        env = {"kind": "some-thing export", "records": [1, 2]}
        rows = import_mod.parse_records(json.dumps(env), fmt="json")
        assert len(rows) == 1 and rows[0]["kind"] == "some-thing export"


# ─── per-meal post-prandial outcome report (v2.20.0 `report meals`) ─────────

import datetime as _meals_dt

_UTC = timezone.utc


class TestMealsCore:
    """Pure functions in core/meals.py — clustering + per-meal outcomes."""

    def setup_method(self):
        from cli_anything.nightscout.core import meals as meals_mod

        self.mod = meals_mod

    def _tx(self, day="2026-06-01", hour=17, minute=45, **fields):
        rec = {"created_at": f"{day}T{hour:02d}:{minute:02d}:00Z"}
        rec.update(fields)
        return rec

    def _split_meal_txs(self):
        """Carbs at 17:45 and 18:10, bolus records around them, one Temp Basal."""
        return [
            self._tx(eventType="Meal Bolus", carbs=45, insulin=2.0, notes="rice"),
            self._tx(
                eventType="Snack Bolus",
                carbs=20,
                insulin=1.0,
                hour=18,
                minute=10,
            ),
            self._tx(eventType="Correction Bolus", insulin=0.6, hour=18, minute=20),
            self._tx(
                eventType="Temp Basal",
                rate=0.5,
                duration=30,
                hour=19,
                minute=0,
            ),
        ]

    # -- clustering ---------------------------------------------------------

    def test_cluster_joins_split_records_into_one_meal(self):
        meals, warnings = self.mod.cluster_meals(self._split_meal_txs())
        assert len(meals) == 1
        meal = meals[0]
        assert meal["carbs_g"] == 65.0  # 45 + 20; the 3 g correction is not here
        assert meal["insulin_units"] == pytest.approx(3.6)
        assert meal["bolus_count"] == 3  # meal + snack + correction
        assert meal["event_types"] == {"Meal Bolus": 1, "Snack Bolus": 1, "Correction Bolus": 1}
        assert meal["notes"] == ["rice"]
        assert warnings == []

    def test_temp_basal_is_never_bolus_insulin(self):
        meals, _ = self.mod.cluster_meals(self._split_meal_txs())
        # rate records are inside the span but contribute no insulin
        assert meals[0]["insulin_units"] == pytest.approx(3.6)

    def test_gap_beyond_cluster_minutes_starts_new_meal(self):
        txs = [
            self._tx(eventType="Meal Bolus", carbs=40, insulin=2.0),
            self._tx(
                eventType="Meal Bolus", carbs=50, insulin=3.0, hour=20, minute=0
            ),  # > 30 min later
        ]
        meals, _ = self.mod.cluster_meals(txs)
        assert len(meals) == 2
        assert [m["carbs_g"] for m in meals] == [40.0, 50.0]

    def test_chain_under_gap_stays_one_meal(self):
        # 12:00 → 12:20 → 12:40: gaps 20/20 min, chained into one event
        txs = [
            self._tx(carbs=15, hour=12, minute=0),
            self._tx(carbs=15, hour=12, minute=20),
            self._tx(carbs=30, hour=12, minute=40, insulin=1.5),
        ]
        meals, _ = self.mod.cluster_meals(txs)
        assert len(meals) == 1
        assert meals[0]["carbs_g"] == 60.0
        assert meals[0]["insulin_units"] == pytest.approx(1.5)

    def test_min_carbs_filters_small_carb_records(self):
        txs = [self._tx(eventType="Carb Correction", carbs=4)]
        meals, _ = self.mod.cluster_meals(txs, min_carbs=5)
        assert meals == []

    def test_undated_carb_record_is_counted_not_silently_dropped(self):
        txs = [
            self._tx(eventType="Meal Bolus", carbs=30, insulin=2.0),
            {"eventType": "Snack Bolus", "carbs": 20},  # no created_at
        ]
        meals, warnings = self.mod.cluster_meals(txs)
        assert len(meals) == 1
        assert meals[0]["carbs_g"] == 30.0
        assert warnings and "no parseable timestamp" in warnings[0]

    def test_carbs_without_bolus_record_has_insulin_found_false(self):
        txs = [self._tx(eventType="Carb Correction", carbs=30)]
        meals, warnings = self.mod.cluster_meals(txs)
        assert meals[0]["insulin_units"] is None
        assert meals[0]["insulin_found"] is False
        assert warnings and "insulin left as absent" in warnings[0]

    def test_empty_treatments_yields_no_meals(self):
        meals, warnings = self.mod.cluster_meals([])
        assert meals == [] and warnings == []

    # -- per-meal outcome ---------------------------------------------------

    def _reading(self, ts, sgv):
        return {"type": "sgv", "sgv": sgv, "date": int(ts.timestamp() * 1000)}

    def _outcome(self, entries, meal_start, now_offset_hours=6, **kwargs):
        now = meal_start + _meals_dt.timedelta(hours=now_offset_hours)
        return self.mod.meal_outcome(entries, meal_start, now=now, **kwargs)

    def test_outcome_peak_trough_end_and_tir(self):
        start = _meals_dt.datetime(2026, 6, 1, 18, 0, tzinfo=_UTC)
        entries = []
        for i in range(4 * 12):
            ts = start - _meals_dt.timedelta(minutes=30) + _meals_dt.timedelta(minutes=5 * i)
            # 120..355 mg/dL over 2 h — starts in range, ends above
            entries.append(self._reading(ts, 120 + i * 5))
        outcome, warnings = self._outcome(entries, start)
        assert outcome["found"] is True
        assert outcome["start_mgdl"] == pytest.approx(145.0)  # mean of the 135..155 lookback tail
        assert outcome["peak_mgdl"] == pytest.approx(330.0)
        assert outcome["peak_minutes"] == pytest.approx(180)  # window caps the series at +180 min
        assert outcome["end_mgdl"] == pytest.approx(322.5)  # mean of the 315..330 tail readings
        assert outcome["delta_end_mgdl"] == pytest.approx(177.5)
        assert outcome["tir_pct"] + outcome["tbr_pct"] + outcome["tar_pct"] == pytest.approx(100.0)
        assert warnings == []

    def test_outcome_no_cgm_means_found_false_never_zeros(self):
        start = _meals_dt.datetime(2026, 6, 1, 18, 0, tzinfo=_UTC)
        outcome, warnings = self._outcome([], start)
        assert outcome["found"] is False
        assert outcome["readings_count"] == 0
        assert "start_mgdl" not in outcome and "tir_pct" not in outcome
        assert any("no CGM readings" in w for w in warnings)

    def test_outcome_in_progress_uses_latest_reading(self):
        start = _meals_dt.datetime(2026, 6, 1, 18, 0, tzinfo=_UTC)
        entries = []
        for i in range(8):
            ts = start - _meals_dt.timedelta(minutes=10) + _meals_dt.timedelta(minutes=5 * i)
            entries.append(self._reading(ts, 120 + i * 10))
        # now: 25 min after start — a 3 h window cannot have elapsed
        now = start + _meals_dt.timedelta(minutes=25)
        outcome, warnings = self.mod.meal_outcome(entries, start, now=now)
        assert outcome["meal_in_progress"] is True
        assert outcome["end_basis"].startswith("latest reading seen")
        assert outcome["end_mgdl"] == pytest.approx(190.0)  # readings 130..190 up to now
        assert outcome["found"] is True
        assert warnings == [] or all("elapsed" not in w for w in warnings)

    def test_outcome_sparse_capture_warns(self):
        start = _meals_dt.datetime(2026, 6, 1, 18, 0, tzinfo=_UTC)
        # 5 readings spread over a 3 h window = 25 min cadence vs 5 expected
        entries = [
            self._reading(start + _meals_dt.timedelta(minutes=30 * i), 140 + i) for i in range(5)
        ]
        outcome, warnings = self._outcome(entries, start, window_hours=3)
        assert any("sparse CGM capture" in w for w in warnings)

    def test_outcome_reads_only_after_meal_start(self):
        start = _meals_dt.datetime(2026, 6, 1, 18, 0, tzinfo=_UTC)
        before = [
            self._reading(start - _meals_dt.timedelta(minutes=5 * (i + 1)), 400) for i in range(6)
        ]
        outcome, _ = self._outcome(before, start)
        assert outcome["found"] is False

    # -- build_meals --------------------------------------------------------

    def test_build_meals_payload_shape(self):
        start = _meals_dt.datetime(2026, 6, 1, 18, 0, tzinfo=_UTC)
        entries = []
        for i in range(4 * 12):
            ts = start - _meals_dt.timedelta(minutes=30) + _meals_dt.timedelta(minutes=5 * i)
            entries.append(self._reading(ts, 120 + i * 5))
        res = self.mod.build_meals(
            entries, self._split_meal_txs(), tz="UTC", now=start + _meals_dt.timedelta(hours=6)
        )
        assert res["found"] is True
        assert len(res["meals"]) == 1
        assert res["units"] == "mg/dl"
        assert res["totals"]["meal_count"] == 1
        assert res["totals"]["total_carbs_g"] == 65.0
        assert res["totals"]["total_insulin_units"] == pytest.approx(3.6)
        assert res["totals"]["includes_basal"] is False
        assert res["meals"][0]["local_date"] == "2026-06-01"
        assert res["meals"][0]["local_time"] == "17:45"
        assert res["window"] == {"from": None, "to": None, "tz": "UTC"}

    def test_build_meals_empty_is_found_false_with_warning(self):
        res = self.mod.build_meals([], [])
        assert res["found"] is False
        assert res["meals"] == []
        assert any("no carb-bearing treatments" in w for w in res["warnings"])

    def test_build_meals_mmol_twins(self):
        start = _meals_dt.datetime(2026, 6, 1, 18, 0, tzinfo=_UTC)
        entries = [
            self._reading(start - _meals_dt.timedelta(minutes=5), 90),
            self._reading(start, 90),
            self._reading(start + _meals_dt.timedelta(minutes=30), 180),
        ]
        res = self.mod.build_meals(
            entries,
            [self._tx(carbs=30, insulin=2.0, hour=18, minute=0)],
            units="mmol",
            tz="UTC",
            now=start + _meals_dt.timedelta(hours=6),
            window_hours=0.5,
        )
        g = res["meals"][0]["glucose"]
        assert res["units"] == "mmol/l"
        assert g["start_mmol"] == pytest.approx(5.0)  # 90 / 18
        assert g["peak_mmol"] == pytest.approx(10.0, abs=0.05)
        assert res["totals"]["avg_start_mmol"] == pytest.approx(5.0)

    def test_cluster_min_carbs_zero_treats_zero_carb_rows_as_seeds(self):
        # no client-side refusal here: validation lives in the CLI layer
        meals, _ = self.mod.cluster_meals([{"created_at": "2026-06-01T18:00:00Z", "carbs": 0}])
        assert meals == []


class TestMealsCommand:
    """`report meals` — CLI wiring over mocked core fetches (CliRunner)."""

    def _invoke(self, args, as_json=True, entries=None, txs=None):
        from click.testing import CliRunner

        from cli_anything.nightscout import nightscout_cli as mod

        entries = (
            entries
            if entries is not None
            else [
                {"type": "sgv", "sgv": 120, "dateString": "2026-06-01T17:40:00.000Z"},
                {"type": "sgv", "sgv": 130, "dateString": "2026-06-01T17:45:00.000Z"},
                {"type": "sgv", "sgv": 200, "dateString": "2026-06-01T18:30:00.000Z"},
                {"type": "sgv", "sgv": 240, "dateString": "2026-06-01T20:00:00.000Z"},
            ]
        )
        txs = (
            txs
            if txs is not None
            else [
                {
                    "eventType": "Meal Bolus",
                    "carbs": 45,
                    "insulin": 2.0,
                    "created_at": "2026-06-01T17:45:00.000Z",
                },
            ]
        )
        runner = CliRunner()
        full_args = ["--url", "https://ns.example.com", "--api-secret", "testsecret12chars"]
        full_args += ["--json"] if as_json else []
        full_args += args
        with (
            mock.patch.object(mod.entries_mod, "list_entries", return_value=entries) as sg_mock,
            mock.patch.object(mod.treatments_mod, "list_treatments", return_value=txs) as tx_mock,
        ):
            result = runner.invoke(mod.cli, full_args, standalone_mode=False, catch_exceptions=True)
        return result, sg_mock, tx_mock

    def test_json_shape_and_window_bounds(self):
        result, sg, tx = self._invoke(
            ["report", "meals", "--from", "2026-06-01", "--to", "2026-06-02", "--tz", "UTC"]
        )
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["found"] is True
        assert len(data["meals"]) == 1
        meal = data["meals"][0]
        assert meal["carbs_g"] == 45.0
        assert meal["insulin_units"] == pytest.approx(2.0)
        assert meal["local_time"] == "17:45"
        assert meal["glucose"]["found"] is True
        assert meal["glucose"]["delta_end_mgdl"] == pytest.approx(115.0)
        assert meal["glucose"]["meal_in_progress"] is False
        assert data["totals"]["total_carbs_g"] == 45.0
        assert data["units"] == "mg/dl"
        # window bounds pushed to the fetchers via day_window
        assert sg.call_args.kwargs["date_gte"] == "2026-06-01T00:00:00.000Z"
        assert sg.call_args.kwargs["date_lte"] == "2026-06-03T00:00:00.000Z"
        assert tx.call_args.kwargs["date_gte"] == "2026-06-01T00:00:00.000Z"
        assert sg.call_args.kwargs["type_"] == "sgv"

    def test_human_mode_renders_table(self):
        result, *_ = self._invoke(
            ["report", "meals", "--from", "2026-06-01", "--to", "2026-06-01", "--tz", "UTC"],
            as_json=False,
        )
        assert result.exit_code == 0, result.exception
        assert "meals" in result.output
        assert "carbs g" in result.output
        assert "45" in result.output

    def test_no_meals_found_false(self):
        result, *_ = self._invoke(
            ["report", "meals", "--from", "2026-06-01", "--to", "2026-06-01"], txs=[]
        )
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["found"] is False
        assert any("no carb-bearing treatments" in w for w in data["warnings"])

    def test_days_validation(self):
        result, *_ = self._invoke(["report", "meals", "--days", "0"])
        assert result.exit_code == 1
        assert "--days" in str(result.exception)

    def test_min_carbs_validation(self):
        result, *_ = self._invoke(["report", "meals", "--min-carbs", "0"])
        assert result.exit_code == 1

    def test_window_hours_validation(self):
        result, *_ = self._invoke(["report", "meals", "--window-hours", "30"])
        assert result.exit_code == 1

    def test_mmol_units_flag(self):
        result, *_ = self._invoke(
            ["report", "meals", "--from", "2026-06-01", "--to", "2026-06-01", "--units", "mmol"]
        )
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["units"] == "mmol/l"
        g = data["meals"][0]["glucose"]
        assert g["start_mmol"] == pytest.approx(g["start_mgdl"] / 18.0, abs=0.05)


# ─── pair-based variability report (v2.21.0 `report variability`) ──────────


class TestVariabilityCore:
    """Pure functions in core/variability.py — CONGA + MODD pair metrics."""

    def setup_method(self):
        from cli_anything.nightscout.core import variability as variability_mod

        self.mod = variability_mod

    def _reading(self, ts, sgv, epoch_only=False):
        if epoch_only:
            return {"type": "sgv", "sgv": sgv, "date": int(ts.timestamp() * 1000)}
        return {
            "type": "sgv",
            "sgv": sgv,
            "dateString": ts.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        }

    def _day(self, day, values, hour0=10, **kwargs):
        """Hourly readings starting ``day`` at ``hour0`` o'clock."""
        base = _meals_dt.datetime.strptime(f"2026-06-{day}", "%Y-%m-%d").replace(tzinfo=_UTC)
        return [
            self._reading(base + _meals_dt.timedelta(hours=hour0 + i), v, **kwargs)
            for i, v in enumerate(values)
        ]

    # -- CONGA ------------------------------------------------------------

    def test_conga_exact_pairs_mean_and_sd(self):
        # h10:100 h11:110 h12:160 h13:120 h14:170 → CONGA-2 diffs: 60, 10, 10
        entries = self._day(1, [100, 110, 160, 120, 170])
        res = self.mod.build_variability(entries)
        conga = res["conga"]
        assert conga["found"] is True
        assert conga["pairs"] == 3
        assert conga["mean_mgdl"] == pytest.approx(80.0 / 3.0, abs=0.01)
        assert conga["sd_mgdl"] == pytest.approx(statistics.pstdev([60.0, 10.0, 10.0]), abs=0.01)

    def test_conga_signed_differences_not_absolute(self):
        # falling readings give signed deltas; CONGA keeps the sign, MODD does not
        entries = self._day(1, [100, 170, 160, 100, 60, 20])
        res = self.mod.build_variability(entries)
        conga, modd = res["conga"], res["modd"]
        assert conga["found"] is True
        # CONGA-2 diffs: 60, −70, −100, −80 — signed, never clipped to 0
        assert conga["mean_mgdl"] == pytest.approx(-47.5, abs=0.01)
        assert conga["sd_mgdl"] == pytest.approx(
            statistics.pstdev([60.0, -70.0, -100.0, -80.0]), abs=0.01
        )
        # a single day has no 24 h partners: MODD is unknown, not 0
        assert modd["found"] is False

    def test_conga_horizon_selection(self):
        entries = self._day(1, [100, 110, 160, 120, 170])
        res3 = self.mod.build_variability(entries, hours=3)
        # CONGA-3 diffs: h13−h10=20, h14−h11=10 → 2 pairs → not found
        assert res3["conga"]["pairs"] == 2
        assert res3["conga"]["found"] is False
        assert res3["hours"] == 3

    def test_empty_window_found_false_never_zero(self):
        res = self.mod.build_variability([])
        assert res["found"] is False
        assert res["readings"] == 0
        assert res["conga"]["found"] is False and res["conga"]["pairs"] == 0
        assert any("no valid sgv readings" in w for w in res["warnings"])

    def test_few_pairs_left_not_found_with_warning(self):
        entries = self._day(1, [100, 110, 160])  # CONGA-2 → 1 pair, MODD → 0
        res = self.mod.build_variability(entries)
        assert res["conga"]["found"] is False
        assert res["conga"]["mean_mgdl"] is None
        assert any("CONGA" in w and "not-found" in w for w in res["warnings"])

    # -- MODD -------------------------------------------------------------

    def test_modd_pairs_day_vs_day_mean_of_absolute(self):
        day1 = self._day(1, [100, 110, 160, 120, 170])
        day2 = self._day(2, [110, 130, 170, 110, 160])
        res = self.mod.build_variability(day1 + day2)
        modd = res["modd"]
        assert modd["found"] is True
        assert modd["pairs"] == 5  # each day-2 hour pairs with its day-1 twin
        assert modd["mean_mgdl"] == pytest.approx(12.0, abs=0.01)

    # -- pairing rules ------------------------------------------------------

    def test_partner_outside_tolerance_is_not_paired(self):
        base = _meals_dt.datetime(2026, 6, 1, 10, 0, tzinfo=_UTC)
        entries = [
            self._reading(base, 100),
            self._reading(base + _meals_dt.timedelta(minutes=7), 105),  # CONGA-2 partner? no
            self._reading(base + _meals_dt.timedelta(hours=2), 130),
            self._reading(
                base + _meals_dt.timedelta(hours=2) + _meals_dt.timedelta(minutes=7), 140
            ),
        ]
        res = self.mod.build_variability(entries, tolerance_minutes=5)
        # 10:02h target 10:00: candidates 10:00 (exact) and 10:07 (7 min off)
        # → exact one. 12:07 target 10:07: 10:07 exact → both currents pair.
        assert res["conga"]["pairs"] == 2

    def test_partner_within_tolerance_is_paired(self):
        base = _meals_dt.datetime(2026, 6, 1, 10, 0, tzinfo=_UTC)

        def at(delta_min, sgv):
            return self._reading(base + _meals_dt.timedelta(minutes=delta_min), sgv)

        entries = [at(0, 100), at(4, 105), at(120, 130), at(124, 141), at(240, 150), at(244, 160)]
        res = self.mod.build_variability(entries, tolerance_minutes=5)
        # 12:00 target 10:00 → 10:00 exact (30); 12:04 target 10:04 → 10:04 (36);
        # 14:00 target 12:00 → 12:00 exact (20); 14:04 target 12:04 → 12:04 (19)
        assert res["conga"]["pairs"] == 4
        assert res["conga"]["mean_mgdl"] == pytest.approx(26.25, abs=0.01)

    def test_closest_partner_wins(self):
        base = _meals_dt.datetime(2026, 6, 1, 10, 0, tzinfo=_UTC)
        entries = [
            self._reading(base, 100),
            self._reading(base + _meals_dt.timedelta(minutes=3, seconds=30), 95),
            self._reading(base + _meals_dt.timedelta(hours=2, minutes=3), 130),
            self._reading(base + _meals_dt.timedelta(hours=4, minutes=3), 140),
        ]
        typed = self.mod._typed_readings(entries, "mg/dl")
        diffs = self.mod._pair_differences(
            typed, _meals_dt.timedelta(hours=2), _meals_dt.timedelta(minutes=5)
        )
        # target 10:03: candidates 10:00 (3.0 min) and 10:03.5 (0.5 min) → closest wins (35)
        # the second current (14:03) finds the exact 12:03 partner → diff 10
        assert diffs == pytest.approx([35.0, 10.0])

    def test_epoch_ms_dates_parse_like_date_strings(self):
        a = self._day(1, [100, 110, 160, 120, 170])
        b = self._day(1, [100, 110, 160, 120, 170], epoch_only=True)
        ra = self.mod.build_variability(a)["conga"]
        rb = self.mod.build_variability(b)["conga"]
        assert ra == rb

    def test_non_sgv_and_unreadable_entries_are_filtered(self):
        base = _meals_dt.datetime(2026, 6, 1, 10, 0, tzinfo=_UTC)
        entries = [
            {"type": "mbg", "mbg": 120, "dateString": "2026-06-01T10:00:00.000Z"},
            {"type": "sgv", "sgv": None, "dateString": "2026-06-01T11:00:00.000Z"},
            {"type": "sgv", "sgv": 100},
        ]
        res = self.mod.build_variability(entries)
        assert res["readings"] == 0
        assert res["found"] is False

    # -- units / validation -------------------------------------------------

    def test_mmol_twins_added_on_found_metrics(self):
        from cli_anything.nightscout.core.report import MMOL_TO_MGDL

        entries = self._day(1, [100, 110, 160, 120, 170]) + self._day(2, [110, 130, 170, 110, 160])
        res = self.mod.build_variability(entries, units="mmol")
        assert res["units"] == "mmol/l"
        assert res["modd"]["mean_mmol"] == pytest.approx(
            res["modd"]["mean_mgdl"] / MMOL_TO_MGDL, abs=0.02
        )
        assert res["conga"]["sd_mmol"] == pytest.approx(
            res["conga"]["sd_mgdl"] / MMOL_TO_MGDL, abs=0.02
        )
        # mg/dL fields are still present alongside the twins
        assert res["modd"]["mean_mgdl"] == pytest.approx(12.0, abs=0.02)

    def test_invalid_hours_and_tolerance_raise(self):
        entries = self._day(1, [100, 110, 160, 120, 170])
        with pytest.raises(ValueError):
            self.mod.build_variability(entries, hours=13)
        with pytest.raises(ValueError):
            self.mod.build_variability(entries, hours=0)
        with pytest.raises(ValueError):
            self.mod.build_variability(entries, tolerance_minutes=0)

    def test_short_window_and_day_span_warn(self):
        # 5 readings over 4 h: CONGA pairs exist, MODD cannot reach a previous day
        entries = self._day(1, [100, 110, 160, 120, 170])
        res = self.mod.build_variability(entries)
        assert any("under 24 h" in w for w in res["warnings"])
        assert res["last_reading"] >= res["first_reading"]

    def test_payload_echoes_options(self):
        entries = self._day(1, [100, 110, 160, 120, 170])
        res = self.mod.build_variability(entries, hours=4, tolerance_minutes=10)
        assert res["hours"] == 4
        assert res["tolerance_minutes"] == 10
        assert res["conga"]["pairs"] == 1  # only h14↔h10 survives at this horizon


class TestVariabilityCommand:
    """CLI wiring for `report variability` with the server fetch mocked out."""

    def _invoke(self, args, as_json=True, entries=None):
        from click.testing import CliRunner

        from cli_anything.nightscout import nightscout_cli as mod

        day1 = _meals_dt.datetime(2026, 6, 1, 10, 0, tzinfo=_UTC)
        day2 = _meals_dt.datetime(2026, 6, 2, 10, 0, tzinfo=_UTC)
        default = [
            {
                "type": "sgv",
                "sgv": v,
                "dateString": (day1 + _meals_dt.timedelta(hours=i)).strftime(
                    "%Y-%m-%dT%H:%M:%S.000Z"
                ),
            }
            for i, v in enumerate([100, 110, 160, 120, 170])
        ] + [
            {
                "type": "sgv",
                "sgv": v,
                "dateString": (day2 + _meals_dt.timedelta(hours=i)).strftime(
                    "%Y-%m-%dT%H:%M:%S.000Z"
                ),
            }
            for i, v in enumerate([110, 130, 170, 110, 160])
        ]
        entries = entries if entries is not None else default
        runner = CliRunner()
        full_args = ["--url", "https://ns.example.com", "--api-secret", "testsecret12chars"]
        full_args += ["--json"] if as_json else []
        full_args += args
        with mock.patch.object(mod.entries_mod, "list_entries", return_value=entries) as sg_mock:
            result = runner.invoke(mod.cli, full_args, standalone_mode=False, catch_exceptions=True)
        return result, sg_mock

    def test_json_shape_reads_values(self):
        result, sg = self._invoke(["report", "variability", "--days", "3"])
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["found"] is True
        assert data["readings"] == 10
        assert data["hours"] == 2 and data["tolerance_minutes"] == 5
        assert data["conga"]["found"] is True and data["conga"]["pairs"] == 6
        assert data["modd"]["found"] is True and data["modd"]["pairs"] == 5
        assert data["units"] == "mg/dl"
        assert sg.call_args.kwargs["type_"] == "sgv"
        assert sg.call_args.kwargs["count"] == 100000

    def test_human_mode_renders_both_metrics(self):
        result, *_ = self._invoke(["report", "variability"], as_json=False)
        assert result.exit_code == 0, result.exception
        assert "CONGA-2h" in result.output
        assert "MODD" in result.output
        assert "pairs" in result.output

    def test_empty_entries_found_false(self):
        result, *_ = self._invoke(["report", "variability"], entries=[])
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["found"] is False
        assert any("no valid sgv readings" in w for w in data["warnings"])

    def test_days_below_two_rejected(self):
        result, *_ = self._invoke(["report", "variability", "--days", "1"])
        assert result.exit_code in (1, 2)
        assert "at least 2" in str(result.exception)

    def test_hours_range_rejected(self):
        result, *_ = self._invoke(["report", "variability", "--hours", "13"])
        assert result.exit_code != 0

    def test_hours_horizon_forwarded(self):
        result, *_ = self._invoke(["report", "variability", "--hours", "6"])
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["hours"] == 6

    def test_mmol_units_flag(self):
        result, *_ = self._invoke(["report", "variability", "--units", "mmol"])
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["units"] == "mmol/l"
        assert data["modd"]["mean_mmol"] == pytest.approx(
            data["modd"]["mean_mgdl"] / 18.0, abs=0.05
        )


# ─── bolus behavior report (v2.22.0 `report boluses`) ──────────────────────


class TestBolusesCore:
    """Pure functions in core/boluses.py — bolus dose-set analysis."""

    def setup_method(self):
        from cli_anything.nightscout.core import boluses as boluses_mod

        self.mod = boluses_mod

    def _tx(self, event_type, insulin, ts="2026-06-01T12:30:00.000Z", **kw):
        t = {"eventType": event_type, "insulin": insulin, "created_at": ts}
        t.update(kw)
        return t

    # -- dose set ----------------------------------------------------------

    def test_dose_set_and_stats(self):
        txs = [
            self._tx("Meal Bolus", 4.5, "2026-06-01T12:30:00.000Z", carbs=45),
            self._tx("Snack Bolus", 2.0, "2026-06-01T15:00:00.000Z", carbs=20),
            self._tx("Correction Bolus", 0.8, "2026-06-01T20:00:00.000Z"),
            self._tx("Correction Bolus", 1.1, "2026-06-02T10:00:00.000Z"),
        ]
        res = self.mod.build_boluses(txs)
        assert res["found"] is True
        assert res["bolus_count"] == 4
        assert res["total_units"] == pytest.approx(8.4, abs=0.001)
        assert res["mean_units"] == pytest.approx(2.1, abs=0.001)
        assert res["median_units"] == pytest.approx((2.0 + 1.1) / 2, abs=0.001)
        assert res["min_units"] == 0.8
        assert res["max_units"] == 4.5
        assert res["std_units"] == pytest.approx(statistics.pstdev([4.5, 2.0, 0.8, 1.1]), abs=0.01)
        assert res["days_with_bolus"] == 2
        assert res["first_bolus"] is not None and res["last_bolus"] is not None

    def test_only_bolus_event_types_counted(self):
        # Temp Basal carries an insulin-ish rate; same rule as report tdd:
        # a rate is never a dose, and unknown event types are not boluses.
        txs = [
            self._tx("Temp Basal", 2.0, ts="2026-06-01T10:00:00.000Z", duration=60),
            self._tx("Note", 1.0, ts="2026-06-01T11:00:00.000Z"),
            self._tx("Meal Bolus", 3.0),
        ]
        res = self.mod.build_boluses(txs)
        assert res["bolus_count"] == 1
        assert res["total_units"] == pytest.approx(3.0, abs=0.001)
        assert res["by_type"][0]["event_type"] == "Meal Bolus"

    def test_zero_and_garbage_insulin_skipped(self):
        txs = [
            self._tx("Meal Bolus", 0),
            self._tx("Meal Bolus", None),
            self._tx("Meal Bolus", "big", ts="2026-06-01T13:00:00.000Z"),
            self._tx("Meal Bolus", -1.0, ts="2026-06-01T14:00:00.000Z"),
            self._tx("Meal Bolus", 2.0, ts="2026-06-01T15:00:00.000Z"),
        ]
        res = self.mod.build_boluses(txs)
        assert res["bolus_count"] == 1
        assert res["total_units"] == pytest.approx(2.0, abs=0.001)

    def test_undated_bolus_skipped_and_counted(self):
        txs = [
            self._tx("Meal Bolus", 2.0, ts=None),
            self._tx("Meal Bolus", 1.0, ts="2026-06-01T12:00:00.000Z"),
        ]
        res = self.mod.build_boluses(txs)
        assert res["found"] is True
        assert res["bolus_count"] == 1
        assert any("no readable timestamp" in w and "1" in w for w in res["warnings"])

    def test_empty_window_found_false_never_zero(self):
        res = self.mod.build_boluses([])
        assert res["found"] is False
        assert res["bolus_count"] == 0
        assert res["mean_units"] is None and res["max_units"] is None
        assert any("unknown, not zero" in w for w in res["warnings"])
        assert res["largest"] == [] and res["by_type"] == []

    def test_non_dict_rows_ignored(self):
        res = self.mod.build_boluses(["x", None, self._tx("Meal Bolus", 2.0)])
        assert res["bolus_count"] == 1

    def test_epoch_ms_date_accepted(self):
        from datetime import timezone as _tz

        ts = datetime(2026, 6, 1, 12, 30, tzinfo=_tz.utc)
        txs = [{"eventType": "Meal Bolus", "insulin": 2.5, "date": int(ts.timestamp() * 1000)}]
        res = self.mod.build_boluses(txs)
        assert res["bolus_count"] == 1
        assert res["first_bolus"] == "2026-06-01T12:30:00+00:00"

    # -- meal vs correction --------------------------------------------------

    def test_carb_split_and_g_per_unit(self):
        txs = [
            self._tx("Meal Bolus", 4.0, carbs=40),
            self._tx("Meal Bolus", 5.0, carbs=50),
            self._tx("Correction Bolus", 1.0),
            self._tx("Correction Bolus", 2.0),
        ]
        res = self.mod.build_boluses(txs)
        assert res["with_carbs"]["count"] == 2
        assert res["with_carbs"]["total_units"] == pytest.approx(9.0, abs=0.001)
        assert res["with_carbs"]["total_carbs_g"] == pytest.approx(90.0, abs=0.01)
        assert res["with_carbs"]["mean_g_per_unit"] == pytest.approx(10.0, abs=0.01)
        assert res["corrections"]["count"] == 2
        assert res["corrections"]["total_units"] == pytest.approx(3.0, abs=0.001)
        assert res["corrections"]["count_pct"] == pytest.approx(50.0, abs=0.01)

    # -- by type / by time / largest / extended ------------------------------

    def test_by_type_sorted_by_total(self):
        txs = [
            self._tx("Meal Bolus", 4.5, carbs=45),
            self._tx("Snack Bolus", 2.0, carbs=20),
            self._tx("Correction Bolus", 0.8),
            self._tx("Correction Bolus", 1.1),
        ]
        res = self.mod.build_boluses(txs)
        types = [t["event_type"] for t in res["by_type"]]
        assert types[0] == "Meal Bolus"
        assert types == sorted(
            types,
            key=lambda t: -next(x["total_units"] for x in res["by_type"] if x["event_type"] == t),
        )
        block = res["by_type"][0]
        assert block["count"] == 1 and block["total_units"] == pytest.approx(4.5, abs=0.001)

    def test_time_buckets_respect_tz(self):
        # 05:30Z is 07:30 CEST (+2) in Berlin: morning bucket, not night
        txs = [self._tx("Meal Bolus", 3.0, ts="2026-06-01T05:30:00.000Z")]
        utc = self.mod.build_boluses(txs, tz="UTC", top=1)
        berlin = self.mod.build_boluses(txs, tz="Europe/Berlin", top=1)
        assert utc["by_time"][0]["count"] == 1  # night (00–06)
        assert sum(b["count"] for b in utc["by_time"]) == 1
        assert berlin["by_time"][1]["count"] == 1  # morning (06–12)
        assert sum(b["count"] for b in berlin["by_time"]) == 1

    def test_largest_top_n_sorted_desc_with_carbs_echo(self):
        txs = [
            self._tx("Meal Bolus", 4.5, carbs=45),
            self._tx("Snack Bolus", 2.0, carbs=20),
            self._tx("Correction Bolus", 0.8),
        ]
        res = self.mod.build_boluses(txs, top=2)
        assert [r["units"] for r in res["largest"]] == [4.5, 2.0]
        assert res["largest"][0]["carbs_g"] == 45.0
        assert res["largest"][1]["event_type"] == "Snack Bolus"
        with pytest.raises(ValueError):
            self.mod.build_boluses(txs, top=0)
        with pytest.raises(ValueError):
            self.mod.build_boluses(txs, top="many")

    def test_dual_wave_uses_enteredinsulin_whole_dose(self):
        # care-portal combo bolus: insulin = the NOW part, enteredinsulin = all.
        txs = [
            {
                "eventType": "Combo Bolus",
                "insulin": 3.0,
                "enteredinsulin": 6.0,
                "splitNow": 50,
                "splitExt": 50,
                "duration": 30,
                "created_at": "2026-06-01T18:00:00.000Z",
            },
            self._tx("Meal Bolus", 2.0, carbs=20),
        ]
        res = self.mod.build_boluses(txs)
        assert res["bolus_count"] == 2
        assert res["total_units"] == pytest.approx(8.0, abs=0.001)
        assert res["max_units"] == pytest.approx(6.0, abs=0.001)
        assert res["extended"]["found"] is True
        assert res["extended"]["count"] == 1
        assert res["extended"]["total_units"] == pytest.approx(6.0, abs=0.001)
        assert res["extended"]["max_minutes"] == 30.0

    def test_plain_bolus_has_no_extended_block(self):
        res = self.mod.build_boluses([self._tx("Meal Bolus", 4.0, carbs=40)])
        assert res["extended"]["found"] is False

    def test_payload_echoes_window_and_tz(self):
        txs = [self._tx("Meal Bolus", 2.0)]
        res = self.mod.build_boluses(
            txs, window_from="2026-06-01T00:00:00.000Z", window_to="2026-06-15T00:00:00.000Z"
        )
        assert res["window_from"] == "2026-06-01T00:00:00.000Z"
        assert res["window_to"] == "2026-06-15T00:00:00.000Z"
        assert res["tz"] == "UTC"


class TestBolusesCommand:
    """CLI wiring for `report boluses` with the server fetch mocked out."""

    def _invoke(self, args, as_json=True, treatments=None):
        from click.testing import CliRunner

        from cli_anything.nightscout import nightscout_cli as mod

        default = [
            {
                "eventType": "Meal Bolus",
                "insulin": 4.5,
                "carbs": 45,
                "created_at": "2026-06-01T12:30:00.000Z",
                "enteredBy": "me",
            },
            {
                "eventType": "Correction Bolus",
                "insulin": 0.8,
                "created_at": "2026-06-01T20:00:00.000Z",
                "enteredBy": "me",
            },
            {
                "eventType": "Bolus",
                "insulin": 3.0,
                "enteredinsulin": 6.0,
                "duration": 30,
                "splitNow": 50,
                "splitExt": 50,
                "created_at": "2026-06-02T18:00:00.000Z",
                "enteredBy": "loop",
            },
        ]
        treatments = treatments if treatments is not None else default
        runner = CliRunner()
        full_args = ["--url", "https://ns.example.com", "--api-secret", "testsecret12chars"]
        full_args += ["--json"] if as_json else []
        full_args += args
        with mock.patch.object(
            mod.treatments_mod, "list_treatments", return_value=treatments
        ) as tx_mock:
            result = runner.invoke(mod.cli, full_args, standalone_mode=False, catch_exceptions=True)
        return result, tx_mock

    def test_json_shape_reads_values(self):
        from cli_anything.nightscout import nightscout_cli as cli_mod

        result, tx = self._invoke(["report", "boluses", "--days", "3", "--tz", "UTC"])
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["found"] is True
        assert data["bolus_count"] == 3
        assert data["total_units"] == pytest.approx(11.3, abs=0.001)
        assert data["max_units"] == pytest.approx(6.0, abs=0.001)
        assert data["with_carbs"]["total_carbs_g"] == pytest.approx(45.0, abs=0.01)
        assert data["extended"]["found"] is True
        assert len(data["largest"]) == 3
        assert tx.call_args.kwargs["count"] == cli_mod._REPORT_DAY_FETCH_LIMIT
        assert "date_gte" in tx.call_args.kwargs and "date_lte" in tx.call_args.kwargs

    def test_human_mode_renders_bolus_report(self):
        result, *_ = self._invoke(
            ["report", "boluses", "--days", "3", "--tz", "UTC"], as_json=False
        )
        assert result.exit_code == 0, result.exception
        assert "Bolus report" in result.output
        assert "corrections" in result.output
        assert "3 doses" in result.output

    def test_empty_treatments_found_false(self):
        result, *_ = self._invoke(["report", "boluses", "--tz", "UTC"], treatments=[])
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["found"] is False
        assert data["mean_units"] is None
        assert any("unknown, not zero" in w for w in data["warnings"])

    def test_days_below_one_rejected(self):
        result, *_ = self._invoke(["report", "boluses", "--days", "0"])
        assert result.exit_code in (1, 2)
        assert "at least 1" in str(result.exception)

    def test_top_range_rejected(self):
        result, *_ = self._invoke(["report", "boluses", "--top", "0"])
        assert result.exit_code != 0

    def test_top_forwarded_and_largest_capped(self):
        result, *_ = self._invoke(["report", "boluses", "--top", "1", "--tz", "UTC"])
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert len(data["largest"]) == 1
        assert data["largest"][0]["units"] == pytest.approx(6.0, abs=0.001)

    def test_from_to_window_forwarded(self, tmp_path):
        result, tx = self._invoke(
            ["report", "boluses", "--from", "2026-06-01", "--to", "2026-06-02", "--tz", "UTC"]
        )
        assert result.exit_code == 0, result.exception
        data = json.loads(result.output)
        assert data["window_from"] == "2026-06-01T00:00:00.000Z"
        assert data["window_to"] == "2026-06-03T00:00:00.000Z"
