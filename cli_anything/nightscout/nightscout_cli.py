"""cli-anything-nightscout — CLI for the Nightscout CGM remote monitor.

Talks to a real Nightscout server via its REST API. Supports both API v1
(legacy, SHA-1 hashed `api-secret` header) and API v3 (subject access token
or Bearer JWT). Designed for AI agents: every command supports `--json`.
"""

from __future__ import annotations

import json
import math
import shlex
import sys
from typing import Any

import click

from cli_anything.nightscout.core import activity as activity_mod
from cli_anything.nightscout.core import basal as basal_mod
from cli_anything.nightscout.core import boluses as boluses_mod
from cli_anything.nightscout.core import calibration as calibration_mod
from cli_anything.nightscout.core import day_report as day_report_mod
from cli_anything.nightscout.core import device_health as health_mod
from cli_anything.nightscout.core import devicestatus as ds_mod
from cli_anything.nightscout.core import entries as entries_mod
from cli_anything.nightscout.core import excursions as excursions_mod
from cli_anything.nightscout.core import export_data as export_mod
from cli_anything.nightscout.core import food as food_mod
from cli_anything.nightscout.core import import_data as import_mod
from cli_anything.nightscout.core import logbook as logbook_mod
from cli_anything.nightscout.core import loop_report as loop_report_mod
from cli_anything.nightscout.core import meals as meals_mod
from cli_anything.nightscout.core import notifications as notifications_mod
from cli_anything.nightscout.core import profile as profile_mod
from cli_anything.nightscout.core import project
from cli_anything.nightscout.core import properties as properties_mod
from cli_anything.nightscout.core import quality as quality_mod
from cli_anything.nightscout.core import query as query_mod
from cli_anything.nightscout.core import report as report_mod
from cli_anything.nightscout.core import sensors as sensors_mod
from cli_anything.nightscout.core import status as status_mod
from cli_anything.nightscout.core import treatments as treatments_mod
from cli_anything.nightscout.core import v3 as v3_mod
from cli_anything.nightscout.core import variability as variability_mod
from cli_anything.nightscout.core import watch as watch_mod
from cli_anything.nightscout.utils import nightscout_backend as backend
from cli_anything.nightscout.utils.repl_skin import ReplSkin

CONTEXT_SETTINGS = {"help_option_names": ["-h", "--help"]}
VERSION = "2.22.1"


# ─── Helpers ────────────────────────────────────────────────────────────────


def _conn(ctx: click.Context) -> dict[str, Any]:
    return dict(ctx.obj["conn"])


def _is_json(ctx: click.Context) -> bool:
    return bool(ctx.obj.get("as_json", False))


def _emit(ctx: click.Context, payload: Any, human: str | None = None) -> None:
    """Emit either JSON or a human line, then return."""
    if _is_json(ctx):
        click.echo(json.dumps(payload, indent=2, default=str))
    elif human is not None:
        click.echo(human)
    else:
        click.echo(json.dumps(payload, indent=2, default=str))


def _maybe_save_session(ctx: click.Context, action: str, detail: str = "") -> None:
    """Auto-save session after a mutation unless --dry-run is set.

    Note: with v2.1.0's network-safe --dry-run semantics, dry-run guards run
    *before* reaching this helper, so the inner check here is belt-and-braces.
    """
    if ctx.obj.get("dry_run"):
        return
    sess = ctx.obj.get("session")
    if sess is None:
        return
    project.record_history(sess, action, detail)
    sess["modified"] = True
    project.save_session(sess, ctx.obj.get("session_path"))


def _dry_run_block(
    ctx: click.Context,
    verb_path: str,
    **extras: Any,
) -> bool:
    """If --dry-run is set, emit a description and return True.

    Mutating CLI commands MUST call this before any network call. When set,
    no HTTP request is made; instead the CLI emits
    ``{"dry_run": true, "would": "<verb> <path>", ...extras}`` and the caller
    short-circuits.
    """
    if ctx.obj.get("dry_run"):
        payload: dict[str, Any] = {"dry_run": True, "would": verb_path}
        payload.update(extras)
        _emit(ctx, payload, human=f"[dry-run] would {verb_path}")
        return True
    return False


_OBJECTID_RE = __import__("re").compile(r"^[0-9a-fA-F]{24}$")


def _is_object_id(spec: str) -> bool:
    """True if ``spec`` looks like a MongoDB ObjectId (24 hex chars)."""
    return bool(spec and _OBJECTID_RE.match(spec))


def _warn_truncation(data: Any, *, limit: int, ctx: click.Context) -> None:
    """Warn on stderr if ``data`` looks like it was capped at ``limit``.

    Several report commands hardcode a large ``count=`` when the caller
    supplies ``--from``/``--to``. If the server returns exactly that many
    records, the window is likely *truncated* — there are probably more
    readings outside the slice we asked for. Surface that so silent
    truncation doesn't skew the report.
    """
    if not isinstance(data, list):
        return
    n = len(data)
    if n >= limit:
        click.echo(
            f"  ⚠ result hit count limit ({n}/{limit}); window may be "
            f"truncated. Narrow --from/--to or paginate to be sure.",
            err=True,
        )


def _default_tz_name() -> str:
    """Best-effort local IANA tz name for use as the report --tz default.

    Falls back to UTC if the local zone is opaque (e.g. unset $TZ in a
    bare container). When the resolved name can't be matched to an IANA zone
    the report helpers will fall back to UTC internally, so this is purely
    informational for help text + the JSON `tz_used` field.
    """
    try:
        from datetime import datetime
        from time import tzname

        local = datetime.now().astimezone().tzinfo
        if local is not None:
            name = getattr(local, "key", None) or str(local)
            return name
        return tzname[0] if tzname else "UTC"
    except Exception:
        return "UTC"


def _confirm(ctx: click.Context, prompt: str, *, yes: bool) -> bool:
    """Gate a destructive action.

    Returns True when the caller may proceed. ``--yes`` bypasses the prompt
    (required for non-interactive / scripted use). Without ``--yes`` we use
    ``click.confirm`` which fails closed on non-interactive stdin.
    """
    if yes:
        return True
    try:
        return click.confirm(prompt, default=False)
    except click.exceptions.Abort:
        return False


def _require_url(conn: dict[str, Any]) -> None:
    if not conn.get("server_url"):
        raise click.ClickException(
            "No Nightscout URL configured. Set NIGHTSCOUT_URL, pass --url, "
            "or run `cli-anything-nightscout config set --url ...`."
        )


def _format_entry_row(e: dict[str, Any]) -> str:
    sgv = e.get("sgv") or e.get("mbg") or "-"
    direction = e.get("direction", "")
    ds = e.get("dateString") or e.get("date", "")
    return f"  {ds:<28} {sgv!s:>5}  {direction}"


def _format_treatment_row(t: dict[str, Any]) -> str:
    et = t.get("eventType", "")
    when = t.get("created_at", "")
    bits = []
    if t.get("carbs"):
        bits.append(f"{t['carbs']}g carbs")
    if t.get("insulin"):
        bits.append(f"{t['insulin']}U insulin")
    if t.get("glucose"):
        bits.append(f"BG {t['glucose']}")
    detail = ", ".join(bits) or "(no detail)"
    return f"  {when:<28} {et:<18} {detail}"


def _hide(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 4:
        return "*" * len(value)
    return f"{value[:2]}…{value[-2:]}"


# ─── Root ───────────────────────────────────────────────────────────────────


@click.group(context_settings=CONTEXT_SETTINGS, invoke_without_command=True)
@click.option("--url", default=None, envvar="NIGHTSCOUT_URL", help="Nightscout server URL")
@click.option(
    "--api-secret",
    default=None,
    envvar="NIGHTSCOUT_API_SECRET",
    help="API_SECRET (plaintext); will be SHA-1 hashed automatically",
)
@click.option(
    "--token",
    default=None,
    envvar="NIGHTSCOUT_TOKEN",
    help="Subject access token (for v3 endpoints)",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Machine-readable JSON output")
@click.option(
    "--project",
    "session_path",
    type=click.Path(dir_okay=False),
    default=None,
    help="Path to a session JSON file (default: ~/.cli-anything/nightscout/session.json)",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Describe mutating requests without sending them. No "
    "network call is made; the CLI emits "
    "{'dry_run': true, 'would': '<verb> <path>'}.",
)
@click.version_option(version=VERSION, prog_name="cli-anything-nightscout")
@click.pass_context
def cli(
    ctx: click.Context,
    url: str | None,
    api_secret: str | None,
    token: str | None,
    as_json: bool,
    session_path: str | None,
    dry_run: bool,
) -> None:
    """CLI harness for Nightscout (CGM Remote Monitor)."""
    ctx.ensure_object(dict)
    conn = project.get_connection(url=url, api_secret=api_secret, token=token)
    ctx.obj["conn"] = conn
    ctx.obj["as_json"] = as_json
    ctx.obj["dry_run"] = dry_run
    ctx.obj["session_path"] = session_path
    ctx.obj["session"] = project.load_session(session_path)
    ctx.obj["session"]["server_url"] = conn["server_url"]
    ctx.obj["session"]["api_secret_set"] = bool(conn.get("api_secret"))
    ctx.obj["session"]["api_token_set"] = bool(conn.get("api_token"))

    if ctx.invoked_subcommand is None:
        ctx.invoke(repl)


def main() -> None:
    cli()


# ─── REPL ───────────────────────────────────────────────────────────────────


@cli.command("repl", hidden=True)
@click.pass_context
def repl(ctx: click.Context) -> None:
    """Interactive REPL (default when no subcommand is given)."""
    skin = ReplSkin("nightscout", version=VERSION)
    skin.print_banner()
    conn = _conn(ctx)
    host = backend.host_label(conn["server_url"])
    if not conn["server_url"]:
        skin.warning("No Nightscout server configured. Run: config set --url https://YOUR-SITE")
    else:
        skin.info(f"Server: {host}")

    pt_session = skin.create_prompt_session()

    commands = {
        "status": "Server status / version / versions / lastModified / verifyauth",
        "entries": "Glucose entries: latest, current, list, get, add, delete, slice, count, times, normalize",
        "treatments": "Treatment events: latest, list, get, add, update, delete, bg-check",
        "profile": "Profile records: current, active, list, get-named, setting-at, schedule, create, update, delete",
        "devicestatus": "Device status: latest, list, add, delete",
        "food": "Food database: list, quickpicks, regular, add, update, delete",
        "activity": "Activity records: latest, list, get, add, delete",
        "sensors": "CGM sensor sessions: sessions, data, revoke-last-change",
        "properties": "Derived state (IOB/COB/bgnow/loop): get",
        "notifications": "Alarms: ack, admin",
        "report": "Computed reports: tir, summary, daily, gmi, agp, hypos, mage, risk, by-weekday, excursions, sensor-life, iob-cob",
        "v3": "Generic v3 CRUD: list, get, create, update, patch, delete, search, history",
        "watch": "Real-time entries/treatments stream (needs '.[watch]')",
        "config": "Configure server URL / API secret / token",
        "session": "Session info / save / load / clear",
        "help": "Show this help",
        "exit / quit": "Leave the REPL",
    }

    while True:
        try:
            line = skin.get_input(
                pt_session,
                project_name=ctx.obj["session"].get("name", "default"),
                modified=ctx.obj["session"].get("modified", False),
                context=host or "",
            )
        except (EOFError, KeyboardInterrupt):
            skin.print_goodbye()
            return
        line = (line or "").strip()
        if not line:
            continue
        if line in ("exit", "quit", ":q"):
            skin.print_goodbye()
            return
        if line in ("help", "?"):
            skin.help(commands)
            continue
        try:
            argv = shlex.split(line)
        except ValueError as e:
            skin.error(f"parse error: {e}")
            continue
        try:
            cli.main(args=argv, prog_name="", standalone_mode=False, obj=ctx.obj)
        except click.exceptions.Exit:
            pass
        except click.ClickException as e:
            skin.error(e.format_message())
        except backend.NightscoutAPIError as e:
            skin.error(str(e))
        except Exception as e:  # surface any remaining errors instead of crashing the REPL
            skin.error(f"{type(e).__name__}: {e}")


# ─── config ────────────────────────────────────────────────────────────────


@cli.group("config")
def config_grp() -> None:
    """Manage saved server URL and credentials."""


@config_grp.command("set")
@click.option("--url", default=None, help="Nightscout server URL")
@click.option("--api-secret", default=None, help="API_SECRET (plaintext)")
@click.option("--token", default=None, help="Subject access token")
@click.option("--units", type=click.Choice(["mg/dl", "mmol"]), default=None)
@click.pass_context
def config_set(
    ctx: click.Context,
    url: str | None,
    api_secret: str | None,
    token: str | None,
    units: str | None,
) -> None:
    """Persist credentials to ~/.cli-anything/nightscout/config.json."""
    cfg = project.load_config()
    if url is not None:
        cfg["server_url"] = backend.normalize_url(url)
    if api_secret is not None:
        cfg["api_secret"] = api_secret
    if token is not None:
        cfg["api_token"] = token
    if units is not None:
        cfg["units"] = units
    path = project.save_config(cfg)
    payload = {
        "config_path": str(path),
        "server_url": cfg["server_url"],
        "api_secret": _hide(cfg["api_secret"]),
        "api_token": _hide(cfg["api_token"]),
        "units": cfg["units"],
    }
    _emit(ctx, payload, human=f"saved → {path}")


@config_grp.command("show")
@click.pass_context
def config_show(ctx: click.Context) -> None:
    """Show current resolved connection (secrets are masked)."""
    cfg = project.load_config()
    payload = {
        "server_url": cfg.get("server_url", ""),
        "api_secret": _hide(cfg.get("api_secret", "")),
        "api_token": _hide(cfg.get("api_token", "")),
        "units": cfg.get("units", "mg/dl"),
        "config_file": str(project.CONFIG_FILE),
    }
    if _is_json(ctx):
        _emit(ctx, payload)
    else:
        for k, v in payload.items():
            click.echo(f"  {k}: {v}")


@config_grp.command("clear")
@click.pass_context
def config_clear(ctx: click.Context) -> None:
    """Delete the saved config file (env vars still apply)."""
    project.clear_config()
    _emit(ctx, {"cleared": True}, human="config cleared")


@config_grp.command("test")
@click.pass_context
def config_test(ctx: click.Context) -> None:
    """Probe the server with current credentials."""
    conn = _conn(ctx)
    _require_url(conn)
    auth = status_mod.verifyauth(conn=conn)
    payload = {
        "server_url": conn["server_url"],
        "auth": auth,
    }
    _emit(
        ctx,
        payload,
        human=(
            f"  server: {conn['server_url']}\n"
            f"  message: {auth.get('message', '?')}\n"
            f"  canRead: {auth.get('canRead', False)}\n"
            f"  canWrite: {auth.get('canWrite', False)}\n"
            f"  isAdmin: {auth.get('isAdmin', False)}"
        ),
    )


# ─── status ────────────────────────────────────────────────────────────────


@cli.group("status")
def status_grp() -> None:
    """Server health and identity."""


@status_grp.command("info")
@click.pass_context
def status_info(ctx: click.Context) -> None:
    """GET /api/v1/status — server name, version, defaults."""
    conn = _conn(ctx)
    _require_url(conn)
    res = status_mod.status(conn=conn)
    _emit(
        ctx,
        res,
        human=(
            f"  name: {res.get('name', '?')}\n"
            f"  version: {res.get('version', '?')}\n"
            f"  status: {res.get('status', '?')}\n"
            f"  units: {(res.get('settings', {}) or {}).get('units', '?')}\n"
            f"  apiEnabled: {res.get('apiEnabled', False)}\n"
            f"  careportalEnabled: {res.get('careportalEnabled', False)}"
        ),
    )


@status_grp.command("version")
@click.pass_context
def status_version(ctx: click.Context) -> None:
    """GET /api/v3/version."""
    conn = _conn(ctx)
    _require_url(conn)
    res = status_mod.version(conn=conn)
    _emit(
        ctx,
        res,
        human=(
            f"  version: {res.get('version', '?')}\n"
            f"  apiVersion: {res.get('apiVersion', '?')}\n"
            f"  storage: {(res.get('storage', {}) or {}).get('storage', '?')}"
        ),
    )


@status_grp.command("last-modified")
@click.pass_context
def status_last_modified(ctx: click.Context) -> None:
    """GET /api/v3/lastModified — most recent change per collection."""
    conn = _conn(ctx)
    _require_url(conn)
    res = status_mod.last_modified(conn=conn)
    _emit(ctx, res)


@status_grp.command("verifyauth")
@click.pass_context
def status_verifyauth(ctx: click.Context) -> None:
    """GET /api/v1/verifyauth — confirm credentials."""
    conn = _conn(ctx)
    _require_url(conn)
    res = status_mod.verifyauth(conn=conn)
    _emit(ctx, res)


# ─── entries ───────────────────────────────────────────────────────────────


@cli.group("entries")
def entries_grp() -> None:
    """CGM glucose entries (sgv, mbg, cal, etr)."""


@entries_grp.command("latest")
@click.option("--count", default=1, type=int, help="How many recent entries (default 1)")
@click.pass_context
def entries_latest(ctx: click.Context, count: int) -> None:
    conn = _conn(ctx)
    _require_url(conn)
    res = entries_mod.latest(count=count, conn=conn)
    ctx.obj["session"]["last_fetched"]["entries"] = res
    if _is_json(ctx):
        _emit(ctx, res)
    else:
        click.echo("  date                          sgv   direction")
        for e in res:
            click.echo(_format_entry_row(e))


@entries_grp.command("list")
@click.option("--count", default=50, type=int)
@click.option("--type", "type_", default=None, help="Filter by type (sgv/mbg/cal/etr)")
@click.option("--from", "date_gte", default=None, help="ISO date lower bound (e.g. 2025-01-01)")
@click.option("--to", "date_lte", default=None, help="ISO date upper bound")
@click.option(
    "--find",
    "find_pairs",
    multiple=True,
    help="Mongo-style server filter KEY=VALUE or KEY[$op]=VALUE (repeatable), "
    'e.g. --find "sgv[$gte]=180" --find "device=share2nightscout-bridge"',
)
@click.pass_context
def entries_list(
    ctx: click.Context,
    count: int,
    type_: str | None,
    date_gte: str | None,
    date_lte: str | None,
    find_pairs: tuple[str, ...],
) -> None:
    conn = _conn(ctx)
    _require_url(conn)
    try:
        find = query_mod.parse_find(find_pairs)
    except ValueError as exc:
        raise click.ClickException(f"invalid --find: {exc}") from exc
    res = entries_mod.list_entries(
        conn=conn, count=count, type_=type_, date_gte=date_gte, date_lte=date_lte, find=find
    )
    ctx.obj["session"]["last_fetched"]["entries"] = res
    if _is_json(ctx):
        _emit(ctx, res)
    else:
        click.echo(f"  {len(res)} entries")
        for e in res:
            click.echo(_format_entry_row(e))


@entries_grp.command("get")
@click.argument("spec")
@click.pass_context
def entries_get(ctx: click.Context, spec: str) -> None:
    """Get an entry by id (24-hex) or filter (e.g. `sgv`)."""
    conn = _conn(ctx)
    _require_url(conn)
    res = entries_mod.get_entry(spec, conn=conn)
    _emit(ctx, res)


@entries_grp.command("add")
@click.option("--sgv", required=True, type=float, help="Glucose value (mg/dL)")
@click.option("--date-ms", default=None, type=int, help="Unix epoch milliseconds (default: now)")
@click.option(
    "--direction",
    default="Flat",
    type=click.Choice(
        [
            "DoubleUp",
            "SingleUp",
            "FortyFiveUp",
            "Flat",
            "FortyFiveDown",
            "SingleDown",
            "DoubleDown",
            "NONE",
            "NOT COMPUTABLE",
            "RATE OUT OF RANGE",
        ]
    ),
)
@click.option("--device", default="cli-anything-nightscout")
@click.option("--type", "type_", default="sgv", type=click.Choice(["sgv", "mbg", "cal", "etr"]))
@click.pass_context
def entries_add(
    ctx: click.Context,
    sgv: float,
    date_ms: int | None,
    direction: str,
    device: str,
    type_: str,
) -> None:
    """Upload a glucose reading (mutation; auto-saves session)."""
    conn = _conn(ctx)
    _require_url(conn)
    if _dry_run_block(
        ctx,
        "POST /entries.json",
        payload={
            "sgv": sgv,
            "direction": direction,
            "device": device,
            "type": type_,
            "date_ms": date_ms,
        },
    ):
        return
    res = entries_mod.add_sgv(
        sgv=sgv,
        date_ms=date_ms,
        direction=direction,
        device=device,
        type_=type_,
        conn=conn,
    )
    _maybe_save_session(ctx, action="entries.add", detail=f"sgv={sgv}")
    _emit(ctx, res, human=f"posted sgv={sgv} direction={direction}")


@entries_grp.command("delete")
@click.argument("spec")
@click.option(
    "--yes",
    is_flag=True,
    default=False,
    help="Skip the interactive confirmation (required for scripted use).",
)
@click.pass_context
def entries_delete(ctx: click.Context, spec: str, yes: bool) -> None:
    """Delete a single entry by its MongoDB ObjectId (24-hex).

    For mass-delete by type (e.g. "delete every sgv reading"), use
    ``entries delete-by-type`` — it has explicit safety rails.
    """
    if not _is_object_id(spec):
        raise click.ClickException(
            f"entries delete requires a 24-hex ObjectId; got {spec!r}. "
            f"To mass-delete by type (sgv/mbg/cal/etr) use "
            f"`entries delete-by-type <type> --before <iso> --apply`."
        )
    if not _confirm(ctx, f"Delete entry {spec}?", yes=yes):
        raise click.ClickException("aborted")
    conn = _conn(ctx)
    _require_url(conn)
    if _dry_run_block(ctx, f"DELETE /entries/{spec}"):
        return
    res = entries_mod.delete_entry(spec, conn=conn)
    _maybe_save_session(ctx, action="entries.delete", detail=spec)
    _emit(ctx, res, human=f"deleted {spec}")


@entries_grp.command("delete-by-type")
@click.argument("type_filter", type=click.Choice(["sgv", "mbg", "cal", "etr"]))
@click.option(
    "--before",
    "before",
    default=None,
    help="ISO datetime upper bound (delete only entries before this).",
)
@click.option(
    "--after",
    "after",
    default=None,
    help="ISO datetime lower bound (delete only entries after this).",
)
@click.option(
    "--apply",
    "apply_",
    is_flag=True,
    default=False,
    help="Actually delete. Without this the command lists what would be removed.",
)
@click.option(
    "--yes",
    is_flag=True,
    default=False,
    help="Skip the interactive confirmation (required for scripted use).",
)
@click.pass_context
def entries_delete_by_type(
    ctx: click.Context,
    type_filter: str,
    before: str | None,
    after: str | None,
    apply_: bool,
    yes: bool,
) -> None:
    """Mass-delete every entry matching <type_filter>.

    This is the explicit, gated form of the historic "delete spec" footgun:
    Nightscout's DELETE /api/v1/entries/sgv removes every SGV ever stored.
    Default is preview-only (lists matched IDs). Pass --apply to commit.

    Requires either --before or --after (refuses to delete the entire
    collection without a time bound).
    """
    if not before and not after:
        raise click.ClickException(
            "refusing to delete every entry of type "
            f"{type_filter!r} without --before or --after. Pass one (or both)."
        )
    conn = _conn(ctx)
    _require_url(conn)
    # Preview: list matching entries first.
    matches = entries_mod.list_entries(
        conn=conn,
        count=100000,
        type_=type_filter,
        date_gte=after,
        date_lte=before,
    )
    ids = [m.get("_id") for m in matches if isinstance(m, dict) and m.get("_id")]
    if not apply_:
        _emit(
            ctx,
            {
                "dry_run": True,
                "matched": len(ids),
                "ids": ids,
                "type": type_filter,
                "before": before,
                "after": after,
            },
            human=f"[preview] {len(ids)} {type_filter} entries match; pass --apply to delete",
        )
        return
    if not _confirm(ctx, f"Delete {len(ids)} entries of type {type_filter!r}?", yes=yes):
        raise click.ClickException("aborted")
    if _dry_run_block(
        ctx,
        f"DELETE /entries/{type_filter} (bounded by "
        f"after={after!r} before={before!r}; matched {len(ids)})",
    ):
        return
    deleted = []
    errors: list[dict] = []
    for _id in ids:
        try:
            entries_mod.delete_entry(_id, conn=conn)
            deleted.append(_id)
        except Exception as exc:
            errors.append({"id": _id, "error": str(exc)[:200]})
    _maybe_save_session(
        ctx,
        action="entries.delete_by_type",
        detail=f"type={type_filter} count={len(deleted)}",
    )
    _emit(
        ctx,
        {
            "matched": len(ids),
            "deleted": len(deleted),
            "errors": errors,
            "type": type_filter,
            "before": before,
            "after": after,
        },
        human=f"deleted {len(deleted)}/{len(ids)} {type_filter} entries",
    )


@entries_grp.command("slice")
@click.option("--storage", default="entries")
@click.option("--field", default="dateString")
@click.option("--type", "type_", default="sgv")
@click.option("--prefix", required=True, help="Date prefix, e.g. 2025-01")
@click.option("--regex", default=".*", help="Tail regex (supports brace expansion)")
@click.pass_context
def entries_slice(
    ctx: click.Context, storage: str, field: str, type_: str, prefix: str, regex: str
) -> None:
    """Prefix+regex slice query (advanced)."""
    conn = _conn(ctx)
    _require_url(conn)
    res = entries_mod.slice_query(
        storage=storage,
        field=field,
        type_=type_,
        prefix=prefix,
        regex=regex,
        conn=conn,
    )
    _emit(ctx, res, human=f"  {len(res)} entries match {prefix} {regex}")


# ─── treatments ────────────────────────────────────────────────────────────


@cli.group("treatments")
def treatments_grp() -> None:
    """Treatment events (boluses, meals, site changes, etc.)."""


@treatments_grp.command("latest")
@click.option("--count", default=1, type=int)
@click.pass_context
def treatments_latest(ctx: click.Context, count: int) -> None:
    conn = _conn(ctx)
    _require_url(conn)
    res = treatments_mod.latest(count=count, conn=conn)
    ctx.obj["session"]["last_fetched"]["treatments"] = res
    if _is_json(ctx):
        _emit(ctx, res)
    else:
        click.echo("  created_at                    type               detail")
        for t in res:
            click.echo(_format_treatment_row(t))


@treatments_grp.command("list")
@click.option("--count", default=50, type=int)
@click.option("--event-type", default=None)
@click.option("--from", "date_gte", default=None)
@click.option("--to", "date_lte", default=None)
@click.option(
    "--find",
    "find_pairs",
    multiple=True,
    help="Mongo-style server filter KEY=VALUE or KEY[$op]=VALUE (repeatable), "
    'e.g. --find "eventType=Meal Bolus" --find "carbs[$gte]=30"',
)
@click.pass_context
def treatments_list(
    ctx: click.Context,
    count: int,
    event_type: str | None,
    date_gte: str | None,
    date_lte: str | None,
    find_pairs: tuple[str, ...],
) -> None:
    conn = _conn(ctx)
    _require_url(conn)
    try:
        find = query_mod.parse_find(find_pairs)
    except ValueError as exc:
        raise click.ClickException(f"invalid --find: {exc}") from exc
    res = treatments_mod.list_treatments(
        conn=conn,
        count=count,
        event_type=event_type,
        date_gte=date_gte,
        date_lte=date_lte,
        find=find,
    )
    ctx.obj["session"]["last_fetched"]["treatments"] = res
    if _is_json(ctx):
        _emit(ctx, res)
    else:
        click.echo(f"  {len(res)} treatments")
        for t in res:
            click.echo(_format_treatment_row(t))


@treatments_grp.command("get")
@click.argument("spec")
@click.pass_context
def treatments_get(ctx: click.Context, spec: str) -> None:
    conn = _conn(ctx)
    _require_url(conn)
    res = treatments_mod.get_treatment(spec, conn=conn)
    _emit(ctx, res)


@treatments_grp.command("add")
@click.option("--event-type", required=True, help="e.g. 'Meal Bolus', 'BG Check', 'Site Change'")
@click.option("--carbs", type=float, default=None)
@click.option("--insulin", type=float, default=None)
@click.option("--glucose", type=float, default=None)
@click.option("--glucose-type", default=None, type=click.Choice(["Finger", "Sensor", "Manual"]))
@click.option("--notes", default=None)
@click.option("--entered-by", default="cli-anything-nightscout")
@click.option("--created-at", default=None, help="ISO timestamp (default: now)")
@click.option("--duration", type=float, default=None, help="Duration in minutes (event-dependent)")
@click.option("--pre-bolus", type=int, default=None, help="Pre-bolus lead time in minutes")
@click.option("--reason", default=None, help="Free-text reason (used by loop event types)")
@click.option(
    "--field",
    "fields",
    multiple=True,
    metavar="KEY=VALUE",
    help="Extra Care Portal field, repeatable (e.g. --field targetTop=120). "
    "Values are coerced to int/float/bool/null when they look like one.",
)
@click.pass_context
def treatments_add(
    ctx: click.Context,
    event_type: str,
    carbs: float | None,
    insulin: float | None,
    glucose: float | None,
    glucose_type: str | None,
    notes: str | None,
    entered_by: str,
    created_at: str | None,
    duration: float | None,
    pre_bolus: int | None,
    reason: str | None,
    fields: tuple[str, ...],
) -> None:
    """Post a treatment record.

    For event types with structured semantics (Temp Basal, Temporary Target,
    Profile Switch, Combo Bolus) prefer the dedicated verbs — they validate
    the field combinations. Use `--field` here for anything else.
    """
    conn = _conn(ctx)
    _require_url(conn)
    extra = _parse_field_pairs(fields)
    if duration is not None:
        extra["duration"] = duration
    if pre_bolus is not None:
        extra["preBolus"] = pre_bolus
    if reason is not None:
        extra["reason"] = reason
    if event_type not in treatments_mod.KNOWN_EVENT_TYPES:
        click.echo(
            f"  ⚠ '{event_type}' is not a known Care Portal event type; the server will "
            f"store it but plugins may ignore it. See `treatments event-types`.",
            err=True,
        )
    if _dry_run_block(
        ctx,
        "POST /treatments.json",
        payload={
            "eventType": event_type,
            "carbs": carbs,
            "insulin": insulin,
            "glucose": glucose,
            "glucoseType": glucose_type,
            "notes": notes,
            **extra,
        },
    ):
        return
    try:
        res = treatments_mod.add_treatment(
            event_type=event_type,
            carbs=carbs,
            insulin=insulin,
            glucose=glucose,
            glucose_type=glucose_type,
            notes=notes,
            entered_by=entered_by,
            created_at=created_at,
            extra=extra or None,
            conn=conn,
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    _maybe_save_session(ctx, action="treatments.add", detail=event_type)
    _emit(ctx, res, human=f"posted treatment: {event_type}")


@treatments_grp.command("delete")
@click.argument("spec")
@click.option(
    "--yes",
    is_flag=True,
    default=False,
    help="Skip the interactive confirmation (required for scripted use).",
)
@click.pass_context
def treatments_delete(ctx: click.Context, spec: str, yes: bool) -> None:
    if not _confirm(ctx, f"Delete treatment {spec}?", yes=yes):
        raise click.ClickException("aborted")
    conn = _conn(ctx)
    _require_url(conn)
    if _dry_run_block(ctx, f"DELETE /treatments/{spec}"):
        return
    res = treatments_mod.delete_treatment(spec, conn=conn)
    _maybe_save_session(ctx, action="treatments.delete", detail=spec)
    _emit(ctx, res, human=f"deleted {spec}")


# ─── profile ───────────────────────────────────────────────────────────────


@cli.group("profile")
def profile_grp() -> None:
    """Profile records (basal/ratio/sensitivity)."""


@profile_grp.command("active")
@click.pass_context
def profile_active(ctx: click.Context) -> None:
    """Return the active named profile body (basal / carbratio / sens / targets).

    This is what most callers actually want — the inner profile body, not the
    wrapper record. Use `profile current` for the full wrapper.
    """
    conn = _conn(ctx)
    _require_url(conn)
    body = profile_mod.current_store(conn=conn)
    if body is None:
        _emit(ctx, {}, human="no active profile found")
        return
    if _is_json(ctx):
        _emit(ctx, body)
    else:
        click.echo("Active profile:")
        if "basal" in body:
            click.echo(f"  basal slots:     {len(body['basal'])}")
        if "carbratio" in body:
            click.echo(f"  carbratio slots: {len(body['carbratio'])}")
        if "sens" in body:
            click.echo(f"  sens slots:      {len(body['sens'])}")
        if "target_low" in body:
            click.echo(f"  target_low slots: {len(body['target_low'])}")
        if "target_high" in body:
            click.echo(f"  target_high slots: {len(body['target_high'])}")
        if "dia" in body:
            click.echo(f"  DIA: {body['dia']}h")
        if "timezone" in body:
            click.echo(f"  timezone: {body['timezone']}")


@profile_grp.command("current")
@click.pass_context
def profile_current(ctx: click.Context) -> None:
    conn = _conn(ctx)
    _require_url(conn)
    res = profile_mod.current(conn=conn)
    _emit(ctx, res or {})


@profile_grp.command("list")
@click.pass_context
def profile_list(ctx: click.Context) -> None:
    conn = _conn(ctx)
    _require_url(conn)
    res = profile_mod.list_profiles(conn=conn)
    if _is_json(ctx):
        _emit(ctx, res)
    else:
        click.echo(f"  {len(res)} profile records")
        for p in res:
            click.echo(
                f"  {p.get('startDate', p.get('created_at', '?'))}  default={p.get('defaultProfile', '?')}"
            )


def _basal_profile_store(
    conn: dict[str, Any], name: str | None = None
) -> tuple[dict[str, Any] | None, str | None]:
    """Resolve the profile body to replay basal from, plus its name.

    With ``name`` it must exist (an agent asking for "Weekend" must not
    silently get "Default"). Without one, the record's ``defaultProfile`` is
    used, falling back to a lone store entry.
    """
    record = profile_mod.current(conn=conn)
    if not record:
        return None, None
    store = record.get("store") or {}
    if name:
        body = store.get(name)
        if not isinstance(body, dict):
            available = ", ".join(sorted(store)) or "none"
            raise click.ClickException(
                f"No profile named '{name}' in the current record. Available: {available}"
            )
        return body, name
    default = record.get("defaultProfile")
    if default and isinstance(store.get(default), dict):
        return store[default], default
    if len(store) == 1:
        only_name, only_body = next(iter(store.items()))
        return (only_body if isinstance(only_body, dict) else None), only_name
    return None, default


@profile_grp.command("basal-total")
@click.option("--name", default=None, help="Named profile to read (default: the active one).")
@click.pass_context
def profile_basal_total(ctx: click.Context, name: str | None) -> None:
    """Scheduled basal U/day from the profile, with the per-slot breakdown.

    This is *scheduled* insulin — what the profile would deliver with no temp
    basals or suspends. Use `report basal` for what was actually delivered.
    A schedule that does not start at 00:00 leaves that time undefined and is
    reported as such rather than being counted as 0 U/hr.
    """
    conn = _conn(ctx)
    _require_url(conn)
    store, resolved = _basal_profile_store(conn, name)
    res = basal_mod.basal_schedule(store)
    res["profile_name"] = resolved
    if _is_json(ctx):
        _emit(ctx, res)
        return
    if not res["found"]:
        click.echo(f"  no usable basal schedule (profile={resolved or '?'})")
        for w in res["warnings"]:
            click.echo(f"  ⚠ {w}")
        return
    click.echo(f"  profile     {resolved or '?'}  (schedule tz: {res['timezone'] or 'unset'})")
    for slot in res["slots"]:
        click.echo(
            f"  {slot['start']}–{slot['end']}  {slot['rate']:>6.3f} U/hr  "
            f"{slot['duration_hours']:>5.2f}h  {slot['units']:>7.3f} U"
        )
    click.echo(
        f"  ── {res['total_units_per_day']:.3f} U/day over {res['slot_count']} slot(s); "
        f"rates {res['min_rate']:g}–{res['max_rate']:g} U/hr"
    )
    if not res["covers_full_day"]:
        click.echo(f"  ⚠ schedule covers only part of the day ({res['uncovered_minutes']} min gap)")
    for w in res["warnings"]:
        click.echo(f"  ⚠ {w}")


# ─── devicestatus ──────────────────────────────────────────────────────────


@cli.group("devicestatus")
def devicestatus_grp() -> None:
    """Pump / CGM device status snapshots."""


@devicestatus_grp.command("latest")
@click.option("--count", default=1, type=int)
@click.pass_context
def devicestatus_latest(ctx: click.Context, count: int) -> None:
    conn = _conn(ctx)
    _require_url(conn)
    res = ds_mod.latest(count=count, conn=conn)
    ctx.obj["session"]["last_fetched"]["devicestatus"] = res
    _emit(ctx, res)


@devicestatus_grp.command("list")
@click.option("--count", default=50, type=int)
@click.option("--from", "date_gte", default=None)
@click.option("--to", "date_lte", default=None)
@click.option(
    "--find",
    "find_pairs",
    multiple=True,
    help="Mongo-style server filter KEY=VALUE or KEY[$op]=VALUE (repeatable), "
    'e.g. --find "uploader.battery[$lt]=20" (dots reach nested documents)',
)
@click.pass_context
def devicestatus_list(
    ctx: click.Context,
    count: int,
    date_gte: str | None,
    date_lte: str | None,
    find_pairs: tuple[str, ...],
) -> None:
    conn = _conn(ctx)
    _require_url(conn)
    try:
        find = query_mod.parse_find(find_pairs)
    except ValueError as exc:
        raise click.ClickException(f"invalid --find: {exc}") from exc
    res = ds_mod.list_devicestatus(
        conn=conn, count=count, date_gte=date_gte, date_lte=date_lte, find=find
    )
    _emit(ctx, res, human=f"  {len(res)} device status records")


@devicestatus_grp.command("delete")
@click.argument("spec")
@click.option(
    "--yes",
    is_flag=True,
    default=False,
    help="Skip the interactive confirmation (required for scripted use).",
)
@click.pass_context
def devicestatus_delete(ctx: click.Context, spec: str, yes: bool) -> None:
    if not _confirm(ctx, f"Delete device status {spec}?", yes=yes):
        raise click.ClickException("aborted")
    conn = _conn(ctx)
    _require_url(conn)
    if _dry_run_block(ctx, f"DELETE /devicestatus/{spec}"):
        return
    res = ds_mod.delete_devicestatus(spec, conn=conn)
    _maybe_save_session(ctx, action="devicestatus.delete", detail=spec)
    _emit(ctx, res, human=f"deleted {spec}")


# ─── food ──────────────────────────────────────────────────────────────────


@cli.group("food")
def food_grp() -> None:
    """Food database (API v3)."""


@food_grp.command("list")
@click.option("--limit", default=100, type=int)
@click.pass_context
def food_list(ctx: click.Context, limit: int) -> None:
    conn = _conn(ctx)
    _require_url(conn)
    res = food_mod.list_food(conn=conn, limit=limit)
    if _is_json(ctx):
        _emit(ctx, res)
    else:
        click.echo(f"  {len(res)} food items")
        for f in res:
            click.echo(
                f"  {f.get('food', '?'):<30} {f.get('carbs', '?')}g carbs / {f.get('portion', '?')} {f.get('unit', '')}"
            )


# ─── activity ──────────────────────────────────────────────────────────────


@cli.group("activity")
def activity_grp() -> None:
    """Activity / exercise records (API v3)."""


@activity_grp.command("latest")
@click.option("--count", default=1, type=int)
@click.pass_context
def activity_latest(ctx: click.Context, count: int) -> None:
    conn = _conn(ctx)
    _require_url(conn)
    res = activity_mod.latest(count=count, conn=conn)
    _emit(ctx, res, human=f"  {len(res)} activity record(s)")


@activity_grp.command("list")
@click.option("--limit", default=50, type=int)
@click.option("--event-type", default=None, help="Filter by eventType (typically 'Exercise')")
@click.option("--from", "date_gte", default=None, help="ISO date lower bound")
@click.option("--to", "date_lte", default=None, help="ISO date upper bound")
@click.pass_context
def activity_list(
    ctx: click.Context,
    limit: int,
    event_type: str | None,
    date_gte: str | None,
    date_lte: str | None,
) -> None:
    conn = _conn(ctx)
    _require_url(conn)
    res = activity_mod.list_activity(
        conn=conn,
        limit=limit,
        event_type=event_type,
        date_gte=date_gte,
        date_lte=date_lte,
    )
    _emit(ctx, res, human=f"  {len(res)} activity record(s)")


@activity_grp.command("get")
@click.argument("identifier")
@click.pass_context
def activity_get(ctx: click.Context, identifier: str) -> None:
    conn = _conn(ctx)
    _require_url(conn)
    _emit(ctx, activity_mod.get_activity(identifier, conn=conn))


@activity_grp.command("add")
@click.option("--event-type", default="Exercise", help="Activity event type (default 'Exercise')")
@click.option("--duration", type=float, default=None, help="Duration in minutes")
@click.option("--notes", default=None)
@click.option("--entered-by", default="cli-anything-nightscout")
@click.option("--created-at", default=None, help="ISO timestamp (default: now)")
@click.pass_context
def activity_add(
    ctx: click.Context,
    event_type: str,
    duration: float | None,
    notes: str | None,
    entered_by: str,
    created_at: str | None,
) -> None:
    conn = _conn(ctx)
    _require_url(conn)
    if _dry_run_block(
        ctx,
        "POST /v3/activity",
        payload={"eventType": event_type, "duration": duration, "notes": notes},
    ):
        return
    res = activity_mod.add_activity(
        event_type=event_type,
        duration=duration,
        notes=notes,
        entered_by=entered_by,
        created_at=created_at,
        conn=conn,
    )
    _maybe_save_session(
        ctx,
        action="activity.add",
        detail=f"{event_type}{f' {duration}min' if duration else ''}",
    )
    _emit(ctx, res, human=f"added activity: {event_type}")


@activity_grp.command("delete")
@click.argument("identifier")
@click.option(
    "--yes",
    is_flag=True,
    default=False,
    help="Skip the interactive confirmation (required for scripted use).",
)
@click.pass_context
def activity_delete(ctx: click.Context, identifier: str, yes: bool) -> None:
    if not _confirm(ctx, f"Delete activity {identifier}?", yes=yes):
        raise click.ClickException("aborted")
    conn = _conn(ctx)
    _require_url(conn)
    if _dry_run_block(ctx, f"DELETE /v3/activity/{identifier}"):
        return
    res = activity_mod.delete_activity(identifier, conn=conn)
    _maybe_save_session(ctx, action="activity.delete", detail=identifier)
    _emit(ctx, res, human=f"deleted activity {identifier}")


# ─── reports ───────────────────────────────────────────────────────────────


@cli.group("report")
def report_grp() -> None:
    """Computed reports from glucose entries."""


def _is_mmol_units(units: str | None) -> bool:
    return (units or "").lower() in ("mmol", "mmol/l")


def _fmt_glucose(v: Any, mmol: bool) -> str:
    """Format a glucose value in the chosen units (uses *_mmol field if available)."""
    if v is None:
        return "—"
    return f"{v} {'mmol/L' if mmol else 'mg/dL'}"


@report_grp.command("tir")
@click.option(
    "--count", default=288, type=int, help="Entries to consider (288 ≈ 24h at 5min cadence)"
)
@click.option(
    "--low", default=None, type=float, help="Low threshold (default: 70 mg/dL or 3.9 mmol/L)"
)
@click.option(
    "--high", default=None, type=float, help="High threshold (default: 180 mg/dL or 10.0 mmol/L)"
)
@click.option(
    "--units",
    "units_flag",
    default=None,
    type=click.Choice(["mg/dl", "mmol", "mmol/l"]),
    help="Override session units for this report",
)
@click.option("--from", "date_gte", default=None, help="ISO start (overrides --count)")
@click.option("--to", "date_lte", default=None)
@click.pass_context
def report_tir(
    ctx: click.Context,
    count: int,
    low: float | None,
    high: float | None,
    units_flag: str | None,
    date_gte: str | None,
    date_lte: str | None,
) -> None:
    """Time-In-Range report. Honors session units (mg/dL or mmol/L)."""
    conn = _conn(ctx)
    _require_url(conn)
    units = units_flag or conn.get("units", "mg/dl")
    if date_gte or date_lte:
        data = entries_mod.list_entries(
            conn=conn, count=10000, type_="sgv", date_gte=date_gte, date_lte=date_lte
        )
        _warn_truncation(data, limit=10000, ctx=ctx)
    else:
        data = entries_mod.latest(count=count, conn=conn)
    res = report_mod.time_in_range(data, low=low, high=high, units=units, input_units="mg/dl")
    if _is_json(ctx):
        _emit(ctx, res)
    else:
        u = "mmol/L" if _is_mmol_units(units) else "mg/dL"
        lo = res["low_threshold"]
        hi = res["high_threshold"]
        click.echo(f"  readings: {res['total_readings']}")
        click.echo(
            f"  TIR ({lo}–{hi} {u}): {res['tir_pct']}%   ({res.get('in_range_count', '?')} readings)"
        )
        click.echo(
            f"  TBR (<{lo} {u}):           {res['tbr_pct']}%   ({res.get('below_count', '?')} readings)"
        )
        click.echo(
            f"  TAR (>{hi} {u}):           {res['tar_pct']}%   ({res.get('above_count', '?')} readings)"
        )


@report_grp.command("summary")
@click.option("--count", default=288, type=int)
@click.option(
    "--units",
    "units_flag",
    default=None,
    type=click.Choice(["mg/dl", "mmol", "mmol/l"]),
    help="Override session units",
)
@click.option("--from", "date_gte", default=None)
@click.option("--to", "date_lte", default=None)
@click.pass_context
def report_summary(
    ctx: click.Context,
    count: int,
    units_flag: str | None,
    date_gte: str | None,
    date_lte: str | None,
) -> None:
    conn = _conn(ctx)
    _require_url(conn)
    units = units_flag or conn.get("units", "mg/dl")
    mmol = _is_mmol_units(units)
    if date_gte or date_lte:
        data = entries_mod.list_entries(
            conn=conn, count=10000, type_="sgv", date_gte=date_gte, date_lte=date_lte
        )
        _warn_truncation(data, limit=10000, ctx=ctx)
    else:
        data = entries_mod.latest(count=count, conn=conn)
    res = report_mod.summary(data, units=units, input_units="mg/dl")
    if _is_json(ctx):
        _emit(ctx, res)
    else:
        mean = res.get("mean_mmol") if mmol else res.get("mean_mgdl")
        stdev = res.get("stdev_mmol") if mmol else res.get("stdev_mgdl")
        mn = res.get("min_mmol") if mmol else res.get("min_mgdl")
        mx = res.get("max_mmol") if mmol else res.get("max_mgdl")
        click.echo(f"  count: {res['count']}")
        click.echo(f"  mean:  {_fmt_glucose(mean, mmol)}")
        click.echo(f"  stdev: {_fmt_glucose(stdev, mmol)}")
        click.echo(f"  min:   {_fmt_glucose(mn, mmol)}")
        click.echo(f"  max:   {_fmt_glucose(mx, mmol)}")
        click.echo(f"  CV:    {res['cv_pct']}%")
        click.echo(f"  GMI:   {res['gmi_pct']}% (est. A1C)")


# ─── v2.13.0: report distribution — the window-wide glucose histogram ──────


@report_grp.command("distribution")
@click.option("--days", default=14, type=int, help="Look-back window in days (default 14)")
@click.option("--from", "date_gte", default=None, help="ISO start (overrides --days)")
@click.option("--to", "date_lte", default=None, help="ISO end")
@click.option(
    "--low", default=None, type=float, help="Low threshold (default: 70 mg/dL or 3.9 mmol/L)"
)
@click.option(
    "--high", default=None, type=float, help="High threshold (default: 180 mg/dL or 10.0 mmol/L)"
)
@click.option(
    "--units",
    "units_flag",
    default=None,
    type=click.Choice(["mg/dl", "mmol", "mmol/l"]),
    help="Override session units for this report",
)
@click.option(
    "--bin-width",
    default=40.0,
    type=float,
    help="Histogram bin width in mg/dL (default 40; 0–400 mg/dL floor/ceiling)",
)
@click.pass_context
def report_distribution(
    ctx: click.Context,
    days: int,
    date_gte: str | None,
    date_lte: str | None,
    low: float | None,
    high: float | None,
    units_flag: str | None,
    bin_width: float,
) -> None:
    """Full glucose distribution: percentiles + fixed-edge histogram.

    `report tir` collapses a window into three band percentages and
    `report agp` splits percentiles by hour of day; this one answers
    "what is the SHAPE of my glucose over the whole window?" — global
    percentiles (p1–p99, linear-interpolated) plus a histogram over fixed
    40 mg/dL edges so two windows are directly comparable. The band split
    from the same thresholds rides along under `ranges`.
    """
    conn = _conn(ctx)
    _require_url(conn)
    units = units_flag or conn.get("units", "mg/dl")
    mmol = _is_mmol_units(units)
    data, iso_s, iso_e = _entries_window(
        ctx, conn, days=days, date_gte=date_gte, date_lte=date_lte, type_="sgv"
    )
    res = report_mod.distribution(
        data,
        low=low,
        high=high,
        units=units,
        input_units="mg/dl",
        bin_width_mgdl=bin_width,
    )
    if _is_json(ctx):
        _emit(ctx, res)
        return
    u = "mmol/L" if mmol else "mg/dL"
    if not res.get("found"):
        click.echo(f"  no sgv readings between {iso_s[:10]} and {iso_e[:10]} in the {u} window")
        click.echo("  (empty CGM window — distribution is not computed, not zero)")
        return
    click.echo(
        f"  window: {iso_s[:10]} … {iso_e[:10]}   readings: {res['count']}"
        f"  (first {str(res.get('first_reading_at', '?'))[:19]}, last {str(res.get('last_reading_at', '?'))[:19]})"
    )
    mean = res.get("mean_mmol") if mmol else res.get("mean_mgdl")
    stdev = res.get("stdev_mmol") if mmol else res.get("stdev_mgdl")
    mn = res.get("min_mmol") if mmol else res.get("min_mgdl")
    mx = res.get("max_mmol") if mmol else res.get("max_mgdl")
    click.echo(f"  mean {_fmt_glucose(mean, mmol)}  stdev {_fmt_glucose(stdev, mmol)}")
    click.echo(f"  min  {_fmt_glucose(mn, mmol)}  max  {_fmt_glucose(mx, mmol)}")
    click.echo(f"  CV {res['cv_pct']}%   GMI {res['gmi_pct']}% (est. A1C)")
    p = res.get("percentile_mmol") if mmol else res.get("percentile_mgdl")
    order = [f"p{n}" for n in sorted(int(k[1:]) for k in p)]
    click.echo("  " + "  ".join(f"{k} {p[k]:g}" for k in order) + f"  ({u})")
    iqr = res.get("iqr_mmol") if mmol else res.get("iqr_mgdl")
    click.echo(f"  IQR: {iqr:g} {u}")
    r = res["ranges"]
    lo, hi = r["low_threshold"], r["high_threshold"]
    click.echo(
        f"  ranges ({lo:g}–{hi:g} {u}):  in {r['tir_pct']}%  below {r['tbr_pct']}%  above {r['tar_pct']}%"
    )
    click.echo(f"  bins ({bin_width:g} mg/dL edges):")
    for b in res["bins"]:
        if not b["count"]:
            continue
        bar = "#" * max(1, round(b["pct"] / 2.5))
        click.echo(f"    {b['label']:<18s} {b['count']:>5d}  {b['pct']:>6.2f}%  {bar}")


@report_grp.command("gmi")
@click.option("--count", default=288, type=int)
@click.option("--units", "units_flag", default=None, type=click.Choice(["mg/dl", "mmol", "mmol/l"]))
@click.pass_context
def report_gmi(ctx: click.Context, count: int, units_flag: str | None) -> None:
    """Glucose Management Indicator (estimated A1C)."""
    conn = _conn(ctx)
    _require_url(conn)
    units = units_flag or conn.get("units", "mg/dl")
    mmol = _is_mmol_units(units)
    data = entries_mod.latest(count=count, conn=conn)
    res = report_mod.gmi(data, units=units, input_units="mg/dl")
    if _is_json(ctx):
        _emit(ctx, res)
    else:
        mean = res.get("mean_mmol") if mmol else res.get("mean_mgdl")
        click.echo(f"  count: {res['count']}")
        click.echo(f"  mean:  {_fmt_glucose(mean, mmol)}")
        click.echo(f"  GMI:   {res['gmi_pct']}%")


@report_grp.command("daily")
@click.option("--count", default=2016, type=int, help="Default 2016 ≈ 7 days at 5min cadence")
@click.option("--units", "units_flag", default=None, type=click.Choice(["mg/dl", "mmol", "mmol/l"]))
@click.option("--from", "date_gte", default=None)
@click.option("--to", "date_lte", default=None)
@click.option(
    "--tz",
    "tz_name",
    default=None,
    help="Day-boundary timezone (default: local system tz). "
    "IANA name, e.g. 'Europe/London' or 'UTC'.",
)
@click.pass_context
def report_daily(
    ctx: click.Context,
    count: int,
    units_flag: str | None,
    date_gte: str | None,
    date_lte: str | None,
    tz_name: str | None,
) -> None:
    """Per-day glucose stats."""
    conn = _conn(ctx)
    _require_url(conn)
    units = units_flag or conn.get("units", "mg/dl")
    mmol = _is_mmol_units(units)
    tz = tz_name or _default_tz_name()
    if date_gte or date_lte:
        data = entries_mod.list_entries(
            conn=conn, count=10000, type_="sgv", date_gte=date_gte, date_lte=date_lte
        )
        _warn_truncation(data, limit=10000, ctx=ctx)
    else:
        data = entries_mod.latest(count=count, conn=conn)
    res = report_mod.daily(data, units=units, input_units="mg/dl", tz=tz)
    if _is_json(ctx):
        _emit(ctx, res)
    else:
        u = "mmol" if mmol else "mg/dL"
        click.echo(f"  date         count   mean({u})   min   max   TIR%")
        for r in res:
            mean = r.get("mean_mmol") if mmol else r.get("mean_mgdl")
            mn = r.get("min_mmol") if mmol else r.get("min_mgdl")
            mx = r.get("max_mmol") if mmol else r.get("max_mgdl")
            click.echo(
                f"  {r['date']}   {r['count']:>5}   {mean!s:>5}     {mn!s:>5}  {mx!s:>5}   {r['tir_pct']:>5}"
            )


# ─── v2.14.0: report intraday — the day × hour glucose heatmap ─────────────


@report_grp.command("intraday")
@click.option("--days", default=7, type=int, help="Window size in days (default 7)")
@click.option("--units", "units_flag", default=None, type=click.Choice(["mg/dl", "mmol", "mmol/l"]))
@click.option("--from", "date_gte", default=None, help="ISO date lower bound (overrides --days)")
@click.option("--to", "date_lte", default=None)
@click.option(
    "--tz",
    "tz_name",
    default=None,
    help="Day-boundary AND hour-bucket timezone (default: local system tz). "
    "IANA name, e.g. 'Europe/London' or 'UTC'.",
)
@click.option("--low", type=float, default=None, help="In-range lower threshold (display units)")
@click.option("--high", type=float, default=None, help="In-range upper threshold (display units)")
@click.pass_context
def report_intraday(
    ctx: click.Context,
    days: int,
    units_flag: str | None,
    date_gte: str | None,
    date_lte: str | None,
    tz_name: str | None,
    low: float | None,
    high: float | None,
) -> None:
    """Day × hour mean-glucose heatmap — the Intraday / day-to-day view.

    `report agp` collapses every day into one hourly profile and
    `report daily` collapses every day into one row of totals; neither
    keeps day and hour together, so "every day around 15:00 I blow
    through 250" is invisible to both. This keeps them apart: one row per
    day, one cell per hour with readings, each cell with mean glucose and
    the in-range split at the 70/180 band.
    """
    from datetime import datetime, timedelta, timezone

    conn = _conn(ctx)
    _require_url(conn)
    units = units_flag or conn.get("units", "mg/dl")
    mmol = _is_mmol_units(units)
    tz = tz_name or _default_tz_name()

    if not date_gte and not date_lte:
        end = datetime.now(timezone.utc)
        start = end - timedelta(days=days)
        date_gte = start.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        date_lte = end.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    data = entries_mod.list_entries(
        conn=conn, count=100000, type_="sgv", date_gte=date_gte, date_lte=date_lte
    )
    _warn_truncation(data, limit=100000, ctx=ctx)
    # Nightscout stores sgv in mg/dL; honor that explicitly.
    res = report_mod.intraday_grid(
        data, units=units, input_units="mg/dl", tz=tz, low=low, high=high
    )
    if _is_json(ctx):
        _emit(ctx, res)
    else:
        u = "mmol/L" if mmol else "mg/dL"
        click.echo(
            f"  intraday — {res['total_readings']} readings across "
            f"{len(res['days'])} days, day × hour mean ({u})"
        )
        if not res["found"]:
            click.echo("  no glucose readings in the window")
            return
        click.echo(f"  {'date':<14s}" + "".join(f"{h:>6d}" for h in range(24)) + "  TIR%")
        for d in res["days"]:
            by_hour = {c["hour"]: c for c in d["cells"]}
            row = f"  {d['date']:<14s}"
            for h in range(24):
                c = by_hour.get(h)
                val = (
                    c.get("mean_mmol")
                    if c is not None and mmol
                    else (c.get("mean_mgdl") if c is not None else None)
                )
                row += f"{val!s:>6}" if val is not None else f"{'—':>6}"
            click.echo(row)
        click.echo(
            f"\n  values in {u}; each column is the mean glucose for that "
            "hour of that day; — = no readings"
        )


@report_grp.command("agp")
@click.option("--days", default=14, type=int, help="Window size in days (default 14)")
@click.option("--units", "units_flag", default=None, type=click.Choice(["mg/dl", "mmol", "mmol/l"]))
@click.option("--from", "date_gte", default=None, help="ISO date lower bound (overrides --days)")
@click.option("--to", "date_lte", default=None)
@click.option(
    "--tz",
    "tz_name",
    default=None,
    help="Hour-of-day timezone (default: local system tz). "
    "IANA name, e.g. 'Europe/London' or 'UTC'.",
)
@click.pass_context
def report_agp(
    ctx: click.Context,
    days: int,
    units_flag: str | None,
    date_gte: str | None,
    date_lte: str | None,
    tz_name: str | None,
) -> None:
    """Ambulatory Glucose Profile — percentiles per hour-of-day.

    Surfaces dawn-phenomenon, mealtime spikes, and overnight stability across
    the window. Standard clinic-report shape.
    """
    from datetime import datetime, timedelta, timezone

    conn = _conn(ctx)
    _require_url(conn)
    units = units_flag or conn.get("units", "mg/dl")
    mmol = _is_mmol_units(units)
    tz = tz_name or _default_tz_name()

    if not date_gte and not date_lte:
        end = datetime.now(timezone.utc)
        start = end - timedelta(days=days)
        date_gte = start.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        date_lte = end.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    data = entries_mod.list_entries(
        conn=conn,
        count=100000,
        type_="sgv",
        date_gte=date_gte,
        date_lte=date_lte,
    )
    _warn_truncation(data, limit=100000, ctx=ctx)
    # Nightscout stores sgv in mg/dL; honor that explicitly.
    rows = report_mod.hourly_pattern(
        data,
        units=units,
        input_units="mg/dl",
        tz=tz,
    )
    if _is_json(ctx):
        _emit(ctx, {"window_days": days, "rows": rows})
    else:
        u = "mmol/L" if mmol else "mg/dL"
        click.echo(f"  AGP — {sum(r['count'] for r in rows)} readings over {days} days")
        click.echo("  hour  count   p10    p25   p50   p75   p90    mean   TIR%")
        for r in rows:
            if r["count"] == 0:
                click.echo(f"  {r['hour']:>2d}h     0    —     —     —     —     —      —       —")
                continue
            if mmol:
                p10 = r["p10_mmol"]
                p25 = r["p25_mmol"]
                p50 = r["p50_mmol"]
                p75 = r["p75_mmol"]
                p90 = r["p90_mmol"]
                mean = r["mean_mmol"]
            else:
                p10 = r["p10_mgdl"]
                p25 = r["p25_mgdl"]
                p50 = r["p50_mgdl"]
                p75 = r["p75_mgdl"]
                p90 = r["p90_mgdl"]
                mean = r["mean_mgdl"]
            click.echo(
                f"  {r['hour']:>2d}h  {r['count']:>4d}   {p10:>4}  {p25:>4}  {p50:>4}  {p75:>4}  {p90:>4}   {mean:>5}   {r['tir_pct']:>5}"
            )
        click.echo(f"\n  values in {u}; p50 = median, IQR = p25–p75")


@report_grp.command("hypos")
@click.option("--days", default=14, type=int, help="Window size in days (default 14)")
@click.option(
    "--threshold", default=None, type=float, help="Hypo threshold (default: 70 mg/dL or 3.9 mmol/L)"
)
@click.option(
    "--min-duration", default=15, type=int, help="Minimum event duration in minutes (default 15)"
)
@click.option("--units", "units_flag", default=None, type=click.Choice(["mg/dl", "mmol", "mmol/l"]))
@click.option("--from", "date_gte", default=None, help="ISO date lower bound (overrides --days)")
@click.option("--to", "date_lte", default=None)
@click.pass_context
def report_hypos(
    ctx: click.Context,
    days: int,
    threshold: float | None,
    min_duration: int,
    units_flag: str | None,
    date_gte: str | None,
    date_lte: str | None,
) -> None:
    """Distinct hypoglycemic events (sustained dips below threshold).

    Different from `report tir`'s TBR% — this counts EVENTS (≥ min_duration
    minutes below threshold) rather than raw readings, per Battelino 2019.
    Each event reports duration, min glucose, and Level 1 / Level 2 class.
    """
    from datetime import datetime, timedelta, timezone

    conn = _conn(ctx)
    _require_url(conn)
    units = units_flag or conn.get("units", "mg/dl")
    mmol = _is_mmol_units(units)

    if not date_gte and not date_lte:
        end = datetime.now(timezone.utc)
        start = end - timedelta(days=days)
        date_gte = start.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        date_lte = end.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    data = entries_mod.list_entries(
        conn=conn,
        count=100000,
        type_="sgv",
        date_gte=date_gte,
        date_lte=date_lte,
    )
    _warn_truncation(data, limit=100000, ctx=ctx)
    evts = report_mod.hypo_events(
        data,
        threshold=threshold,
        min_duration_min=min_duration,
        units=units,
        input_units="mg/dl",
    )
    if _is_json(ctx):
        _emit(ctx, {"window_days": days, "events": evts})
    else:
        u = "mmol/L" if mmol else "mg/dL"
        click.echo(f"  {len(evts)} hypo event(s) ≥{min_duration}min over {days} days")
        if not evts:
            return
        l1 = sum(1 for e in evts if e["level"] == "level_1")
        l2 = sum(1 for e in evts if e["level"] == "level_2")
        total_min = sum(e["duration_min"] for e in evts)
        longest = max(evts, key=lambda e: e["duration_min"])
        click.echo(f"  Level 1: {l1}   Level 2: {l2}   Total time hypo: {total_min:.0f} min")
        click.echo(
            f"  Longest event: {longest['duration_min']:.0f}min "
            f"(min {longest.get('min_mmol' if mmol else 'min_mgdl')} {u})"
        )
        click.echo("")
        click.echo(f"  {'when':<22s} {'dur':>6s}  {'min':>5s}  level")
        for e in evts:
            mn = e.get("min_mmol") if mmol else e.get("min_mgdl")
            click.echo(
                f"  {e['start'][:19]:<22s} {e['duration_min']:>4.0f}m  {mn:>5}  {e['level']}"
            )


# ─── report: NEW v2 — MAGE / risk / day-of-week ────────────────────────────


@report_grp.command("mage")
@click.option("--days", default=14, type=int)
@click.option("--units", "units_flag", default=None, type=click.Choice(["mg/dl", "mmol", "mmol/l"]))
@click.pass_context
def report_mage(ctx: click.Context, days: int, units_flag: str | None) -> None:
    """Mean Amplitude of Glycemic Excursions (Service 1970)."""
    from datetime import datetime, timedelta, timezone

    conn = _conn(ctx)
    _require_url(conn)
    units = units_flag or conn.get("units", "mg/dl")
    mmol = _is_mmol_units(units)
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    data = entries_mod.list_entries(
        conn=conn,
        count=100000,
        type_="sgv",
        date_gte=start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        date_lte=end.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
    )
    res = report_mod.mage(data, units=units, input_units="mg/dl")
    if _is_json(ctx):
        _emit(ctx, res)
    else:
        u = "mmol/L" if mmol else "mg/dL"
        v = res.get("mage_mmol") if mmol else res.get("mage_mgdl")
        click.echo(f"  MAGE ({days}d): {v if v is not None else '—'} {u}")
        click.echo(f"  Excursions counted: {res.get('count_excursions', 0)}")


@report_grp.command("risk")
@click.option("--days", default=14, type=int)
@click.pass_context
def report_risk(ctx: click.Context, days: int) -> None:
    """Kovatchev LBGI / HBGI risk indices."""
    from datetime import datetime, timedelta, timezone

    conn = _conn(ctx)
    _require_url(conn)
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    data = entries_mod.list_entries(
        conn=conn,
        count=100000,
        type_="sgv",
        date_gte=start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        date_lte=end.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
    )
    res = report_mod.risk_indices(data, units="mg/dl")
    if _is_json(ctx):
        _emit(ctx, res)
    else:
        click.echo(f"  LBGI: {res['lbgi']:.2f}  ({res['lbgi_risk']})  — hypoglycemia risk")
        click.echo(f"  HBGI: {res['hbgi']:.2f}  ({res['hbgi_risk']})  — hyperglycemia risk")
        click.echo(f"  Readings: {res['count']}")


@report_grp.command("by-weekday")
@click.option("--days", default=14, type=int)
@click.option("--units", "units_flag", default=None, type=click.Choice(["mg/dl", "mmol", "mmol/l"]))
@click.option(
    "--tz", "tz_name", default=None, help="Weekday-boundary timezone (default: local system tz)."
)
@click.pass_context
def report_by_weekday(
    ctx: click.Context, days: int, units_flag: str | None, tz_name: str | None
) -> None:
    """Per-weekday TIR / mean / TBR / TAR."""
    from datetime import datetime, timedelta, timezone

    conn = _conn(ctx)
    _require_url(conn)
    units = units_flag or conn.get("units", "mg/dl")
    mmol = _is_mmol_units(units)
    tz = tz_name or _default_tz_name()
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    data = entries_mod.list_entries(
        conn=conn,
        count=100000,
        type_="sgv",
        date_gte=start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        date_lte=end.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
    )
    rows = report_mod.day_of_week(data, units=units, input_units="mg/dl", tz=tz)
    if _is_json(ctx):
        _emit(ctx, rows)
    else:
        click.echo("  day   #     mean   TIR%   TBR%   TAR%")
        for r in rows:
            mean = r.get("mean_mmol") if mmol else r.get("mean_mgdl")
            click.echo(
                f"  {r['weekday']:<5s} {r['count']:>4d}  {mean!s:>5}  {r['tir_pct']:>5.1f}  {r['tbr_pct']:>5.2f}  {r['tar_pct']:>5.1f}"
            )


# ─── report: excursions ────────────────────────────────────────────────────


@report_grp.command("excursions")
@click.option("--days", default=14, type=int)
@click.option("--window-min", default=120, type=int)
@click.option("--units", "units_flag", default=None, type=click.Choice(["mg/dl", "mmol", "mmol/l"]))
@click.pass_context
def report_excursions(
    ctx: click.Context, days: int, window_min: int, units_flag: str | None
) -> None:
    """Post-meal glucose responses paired with the meal/bolus that drove them."""
    from datetime import datetime, timedelta, timezone

    conn = _conn(ctx)
    _require_url(conn)
    units = units_flag or conn.get("units", "mg/dl")
    mmol = _is_mmol_units(units)
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    iso_s = start.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    iso_e = end.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    sgvs = entries_mod.list_entries(
        conn=conn, count=100000, type_="sgv", date_gte=iso_s, date_lte=iso_e
    )
    txs = treatments_mod.list_treatments(conn=conn, count=10000, date_gte=iso_s, date_lte=iso_e)
    rows = excursions_mod.postprandial_responses(
        sgvs,
        txs,
        window_min=window_min,
        units=units,
        input_units="mg/dl",
    )
    if _is_json(ctx):
        _emit(ctx, rows)
    else:
        click.echo(f"  {len(rows)} qualifying meals over {days}d, {window_min}min window")
        click.echo(
            f"  {'when':<19s} {'carbs':>5s} {'ins':>5s} {'base':>5s} {'peak':>5s} {'Δ':>5s} {'ttp':>5s} {'ICR':>5s}"
        )
        for r in rows[:50]:
            base = r.get("baseline_mmol") if mmol else r.get("baseline_mgdl")
            peak = r.get("peak_mmol") if mmol else r.get("peak_mgdl")
            delta = r.get("delta_mmol") if mmol else r.get("delta_mgdl")
            icr = r.get("ICR_effective_g_per_u")
            click.echo(
                f"  {r['created_at'][:19]:<19s} {r.get('carbs', '?')!s:>5} {r.get('insulin', '?')!s:>5} {base!s:>5} {peak!s:>5} {delta!s:>5} {r.get('time_to_peak_min', '?')!s:>5} {str(icr) if icr is not None else '—':>5}"
            )


@report_grp.command("excursions-by-hour")
@click.option("--days", default=14, type=int)
@click.option("--units", "units_flag", default=None, type=click.Choice(["mg/dl", "mmol", "mmol/l"]))
@click.option(
    "--tz", "tz_name", default=None, help="Hour-of-day timezone (default: local system tz)."
)
@click.pass_context
def report_excursions_by_hour(
    ctx: click.Context, days: int, units_flag: str | None, tz_name: str | None
) -> None:
    """Mean post-meal Δglucose / ICR by hour-of-day."""
    from datetime import datetime, timedelta, timezone

    conn = _conn(ctx)
    _require_url(conn)
    units = units_flag or conn.get("units", "mg/dl")
    tz = tz_name or _default_tz_name()
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    iso_s = start.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    iso_e = end.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    sgvs = entries_mod.list_entries(
        conn=conn, count=100000, type_="sgv", date_gte=iso_s, date_lte=iso_e
    )
    txs = treatments_mod.list_treatments(conn=conn, count=10000, date_gte=iso_s, date_lte=iso_e)
    rows = excursions_mod.postprandial_responses(sgvs, txs, units=units, input_units="mg/dl")
    summ = excursions_mod.excursion_summary(rows, bucket="hour", tz=tz)
    if _is_json(ctx):
        _emit(ctx, summ)
    else:
        mmol_mode = _is_mmol_units(units)
        click.echo("  hour  meals  mean_baseline  mean_peak  mean_Δ  mean_ICR(g/U)")
        for r in summ:
            if mmol_mode:
                base = r.get("mean_baseline_mmol", r.get("mean_baseline_mgdl"))
                peak = r.get("mean_peak_mmol", r.get("mean_peak_mgdl"))
                delta = r.get("mean_delta_mmol", r.get("mean_delta_mgdl"))
            else:
                base = r.get("mean_baseline_mgdl")
                peak = r.get("mean_peak_mgdl")
                delta = r.get("mean_delta_mgdl")
            icr = r.get("mean_ICR_effective_g_per_u")
            click.echo(
                f"  {r.get('hour', '?'):>3}h  {r.get('count', '?'):>5} {str(base) if base is not None else '—':>13} {str(peak) if peak is not None else '—':>10} {str(delta) if delta is not None else '—':>7} {str(icr) if icr is not None else '—':>13}"
            )


# ─── profile: schedule snapshot ────────────────────────────────────────────


@profile_grp.command("schedule")
@click.option(
    "--at", "at_time", default=None, help="HH:MM time of day (default: now in local time)"
)
@click.pass_context
def profile_schedule(ctx: click.Context, at_time: str | None) -> None:
    """Show active basal / carbratio / sens / target at a given time."""
    from datetime import datetime

    conn = _conn(ctx)
    _require_url(conn)
    if at_time is None:
        at_time = datetime.now().strftime("%H:%M")
    store = profile_mod.current_store(conn=conn)
    if not store:
        _emit(ctx, {}, human="no active profile found")
        return
    snap = profile_mod.schedule_snapshot(store, at_time)
    if _is_json(ctx):
        _emit(ctx, {"at": at_time, **snap})
    else:
        click.echo(f"Active profile at {at_time}:")
        for k, v in snap.items():
            click.echo(f"  {k:<13s} {v if v is not None else '—'}")


# ─── sensors ───────────────────────────────────────────────────────────────


@cli.group("sensors")
def sensors_grp() -> None:
    """CGM sensor session detection."""


@sensors_grp.command("sessions")
@click.option("--days", default=30, type=int)
@click.option("--with-stats", is_flag=True, default=False, help="Include entry counts per session")
@click.pass_context
def sensors_sessions(ctx: click.Context, days: int, with_stats: bool) -> None:
    """List sensor sessions in the recent window."""
    from datetime import datetime, timedelta, timezone

    conn = _conn(ctx)
    _require_url(conn)
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    iso_s = start.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    iso_e = end.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    txs = treatments_mod.list_treatments(conn=conn, count=10000, date_gte=iso_s, date_lte=iso_e)
    sgvs = None
    if with_stats:
        sgvs = entries_mod.list_entries(
            conn=conn, count=100000, type_="sgv", date_gte=iso_s, date_lte=iso_e
        )
    sessions = sensors_mod.sensor_sessions(txs, entries=sgvs)
    if _is_json(ctx):
        _emit(ctx, sessions)
    else:
        click.echo(f"  {len(sessions)} sensor session(s) over {days}d")
        for s in sessions:
            end_disp = s.get("end") or "(ongoing)"
            click.echo(
                f"  #{s['session_index']:>2}  {s['start'][:19]} → {end_disp[:19]:<19s}  {s['duration_days']:>5.1f}d  {s['marker_event_type']}"
                + (f"  {s.get('entries_count', 0)} entries" if with_stats else "")
            )


@sensors_grp.command("data")
@click.option("--days", default=30, type=int, help="History window in days (default 30)")
@click.option("--from", "date_gte", default=None, help="ISO lower bound (overrides --days)")
@click.option("--to", "date_lte", default=None, help="ISO upper bound (overrides --days)")
@click.option(
    "--min-readings",
    default=1,
    type=int,
    help="Hide segments with fewer readings (default 1; 0 shows empty sessions)",
)
@click.pass_context
def sensors_data(
    ctx: click.Context, days: int, date_gte: str | None, date_lte: str | None, min_readings: int
) -> None:
    """Per-sensor-session glucose segments with per-session statistics.

    Groups the CGM entries in the window by sensor session (windows between
    ``Sensor Start`` / ``Sensor Change`` treatments) and reports each
    segment's reading count, min/max/mean (mg/dL), first/last reading,
    covered span, and the standard CGM distribution bands
    (< 54, 54-69, 70-180, 181-250, > 250 mg/dL) with the in-range percent.
    Readings older than the first detected marker land in segment 0
    (``session_start: null``).
    """
    from datetime import datetime, timedelta, timezone

    conn = _conn(ctx)
    _require_url(conn)
    if date_gte and date_lte:
        iso_s, iso_e = date_gte, date_lte
    else:
        end = datetime.now(timezone.utc)
        start = end - timedelta(days=days)
        iso_s = start.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        iso_e = end.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    txs = treatments_mod.list_treatments(conn=conn, count=10000, date_gte=iso_s, date_lte=iso_e)
    sgvs = entries_mod.list_entries(
        conn=conn, count=100000, type_="sgv", date_gte=iso_s, date_lte=iso_e
    )
    sessions = sensors_mod.sensor_sessions(txs)
    segments = sensors_mod.session_segments(sgvs, sessions)
    if min_readings > 0:
        segments = [s for s in segments if s["readings"] >= min_readings]
    if _is_json(ctx):
        _emit(ctx, segments)
    else:
        click.echo(f"  {len(segments)} sensor segment(s)  window {iso_s[:19]} → {iso_e[:19]}")
        for s in segments:
            end_disp = (s.get("session_end") or "(ongoing)")[:19]
            click.echo(
                f"  #{s['session_index']:>2}  {(s.get('session_start') or '(pre-first)')[:19]:<19s}"
                f" → {end_disp:<19s}  {s['readings']:>6} readings"
            )
            if s["readings"]:
                click.echo(
                    f"      min {s['min_mgdl']:g}  max {s['max_mgdl']:g}  mean {s['mean_mgdl']:g} mg/dL"
                    f"  in-range {s['in_range_percent']:g}%"
                    f"  (severe-low {s['severe_low']} / low {s['low']} / in-range {s['in_range']}"
                    f" / high {s['high']} / very-high {s['very_high']})"
                )


@sensors_grp.command("revoke-last-change")
@click.option(
    "--max-age-hours",
    default=24.0,
    type=float,
    help="Only revoke a pair younger than this many hours (default 24).",
)
@click.option(
    "--max-pair-gap",
    "max_pair_gap_minutes",
    default=30,
    type=int,
    help="Stop and Start must be within this many minutes (default 30).",
)
@click.option(
    "--entered-by-prefix",
    default="ha-bridge",
    help="Only consider treatments whose enteredBy starts with this "
    "prefix (default 'ha-bridge'); manual events are never touched.",
)
@click.option(
    "--yes",
    is_flag=True,
    default=False,
    help="Skip the interactive confirmation (required for scripted use).",
)
@click.pass_context
def sensors_revoke_last_change(
    ctx: click.Context,
    max_age_hours: float,
    max_pair_gap_minutes: int,
    entered_by_prefix: str,
    yes: bool,
) -> None:
    """Undo the last ha-bridge Sensor Stop+Start treatment pair.

    For a double-fired bridge automation: finds the most recent
    ``Sensor Stop`` + ``Sensor Start`` pair posted by the given
    ``enteredBy`` prefix and deletes both records. Safety rails:

    * only events whose ``enteredBy`` starts with the prefix are
      considered — manual sensor events are never candidates;
    * the pair must be within ``--max-pair-gap`` minutes of each
      other and younger than ``--max-age-hours``, otherwise the
      command refuses (``found: false`` + reason in JSON);

    Respects the global ``--dry-run`` (emits the request description
    and sends nothing) and requires ``--yes`` for scripted use.
    """
    conn = _conn(ctx)
    _require_url(conn)
    if _dry_run_block(
        ctx,
        "DELETE /treatments/<last ha-bridge Sensor Stop> + "
        "DELETE /treatments/<last ha-bridge Sensor Start>",
    ):
        return
    plan = sensors_mod.plan_revoke_last_change(
        conn=conn,
        max_age_hours=max_age_hours,
        max_pair_gap_minutes=max_pair_gap_minutes,
        entered_by_prefix=entered_by_prefix,
    )
    if not plan.get("found"):
        _emit(
            ctx,
            plan,
            human=f"  nothing to revoke: {plan.get('reason')}",
        )
        return
    stop_id = (plan.get("stop") or {}).get("_id")
    start_id = (plan.get("start") or {}).get("_id")
    if not _confirm(
        ctx,
        f"Revoke {entered_by_prefix} Sensor Stop {_id_or(stop_id)} and "
        f"Sensor Start {_id_or(start_id)}?",
        yes=yes,
    ):
        raise click.ClickException("aborted")
    result = sensors_mod.execute_revoke(plan, conn=conn)
    failed = result.get("failed") or []
    if failed and not result.get("revoked"):
        # Nothing landed — report as error so callers do not assume success.
        raise click.ClickException(
            "revoke failed for all records: "
            + "; ".join(f"{f['label']}: {f.get('error')}" for f in failed)
        )
    for f in failed:
        click.echo(
            f"  ⚠ {f['label']} ({f.get('_id')}) delete failed: {f.get('error')}",
            err=True,
        )
    _maybe_save_session(ctx, action="sensors.revoke-last-change", detail=entered_by_prefix)
    _emit(
        ctx,
        result,
        human=(
            f"  revoked {len(result['revoked'])} record(s): "
            + ", ".join(f"{r['label']}={r['_id']}" for r in result["revoked"])
        ),
    )


def _id_or(value: Any) -> str:
    """Render a possibly-missing ObjectId for a confirmation prompt."""
    return value if value else "(id unknown)"


# ─── v3 generic CRUD ───────────────────────────────────────────────────────


@cli.group("v3")
def v3_grp() -> None:
    """Generic CRUD for any v3 collection."""


@v3_grp.command("list")
@click.argument("collection")
@click.option("--limit", default=100, type=int)
@click.option(
    "--sort",
    "sort",
    default=None,
    help="Sort spec, e.g. '-srvModified' (descending). Passed to v3 API.",
)
@click.option(
    "--filter",
    "filters",
    multiple=True,
    help="Field-level filter, e.g. 'eventType$eq=Meal Bolus'. "
    "Repeatable; see v3 docs for operator syntax.",
)
@click.pass_context
def v3_list_cmd(
    ctx: click.Context, collection: str, limit: int, sort: str | None, filters: tuple[str, ...]
) -> None:
    """List documents in a v3 collection.

    --filter values use the ``field$op=value`` form, e.g.
    ``date$gte=1700000000`` or ``eventType$eq=Meal Bolus``. Repeat the flag
    for multiple filters (server-side AND).
    """
    conn = _conn(ctx)
    _require_url(conn)
    filter_dict: dict[str, Any] = {}
    for raw in filters:
        if "=" not in raw:
            raise click.ClickException(f"--filter expects field$op=value, got {raw!r}")
        k, v = raw.split("=", 1)
        filter_dict[k.strip()] = v.strip()
    res = v3_mod.v3_list(collection, conn=conn, limit=limit, sort=sort, filter=filter_dict or None)
    _emit(ctx, res, human=f"  {len(res)} record(s) in '{collection}'")


@v3_grp.command("get")
@click.argument("collection")
@click.argument("identifier")
@click.pass_context
def v3_get_cmd(ctx: click.Context, collection: str, identifier: str) -> None:
    conn = _conn(ctx)
    _require_url(conn)
    _emit(ctx, v3_mod.v3_get(collection, identifier, conn=conn))


@v3_grp.command("delete")
@click.argument("collection")
@click.argument("identifier")
@click.option(
    "--yes",
    is_flag=True,
    default=False,
    help="Skip the interactive confirmation (required for scripted use).",
)
@click.pass_context
def v3_delete_cmd(ctx: click.Context, collection: str, identifier: str, yes: bool) -> None:
    if not _confirm(ctx, f"Delete {collection}/{identifier}?", yes=yes):
        raise click.ClickException("aborted")
    conn = _conn(ctx)
    _require_url(conn)
    if _dry_run_block(ctx, f"DELETE /v3/{collection}/{identifier}"):
        return
    res = v3_mod.v3_delete(collection, identifier, conn=conn)
    _maybe_save_session(ctx, action=f"v3.{collection}.delete", detail=identifier)
    _emit(ctx, res, human=f"deleted {collection}/{identifier}")


# ─── treatments: bg-check convenience ──────────────────────────────────────


@treatments_grp.command("bg-check")
@click.option("--glucose", required=True, type=float)
@click.option("--glucose-type", default="Finger", type=click.Choice(["Finger", "Sensor", "Manual"]))
@click.option("--notes", default=None)
@click.pass_context
def treatments_bg_check(
    ctx: click.Context, glucose: float, glucose_type: str, notes: str | None
) -> None:
    """Post a BG Check treatment (finger-stick / sensor read)."""
    conn = _conn(ctx)
    _require_url(conn)
    if _dry_run_block(
        ctx,
        "POST /treatments.json (BG Check)",
        payload={"glucose": glucose, "glucoseType": glucose_type, "notes": notes},
    ):
        return
    res = treatments_mod.add_bg_check(
        glucose=glucose, glucose_type=glucose_type, notes=notes, conn=conn
    )
    _maybe_save_session(ctx, action="treatments.bg_check", detail=f"{glucose} ({glucose_type})")
    _emit(ctx, res, human=f"recorded BG {glucose} ({glucose_type})")


# ─── watch (real-time, requires optional extra) ────────────────────────────


@cli.group("watch")
def watch_grp() -> None:
    """Real-time entries/treatments via socket.io (requires `pip install '.[watch]'`)."""


@watch_grp.command("entries")
@click.option("--timeout", default=None, type=float, help="Stop after this many seconds")
@click.pass_context
def watch_entries_cmd(ctx: click.Context, timeout: float | None) -> None:
    """Stream live SGV updates to stdout."""
    conn = _conn(ctx)
    _require_url(conn)

    def _cb(entry: dict) -> None:
        click.echo(
            f"[sgv] {entry.get('dateString', '?')[:19]}  sgv={entry.get('sgv', '?')}  dir={entry.get('direction', '?')}"
        )

    watch_mod.watch_entries(conn=conn, callback=_cb, timeout=timeout)


@watch_grp.command("treatments")
@click.option("--timeout", default=None, type=float)
@click.pass_context
def watch_treatments_cmd(ctx: click.Context, timeout: float | None) -> None:
    """Stream live treatment events to stdout."""
    conn = _conn(ctx)
    _require_url(conn)

    def _cb(t: dict) -> None:
        click.echo(
            f"[tx] {t.get('created_at', '?')[:19]}  {t.get('eventType', '?')}  carbs={t.get('carbs')}  ins={t.get('insulin')}"
        )

    watch_mod.watch_treatments(conn=conn, callback=_cb, timeout=timeout)


# ─── session ───────────────────────────────────────────────────────────────


@cli.group("session")
def session_grp() -> None:
    """Session state (local cache + history)."""


@session_grp.command("info")
@click.pass_context
def session_info(ctx: click.Context) -> None:
    sess = ctx.obj["session"]
    payload = {
        "name": sess.get("name"),
        "server_url": sess.get("server_url"),
        "modified": sess.get("modified", False),
        "history_count": len(sess.get("history", [])),
        "cached_entries": len(sess.get("last_fetched", {}).get("entries", [])),
        "cached_treatments": len(sess.get("last_fetched", {}).get("treatments", [])),
        "session_path": str(ctx.obj.get("session_path") or project.DEFAULT_SESSION_FILE),
    }
    _emit(ctx, payload)


@session_grp.command("save")
@click.pass_context
def session_save(ctx: click.Context) -> None:
    p = project.save_session(ctx.obj["session"], ctx.obj.get("session_path"))
    _emit(ctx, {"saved": True, "path": str(p)}, human=f"session saved → {p}")


@session_grp.command("load")
@click.argument("path", type=click.Path(exists=True, dir_okay=False))
@click.pass_context
def session_load(ctx: click.Context, path: str) -> None:
    ctx.obj["session"] = project.load_session(path)
    ctx.obj["session_path"] = path
    _emit(ctx, {"loaded": True, "path": path}, human=f"session loaded ← {path}")


@session_grp.command("clear")
@click.confirmation_option(prompt="Reset session state?")
@click.pass_context
def session_clear(ctx: click.Context) -> None:
    ctx.obj["session"] = project.new_session()
    if not ctx.obj.get("dry_run"):
        project.save_session(ctx.obj["session"], ctx.obj.get("session_path"))
    _emit(ctx, {"cleared": True}, human="session cleared")


# ─── new: helpers for v3 body parsing ──────────────────────────────────────


def _load_body(body_json: str | None, body_file: str | None) -> dict[str, Any]:
    """Resolve --body-json (literal JSON) or --body-file (path) into a dict.

    Raises ClickException if the parsed body is anything other than a dict —
    profile / devicestatus / v3 endpoints all expect a JSON object, and a
    list / scalar / null would silently corrupt the target collection.
    """
    if body_json and body_file:
        raise click.ClickException("pass either --body-json or --body-file, not both")
    if body_file:
        try:
            with open(body_file, "r", encoding="utf-8") as f:
                parsed = json.load(f)
        except json.JSONDecodeError as exc:
            raise click.ClickException(f"{body_file} is not valid JSON: {exc}") from exc
    elif body_json:
        try:
            parsed = json.loads(body_json)
        except json.JSONDecodeError as exc:
            raise click.ClickException(f"--body-json is not valid JSON: {exc}") from exc
    else:
        raise click.ClickException("missing body — use --body-json '<JSON>' or --body-file <path>")
    if not isinstance(parsed, dict):
        raise click.ClickException(
            f"body must be a JSON object (dict), got {type(parsed).__name__}. "
            f"Posting a {type(parsed).__name__} to a Nightscout document endpoint "
            f"would silently corrupt the collection."
        )
    return parsed


# ─── properties ────────────────────────────────────────────────────────────


@cli.group("properties")
def properties_grp() -> None:
    """Derived state from /api/v2/properties (IOB, COB, bgnow, loop, sensor)."""


@properties_grp.command("get")
@click.argument("names", required=False)
@click.pass_context
def properties_get(ctx: click.Context, names: str | None) -> None:
    """Fetch all properties, or a comma-separated subset (e.g. `iob,cob,loop`)."""
    conn = _conn(ctx)
    _require_url(conn)
    name_list = [n.strip() for n in names.split(",")] if names else None
    res = properties_mod.properties(conn=conn, names=name_list)
    if _is_json(ctx):
        _emit(ctx, res)
    else:
        if not res:
            click.echo("  (empty)")
            return
        iob = (res.get("iob") or {}).get("iob")
        cob = (res.get("cob") or {}).get("cob")
        bgnow = (res.get("bgnow") or {}).get("mean")
        delta = (res.get("delta") or {}).get("mean5MinsAgo")
        loop_label = ((res.get("loop") or {}).get("display") or {}).get("label")
        if iob is not None:
            click.echo(f"  IOB:    {iob}U")
        if cob is not None:
            click.echo(f"  COB:    {cob}g")
        if bgnow is not None:
            click.echo(f"  BG now: {bgnow}")
        if delta is not None:
            click.echo(f"  Δ5min:  {delta:+}")
        if loop_label:
            click.echo(f"  Loop:   {loop_label}")
        keys = ", ".join(sorted(res.keys()))
        click.echo(f"  keys:   {keys}")


# ─── v3: create / update / patch / search / history ─────────────────────────


@v3_grp.command("create")
@click.argument("collection")
@click.option("--body-json", default=None, help="Inline JSON string")
@click.option("--body-file", default=None, type=click.Path(exists=True, dir_okay=False))
@click.pass_context
def v3_create_cmd(
    ctx: click.Context, collection: str, body_json: str | None, body_file: str | None
) -> None:
    """POST a new record into a v3 collection."""
    conn = _conn(ctx)
    _require_url(conn)
    payload = _load_body(body_json, body_file)
    if _dry_run_block(ctx, f"POST /v3/{collection}", payload=payload):
        return
    res = v3_mod.v3_create(collection, payload, conn=conn)
    _maybe_save_session(ctx, action=f"v3.{collection}.create")
    _emit(ctx, res, human=f"created in {collection}")


@v3_grp.command("update")
@click.argument("collection")
@click.argument("identifier")
@click.option("--body-json", default=None)
@click.option("--body-file", default=None, type=click.Path(exists=True, dir_okay=False))
@click.pass_context
def v3_update_cmd(
    ctx: click.Context,
    collection: str,
    identifier: str,
    body_json: str | None,
    body_file: str | None,
) -> None:
    """PUT a full replacement for a v3 record."""
    conn = _conn(ctx)
    _require_url(conn)
    payload = _load_body(body_json, body_file)
    if _dry_run_block(ctx, f"PUT /v3/{collection}/{identifier}", payload=payload):
        return
    res = v3_mod.v3_update(collection, identifier, payload, conn=conn)
    _maybe_save_session(ctx, action=f"v3.{collection}.update", detail=identifier)
    _emit(ctx, res, human=f"updated {collection}/{identifier}")


@v3_grp.command("patch")
@click.argument("collection")
@click.argument("identifier")
@click.option("--body-json", default=None)
@click.option("--body-file", default=None, type=click.Path(exists=True, dir_okay=False))
@click.pass_context
def v3_patch_cmd(
    ctx: click.Context,
    collection: str,
    identifier: str,
    body_json: str | None,
    body_file: str | None,
) -> None:
    """PATCH a partial update for a v3 record."""
    conn = _conn(ctx)
    _require_url(conn)
    payload = _load_body(body_json, body_file)
    if _dry_run_block(ctx, f"PATCH /v3/{collection}/{identifier}", payload=payload):
        return
    res = v3_mod.v3_patch(collection, identifier, payload, conn=conn)
    _maybe_save_session(ctx, action=f"v3.{collection}.patch", detail=identifier)
    _emit(ctx, res, human=f"patched {collection}/{identifier}")


@v3_grp.command("search")
@click.argument("collection")
@click.option("--query", "-q", default=None, help="Regex (matched against --field columns)")
@click.option(
    "--field", "-f", multiple=True, help="Field(s) to apply --query to (default: notes,eventType)"
)
@click.option(
    "--filter",
    "raw_filter",
    multiple=True,
    help="Explicit v3 filter: key=value e.g. 'created_at$gte=2025-01-01'",
)
@click.option("--limit", default=100, type=int)
@click.option("--sort", default=None)
@click.pass_context
def v3_search_cmd(
    ctx: click.Context,
    collection: str,
    query: str | None,
    field: tuple[str, ...],
    raw_filter: tuple[str, ...],
    limit: int,
    sort: str | None,
) -> None:
    """Search a v3 collection by regex query and/or explicit filters."""
    conn = _conn(ctx)
    _require_url(conn)
    flt: dict[str, Any] = {}
    for f in raw_filter:
        if "=" not in f:
            raise click.ClickException(f"--filter expects key=value, got {f!r}")
        k, v = f.split("=", 1)
        flt[k.strip()] = v.strip()
    fields = field or ("notes", "eventType")
    res = v3_mod.v3_search(
        collection,
        conn=conn,
        query=query,
        fields=fields,
        filter=flt or None,
        limit=limit,
        sort=sort,
    )
    _emit(ctx, res, human=f"  {len(res)} match(es) in '{collection}'")


@v3_grp.command("history")
@click.argument("collection")
@click.option(
    "--since-ms", default=None, type=int, help="Epoch ms — return changes since this time"
)
@click.option("--limit", default=100, type=int)
@click.pass_context
def v3_history_cmd(ctx: click.Context, collection: str, since_ms: int | None, limit: int) -> None:
    """Fetch v3 collection mutation history (for incremental sync)."""
    conn = _conn(ctx)
    _require_url(conn)
    res = v3_mod.v3_history(collection, conn=conn, last_modified_ms=since_ms, limit=limit)
    _emit(ctx, res, human=f"  {len(res)} history entr(ies) in '{collection}'")


# ─── treatments: update ─────────────────────────────────────────────────────


@treatments_grp.command("update")
@click.argument("spec")
@click.option("--carbs", type=float, default=None)
@click.option("--insulin", type=float, default=None)
@click.option("--glucose", type=float, default=None)
@click.option("--notes", default=None)
@click.option("--event-type", default=None)
@click.option("--created-at", default=None)
@click.pass_context
def treatments_update(
    ctx: click.Context,
    spec: str,
    carbs: float | None,
    insulin: float | None,
    glucose: float | None,
    notes: str | None,
    event_type: str | None,
    created_at: str | None,
) -> None:
    """Edit a treatment record by _id (PUT /api/v1/treatments)."""
    conn = _conn(ctx)
    _require_url(conn)
    fields: dict[str, Any] = {}
    if carbs is not None:
        fields["carbs"] = carbs
    if insulin is not None:
        fields["insulin"] = insulin
    if glucose is not None:
        fields["glucose"] = glucose
    if notes is not None:
        fields["notes"] = notes
    if event_type is not None:
        fields["eventType"] = event_type
    if created_at is not None:
        fields["created_at"] = created_at
    if not fields:
        raise click.ClickException(
            "no fields to update — pass at least one of --carbs/--insulin/--glucose/--notes/--event-type/--created-at"
        )
    if _dry_run_block(ctx, f"PUT /treatments.json (_id={spec})", payload=fields):
        return
    res = treatments_mod.update_treatment(spec, fields, conn=conn)
    _maybe_save_session(ctx, action="treatments.update", detail=spec)
    _emit(ctx, res, human=f"updated treatment {spec}")


# ─── food: quickpicks / regular / add / update / delete ────────────────────


@food_grp.command("quickpicks")
@click.pass_context
def food_quickpicks(ctx: click.Context) -> None:
    """Foods flagged as quickpicks (mobile-client favourites)."""
    conn = _conn(ctx)
    _require_url(conn)
    res = food_mod.quickpicks(conn=conn)
    if _is_json(ctx):
        _emit(ctx, res)
    else:
        click.echo(f"  {len(res)} quickpicks")
        for f in res:
            click.echo(
                f"  {f.get('food', '?'):<30} {f.get('carbs', '?')}g / {f.get('portion', '?')} {f.get('unit', '')}"
            )


@food_grp.command("regular")
@click.pass_context
def food_regular(ctx: click.Context) -> None:
    """Non-quickpick foods."""
    conn = _conn(ctx)
    _require_url(conn)
    res = food_mod.regular(conn=conn)
    _emit(ctx, res, human=f"  {len(res)} regular food items")


@food_grp.command("add")
@click.option("--food", required=True, help="Food name")
@click.option("--carbs", required=True, type=float)
@click.option("--portion", required=True, type=float)
@click.option("--unit", default="g")
@click.option("--category", default=None)
@click.option("--subcategory", default=None)
@click.option("--gi", type=int, default=None)
@click.option("--energy", type=float, default=None)
@click.option("--quickpick", is_flag=True, default=False)
@click.pass_context
def food_add(
    ctx: click.Context,
    food: str,
    carbs: float,
    portion: float,
    unit: str,
    category: str | None,
    subcategory: str | None,
    gi: int | None,
    energy: float | None,
    quickpick: bool,
) -> None:
    """Add a food entry."""
    conn = _conn(ctx)
    _require_url(conn)
    if _dry_run_block(
        ctx,
        "POST /v3/food",
        payload={"food": food, "carbs": carbs, "portion": portion, "unit": unit},
    ):
        return
    res = food_mod.add_food(
        food=food,
        carbs=carbs,
        portion=portion,
        unit=unit,
        category=category,
        subcategory=subcategory,
        gi=gi,
        energy=energy,
        quickpick=quickpick,
        conn=conn,
    )
    _maybe_save_session(ctx, action="food.add", detail=food)
    _emit(ctx, res, human=f"added food: {food}")


@food_grp.command("update")
@click.argument("food_id")
@click.option("--food", default=None)
@click.option("--carbs", type=float, default=None)
@click.option("--portion", type=float, default=None)
@click.option("--unit", default=None)
@click.option("--gi", type=int, default=None)
@click.option("--energy", type=float, default=None)
@click.pass_context
def food_update(
    ctx: click.Context,
    food_id: str,
    food: str | None,
    carbs: float | None,
    portion: float | None,
    unit: str | None,
    gi: int | None,
    energy: float | None,
) -> None:
    """Update a food entry by _id."""
    conn = _conn(ctx)
    _require_url(conn)
    fields: dict[str, Any] = {}
    if food is not None:
        fields["food"] = food
    if carbs is not None:
        fields["carbs"] = carbs
    if portion is not None:
        fields["portion"] = portion
    if unit is not None:
        fields["unit"] = unit
    if gi is not None:
        fields["gi"] = gi
    if energy is not None:
        fields["energy"] = energy
    if not fields:
        raise click.ClickException("no fields to update")
    if _dry_run_block(ctx, f"PATCH /v3/food/{food_id}", payload=fields):
        return
    res = food_mod.update_food(food_id, fields, conn=conn)
    _maybe_save_session(ctx, action="food.update", detail=food_id)
    _emit(ctx, res, human=f"updated food {food_id}")


@food_grp.command("delete")
@click.argument("food_id")
@click.option(
    "--yes",
    is_flag=True,
    default=False,
    help="Skip the interactive confirmation (required for scripted use).",
)
@click.pass_context
def food_delete(ctx: click.Context, food_id: str, yes: bool) -> None:
    """Delete a food entry by _id."""
    if not _confirm(ctx, f"Delete food {food_id}?", yes=yes):
        raise click.ClickException("aborted")
    conn = _conn(ctx)
    _require_url(conn)
    if _dry_run_block(ctx, f"DELETE /v3/food/{food_id}"):
        return
    res = food_mod.delete_food(food_id, conn=conn)
    _maybe_save_session(ctx, action="food.delete", detail=food_id)
    _emit(ctx, res, human=f"deleted food {food_id}")


# ─── profile: get-named / setting-at / create / update / delete ────────────


@profile_grp.command("get-named")
@click.argument("name")
@click.pass_context
def profile_get_named(ctx: click.Context, name: str) -> None:
    """Fetch a specific named profile body from the current record."""
    conn = _conn(ctx)
    _require_url(conn)
    body = profile_mod.current_named(name, conn=conn)
    if body is None:
        _emit(ctx, {}, human=f"no profile named {name!r} in the current record")
        return
    _emit(ctx, body)


@profile_grp.command("setting-at")
@click.option(
    "--field",
    "field",
    required=True,
    type=click.Choice(["basal", "carbratio", "sens", "target_low", "target_high"]),
)
@click.option("--at", "at_time", default=None, help="HH:MM (default: now)")
@click.option("--name", default=None, help="Named profile (default: active/defaultProfile)")
@click.pass_context
def profile_setting_at(
    ctx: click.Context, field: str, at_time: str | None, name: str | None
) -> None:
    """Single-field schedule lookup at HH:MM."""
    from datetime import datetime

    conn = _conn(ctx)
    _require_url(conn)
    if at_time is None:
        at_time = datetime.now().strftime("%H:%M")
    store = (
        profile_mod.current_named(name, conn=conn) if name else profile_mod.current_store(conn=conn)
    )
    if not store:
        _emit(ctx, {}, human="no active profile found")
        return
    value = profile_mod.setting_at(store, field, at_time)
    _emit(
        ctx,
        {"field": field, "at": at_time, "value": value, "name": name or "(default)"},
        human=f"  {field} at {at_time}: {value if value is not None else '—'}",
    )


@profile_grp.command("create")
@click.option("--body-json", default=None)
@click.option("--body-file", default=None, type=click.Path(exists=True, dir_okay=False))
@click.pass_context
def profile_create(ctx: click.Context, body_json: str | None, body_file: str | None) -> None:
    """Create a new profile record (POST /api/v1/profile)."""
    conn = _conn(ctx)
    _require_url(conn)
    payload = _load_body(body_json, body_file)
    if _dry_run_block(ctx, "POST /profile.json", payload=payload):
        return
    res = profile_mod.create_profile(payload, conn=conn)
    _maybe_save_session(ctx, action="profile.create")
    _emit(ctx, res, human="created profile record")


@profile_grp.command("update")
@click.argument("profile_id")
@click.option(
    "--body-json", default=None, help="JSON dict of field changes to merge onto the record"
)
@click.option("--body-file", default=None, type=click.Path(exists=True, dir_okay=False))
@click.pass_context
def profile_update(
    ctx: click.Context, profile_id: str, body_json: str | None, body_file: str | None
) -> None:
    """Update a profile record by _id (PUT /api/v1/profile)."""
    conn = _conn(ctx)
    _require_url(conn)
    fields = _load_body(body_json, body_file)
    if _dry_run_block(ctx, f"PUT /profile.json (_id={profile_id})", payload=fields):
        return
    res = profile_mod.update_profile(profile_id, fields, conn=conn)
    _maybe_save_session(ctx, action="profile.update", detail=profile_id)
    _emit(ctx, res, human=f"updated profile {profile_id}")


@profile_grp.command("delete")
@click.argument("profile_id")
@click.option(
    "--yes",
    is_flag=True,
    default=False,
    help="Skip the interactive confirmation (required for scripted use).",
)
@click.pass_context
def profile_delete(ctx: click.Context, profile_id: str, yes: bool) -> None:
    """Delete a profile record by _id."""
    if not _confirm(ctx, f"Delete profile record {profile_id}?", yes=yes):
        raise click.ClickException("aborted")
    conn = _conn(ctx)
    _require_url(conn)
    if _dry_run_block(ctx, f"DELETE /profile/{profile_id}.json"):
        return
    res = profile_mod.delete_profile(profile_id, conn=conn)
    _maybe_save_session(ctx, action="profile.delete", detail=profile_id)
    _emit(ctx, res, human=f"deleted profile {profile_id}")


# ─── v2.17.0: profile store export / import (rig-migration backup) ─────────


@profile_grp.command("export")
@click.option(
    "--file",
    "file_path",
    required=True,
    help="Write the JSON envelope to this path, or '-' for stdout.",
)
@click.pass_context
def profile_export(ctx: click.Context, file_path: str) -> None:
    """Dump all profile records to a JSON envelope (backup / migration).

    Read-only. The envelope carries every profile record (``defaultProfile``
    + the full named ``store`` map) and is accepted verbatim by
    `profile import` — the round-trip is the intended rig-migration path,
    completing what `entries import` / `treatments import` cover for
    history.

    Use `--file -` to print to stdout. Mutating nothing, so no preview
    step: the file IS the preview.
    """
    conn = _conn(ctx)
    _require_url(conn)
    envelope = profile_mod.export_records(conn=conn)
    if not envelope["records"]:
        raise click.ClickException("no profile records on the server to export")
    text = json.dumps(envelope, indent=2, ensure_ascii=False)
    if file_path == "-":
        click.echo(text)
    else:
        try:
            with open(file_path, "w", encoding="utf-8") as fh:
                fh.write(text + "\n")
        except OSError as exc:
            raise click.ClickException(f"cannot write {file_path!r}: {exc}") from None
        summary = {
            "exported": file_path,
            "count": envelope["count"],
            "records": [
                {"startDate": r.get("startDate"), "default": r.get("defaultProfile")}
                for r in envelope["records"]
            ],
            "bytes": len(text),
        }
        _emit(
            ctx,
            summary,
            human=(
                f"exported {envelope['count']} profile record(s) → {file_path} ({len(text)} bytes)"
            ),
        )


@profile_grp.command("import")
@click.option(
    "--file",
    "file_path",
    required=True,
    help="JSON array / NDJSON / single profile record to import, or '-' for stdin.",
)
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["auto", "json", "ndjson"]),
    default="auto",
    show_default=True,
    help="Record format (auto detects an export envelope, array, single record or NDJSON).",
)
@click.option(
    "--entered-by",
    default="cli-anything-nightscout",
    help="Default enteredBy stamped on records that do not carry one.",
)
@click.option(
    "--chunk-size",
    type=click.IntRange(min=1, max=2000),
    default=100,
    show_default=True,
    help="Records per array POST.",
)
@click.option(
    "--skip-invalid",
    is_flag=True,
    default=False,
    help="Upload the valid records even when some records fail validation.",
)
@click.option(
    "--apply",
    "apply_",
    is_flag=True,
    default=False,
    help="Actually upload. Without this the command validates and previews only.",
)
@click.pass_context
def profile_import(
    ctx: click.Context,
    file_path: str,
    fmt: str,
    entered_by: str,
    chunk_size: int,
    skip_invalid: bool,
    apply_: bool,
) -> None:
    """Upload profile records from a file (bulk mutation, append-only).

    Accepts exactly what `profile export` writes (an envelope with a
    `records` list) plus a bare JSON array of profile records, a single
    record object or NDJSON. Every record is validated before anything is
    sent: a `defaultProfile` that is not a `store` key, or a named profile
    with no readable `basal` schedule, would be stored by the server but
    resolve to nothing — so it is refused with the record index.

    The transfer is append-only and the server does NOT de-duplicate:
    re-importing the same file duplicate-stamps the profile history (the
    newest record by startDate wins, e.g. in Profile Switch resolution),
    so run it once. Default is preview-only; pass --apply to commit;
    global --dry-run stays network-safe.
    """
    conn = _conn(ctx)
    _require_url(conn)
    text = _read_import_file(file_path)
    parsed: list[dict[str, Any]] = []
    try:
        parsed = _parse_profile_text(text, fmt=fmt, source=file_path)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    canonical: list[dict[str, Any]] = []
    invalid: list[dict[str, str]] = []
    for i, raw in enumerate(parsed):
        try:
            canonical.append(profile_mod.coerce_profile_record(raw, row=i, entered_by=entered_by))
        except ValueError as exc:
            invalid.append({"row": i, "error": str(exc)})
    if invalid and not skip_invalid:
        _emit(
            ctx,
            {
                "dry_run": True,
                "refused": True,
                "parsed": len(parsed),
                "valid": len(canonical),
                "invalid": invalid,
            },
            human=f"[refused] {len(invalid)} invalid profile record(s) of {len(parsed)} parsed",
        )
        raise click.ClickException(
            f"{len(invalid)} invalid profile record(s) (e.g. {invalid[0]['error']}); "
            f"fix them or pass --skip-invalid"
        )
    if not canonical:
        raise click.ClickException(f"no valid profile records to import from {file_path!r}")
    n_chunks = max(1, math.ceil(len(canonical) / chunk_size))
    if not apply_:
        _emit(
            ctx,
            {
                "dry_run": True,
                "would": "POST /profile.json",
                "parsed": len(parsed),
                "valid": len(canonical),
                "skipped": invalid,
                "chunk_size": chunk_size,
                "chunks": n_chunks,
                "rows_preview": [
                    {
                        "default": r["defaultProfile"],
                        "profiles": sorted(r["store"]),
                        "startDate": r["startDate"],
                    }
                    for r in canonical[:3]
                ],
                "hint": "pass --apply to upload",
            },
            human=(
                f"[preview] {len(canonical)}/{len(parsed)} profile record(s) validated → "
                f"{n_chunks} chunk(s); pass --apply to upload"
            ),
        )
        return
    if _dry_run_block(
        ctx,
        f"POST /profile.json (bulk import: {len(canonical)} record(s) in {n_chunks} chunk(s))",
    ):
        return
    res = profile_mod.import_records(canonical, conn=conn, chunk_size=chunk_size)
    res.update({"parsed": len(parsed), "skipped": invalid, "chunk_size": chunk_size})
    _maybe_save_session(
        ctx, action="profile.import", detail=f"posted={res['posted']}/{res['count']}"
    )
    _emit(
        ctx,
        res,
        human=(
            f"posted {res['posted']}/{res['count']} profile record(s) across "
            f"{len(res['chunks'])} chunk(s)"
        ),
    )


def _parse_profile_text(text: str, *, fmt: str, source: str) -> list[dict[str, Any]]:
    """Parse profile import bytes into raw record dicts.

    Unlike entries/treatments, rows are full records → only JSON forms make
    sense; CSV is refused with a pointer at the JSON export. A single
    record object and a `profile export` envelope (`{"records": [...]}`)
    are both accepted so the export → import round-trip needs no manual
    unwrapping.
    """
    if fmt == "ndjson":
        return _parse_ndjson_profile(text)
    stripped = text.strip()

    def _load(s: str) -> Any:
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            return None

    if fmt in ("auto", "json", "ndjson"):
        obj = _load(stripped)
        if fmt == "json" and obj is None:
            raise ValueError(f"unparseable JSON in {source!r}")
        if isinstance(obj, dict):
            if "records" in obj:
                if obj.get("kind") is not None and obj["kind"] != profile_mod.EXPORT_KIND:
                    raise ValueError(
                        f"unrecognized envelope kind {obj['kind']!r} — expected "
                        f"{profile_mod.EXPORT_KIND!r} (profile export)"
                    )
                recs = obj.get("records")
                if not isinstance(recs, list):
                    raise ValueError("envelope 'records' is not a list")
                return recs
            return [obj]
        if isinstance(obj, list):
            if fmt == "ndjson":
                raise ValueError("a JSON array is not NDJSON — re-run without --format ndjson")
            return obj
    if fmt == "auto":
        try:
            return _parse_ndjson_profile(text)
        except ValueError as ndjson_exc:
            raise ValueError(
                f"cannot parse profile records from {source!r}: profile rows are full "
                "records, so JSON array / single record / envelope / NDJSON only "
                "(no CSV). Use `profile export` to produce a file."
            ) from ndjson_exc
    raise ValueError(
        f"cannot parse profile records from {source!r}: profile rows are full "
        "records, so JSON array / single record / envelope / NDJSON only "
        "(no CSV). Use `profile export` to produce a file."
    )


def _parse_ndjson_profile(text: str) -> list[dict[str, Any]]:
    recs: list[dict[str, Any]] = []
    for i, line in enumerate(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            raise ValueError(f"unparseable NDJSON at line {i + 1}") from None
        if isinstance(obj, dict) and "records" in obj and "defaultProfile" not in obj:
            raise ValueError(
                "NDJSON line is an export envelope — export envelopes are "
                "JSON files, not lines; re-run without --format ndjson"
            )
        recs.append(obj)
    return recs


# ─── entries: current / count / times / normalize ───────────────────────────


@entries_grp.command("current")
@click.pass_context
def entries_current(ctx: click.Context) -> None:
    """Latest sgv via /api/v1/entries/current (lighter than `latest`)."""
    conn = _conn(ctx)
    _require_url(conn)
    res = entries_mod.current(conn=conn)
    if _is_json(ctx):
        _emit(ctx, res)
    else:
        rows = res if isinstance(res, list) else [res] if res else []
        click.echo("  date                          sgv   direction")
        for e in rows:
            if isinstance(e, dict):
                click.echo(_format_entry_row(e))


@entries_grp.command("count")
@click.option("--storage", default="entries")
@click.option("--field", default=None, help="Field name to filter on (e.g. 'type')")
@click.option("--op", default=None, help="Operator without leading $ (e.g. 'eq', 'gte')")
@click.option("--value", default=None, help="Value for the filter expression")
@click.pass_context
def entries_count(
    ctx: click.Context, storage: str, field: str | None, op: str | None, value: str | None
) -> None:
    """Server-side count over a storage collection."""
    conn = _conn(ctx)
    _require_url(conn)
    res = entries_mod.count_records(storage=storage, field=field, op=op, value=value, conn=conn)
    _emit(ctx, res, human=f"  count: {res.get('count', res)}")


@entries_grp.command("times")
@click.argument("prefix")
@click.option("--regex", default=None)
@click.pass_context
def entries_times(ctx: click.Context, prefix: str, regex: str | None) -> None:
    """Time-pattern query (e.g. all entries with dateString matching prefix+regex)."""
    conn = _conn(ctx)
    _require_url(conn)
    res = entries_mod.times_query(prefix=prefix, regex=regex, conn=conn)
    if _is_json(ctx):
        _emit(ctx, res)
    else:
        click.echo(f"  {len(res)} entries match {prefix}{('/' + regex) if regex else ''}")
        for e in res[:50]:
            click.echo(_format_entry_row(e))


@entries_grp.command("normalize")
@click.option("--to-units", required=True, type=click.Choice(["mg/dl", "mmol", "mmol/l"]))
@click.option("--from-units", default="mg/dl", type=click.Choice(["mg/dl", "mmol", "mmol/l"]))
@click.option("--count", default=50, type=int, help="How many recent entries to normalize")
@click.pass_context
def entries_normalize(ctx: click.Context, to_units: str, from_units: str, count: int) -> None:
    """Fetch recent entries and convert sgv/mbg to a target unit (local-only)."""
    conn = _conn(ctx)
    _require_url(conn)
    data = entries_mod.latest(count=count, conn=conn)
    out = entries_mod.normalize_entries(data, to_units=to_units, from_units=from_units)
    if _is_json(ctx):
        _emit(ctx, out)
    else:
        click.echo(f"  {len(out)} entries → {to_units}")
        for e in out:
            click.echo(_format_entry_row(e))


# ─── entries: calibration / raw / gaps (data-quality surface) ──────────────
#
# Everything else in this CLI filters entries down to `type == "sgv"`. These
# three verbs are the ones that read the record types that filter throws away:
# `cal` (the raw→mg/dL transfer function) and the silence BETWEEN readings.


def _entries_window(
    ctx: click.Context,
    conn: dict[str, Any],
    *,
    days: int,
    date_gte: str | None,
    date_lte: str | None,
    type_: str | None = None,
    limit: int = 100000,
) -> tuple[list[dict[str, Any]], str, str]:
    """Fetch entries for an analytic window; returns (entries, from_iso, to_iso).

    Centralises the `--days` vs `--from/--to` dance the report commands all do,
    so a new report cannot accidentally resolve its window differently.
    """
    from datetime import datetime, timedelta, timezone

    end = _parse_iso_utc(date_lte) if date_lte else datetime.now(timezone.utc)
    start = _parse_iso_utc(date_gte) if date_gte else end - timedelta(days=days)
    gte = start.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    lte = end.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    data = entries_mod.list_entries(conn=conn, count=limit, type_=type_, date_gte=gte, date_lte=lte)
    rows = data if isinstance(data, list) else []
    _warn_truncation(rows, limit=limit, ctx=ctx)
    return rows, gte, lte


def _parse_iso_utc(value: str) -> Any:
    """Parse a user-supplied ISO date/datetime into an aware UTC datetime."""
    from datetime import datetime, timezone

    raw = str(value).strip()
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise click.ClickException(
            f"could not parse {value!r} as an ISO date (try 2025-01-01 or 2025-01-01T00:00:00Z)"
        ) from None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@entries_grp.command("calibrations")
@click.option("--days", default=14, type=int, help="Look-back window in days (default 14)")
@click.option("--from", "date_gte", default=None, help="ISO lower bound (overrides --days)")
@click.option("--to", "date_lte", default=None, help="ISO upper bound")
@click.option("--limit", default=50, type=int, help="Max records to print (JSON is never cut)")
@click.pass_context
def entries_calibrations(
    ctx: click.Context, days: int, date_gte: str | None, date_lte: str | None, limit: int
) -> None:
    """Parsed `cal` records — slope / intercept / scale, cadence, sanity check.

    Dexcom-style uploaders write a `cal` entry every time the sensor is
    calibrated; it carries the affine transform from raw transmitter counts to
    mg/dL. A slope or intercept outside the usual band is the root cause behind
    "the CGM reads 40 points off" — and it is invisible in every other report.

    An empty window reports `found: false`, not a clean bill of health: plenty
    of uploaders (Libre, most Loop setups) never emit `cal` records at all.
    """
    conn = _conn(ctx)
    _require_url(conn)
    rows, _, _ = _entries_window(
        ctx, conn, days=days, date_gte=date_gte, date_lte=date_lte, type_="cal", limit=10000
    )
    res = calibration_mod.parse_cal_records(rows)
    if _is_json(ctx):
        _emit(ctx, res)
        return
    if not res["found"]:
        click.echo(f"  no calibration records in the last {days} day(s)")
        for w in res["warnings"]:
            click.echo(f"  ⚠ {w}")
        return
    click.echo(f"  {res['count']} calibration record(s), newest first  [{res['level']}]")
    if res["latest_age_hours"] is not None:
        click.echo(f"  last calibrated {res['latest_age_hours']}h ago")
    if res["mean_interval_hours"] is not None:
        click.echo(f"  mean interval   {res['mean_interval_hours']}h")
    click.echo("  date                       slope   intercept    scale   gap")
    for r in res["records"][:limit]:
        gap = f"{r['interval_hours']}h" if r["interval_hours"] is not None else "—"
        click.echo(
            f"  {(r['date'] or '?')[:19]}   {r['slope']!s:>6}   {r['intercept']!s:>9}"
            f"   {r['scale']!s:>6}   {gap:>7}"
            + ("" if r["sane"] else "  ⚠ " + "; ".join(r["issues"]))
        )
    for w in res["warnings"]:
        click.echo(f"  ⚠ {w}")


@entries_grp.command("raw")
@click.option("--count", default=48, type=int, help="Recent sgv entries to reconstruct")
@click.option("--cal-days", default=14, type=int, help="Look-back for calibration records")
@click.option("--units", "units_flag", default=None, type=click.Choice(["mg/dl", "mmol", "mmol/l"]))
@click.option("--limit", default=48, type=int, help="Max rows to print (JSON is never cut)")
@click.pass_context
def entries_raw(
    ctx: click.Context, count: int, cal_days: int, units_flag: str | None, limit: int
) -> None:
    """Raw (uncalibrated) BG beside the calibrated sgv — Nightscout's `rawbg`.

    Applies the calibration in force at each reading to its `unfiltered` /
    `filtered` counts. A steady offset means the calibration has drifted; a
    sharp raw-only dive while sgv stays flat is the classic compression low.

    Needs BOTH a `cal` record and entries carrying `unfiltered` — most Loop and
    Libre uploaders export neither, in which case rows come back with
    `raw_mgdl: null` rather than a fabricated number.
    """
    conn = _conn(ctx)
    _require_url(conn)
    units = units_flag or conn.get("units", "mg/dl")
    sgvs = entries_mod.latest(count=count, conn=conn)
    cals, _, _ = _entries_window(
        ctx, conn, days=cal_days, date_gte=None, date_lte=None, type_="cal", limit=10000
    )
    res = calibration_mod.raw_bg_series(
        sgvs if isinstance(sgvs, list) else [], cals=cals, units=units
    )
    if _is_json(ctx):
        _emit(ctx, res)
        return
    click.echo(
        f"  {res['computed']}/{res['count']} entries reconstructed "
        f"from {res['calibrations_used']} calibration(s)"
    )
    if res["mean_divergence_mgdl"] is not None:
        click.echo(
            f"  raw − sgv: mean {res['mean_divergence_mgdl']} "
            f"max |Δ| {res['max_abs_divergence_mgdl']} ({res['units']})"
        )
    click.echo("  date                        sgv     raw     Δ   noise")
    for r in res["rows"][:limit]:
        click.echo(
            f"  {(r['date'] or '?')[:19]}   {r['sgv_mgdl']!s:>5}   {r['raw_mgdl']!s:>5}"
            f"   {r['divergence_mgdl']!s:>5}   {r['noise']!s:>5}"
        )
    for w in res["warnings"]:
        click.echo(f"  ⚠ {w}")


@entries_grp.command("gaps")
@click.option("--days", default=7, type=int, help="Look-back window in days (default 7)")
@click.option("--from", "date_gte", default=None, help="ISO lower bound (overrides --days)")
@click.option("--to", "date_lte", default=None, help="ISO upper bound")
@click.option(
    "--interval",
    default=quality_mod.DEFAULT_INTERVAL_MIN,
    type=float,
    help="Expected minutes between readings (default 5)",
)
@click.option(
    "--min-gap",
    default=None,
    type=float,
    help="Minimum minutes of silence to report (default: 3 x --interval)",
)
@click.option("--limit", default=50, type=int, help="Max gaps to print (JSON is never cut)")
@click.pass_context
def entries_gaps(
    ctx: click.Context,
    days: int,
    date_gte: str | None,
    date_lte: str | None,
    interval: float,
    min_gap: float | None,
    limit: int,
) -> None:
    """CGM dropouts — stretches with no reading, newest first.

    This is the "where did my data go" verb. Every glucose statistic in this
    CLI weights the readings it was given equally, so a nine-hour hole does not
    lower the TIR, it just quietly stops contributing.
    """
    conn = _conn(ctx)
    _require_url(conn)
    rows, gte, lte = _entries_window(
        ctx, conn, days=days, date_gte=date_gte, date_lte=date_lte, type_="sgv"
    )
    gaps = quality_mod.detect_gaps(
        rows, expected_interval_minutes=interval, min_gap_minutes=min_gap
    )
    if _is_json(ctx):
        _emit(ctx, {"window_start": gte, "window_end": lte, "count": len(gaps), "gaps": gaps})
        return
    if not gaps:
        click.echo(f"  no gaps over {min_gap or interval * 3:g}min in {len(rows)} readings")
        return
    click.echo(f"  {len(gaps)} gap(s) in {len(rows)} readings, newest first")
    click.echo("  start                 end                   duration   missing")
    for g in gaps[:limit]:
        click.echo(
            f"  {g['start'][:19]}   {g['end'][:19]}   {g['hours']:>6.2f}h   "
            f"{g['missing_readings']:>7}"
        )


# ─── status: versions ─────────────────────────────────────────────────────


@status_grp.command("versions")
@click.pass_context
def status_versions(ctx: click.Context) -> None:
    """GET /api/v1/versions — plugin/package manifest."""
    conn = _conn(ctx)
    _require_url(conn)
    res = status_mod.versions(conn=conn)
    _emit(ctx, res)


# ─── devicestatus: add ────────────────────────────────────────────────────


@devicestatus_grp.command("add")
@click.option("--body-json", default=None, help="Full devicestatus record as JSON")
@click.option("--body-file", default=None, type=click.Path(exists=True, dir_okay=False))
@click.option("--device", default=None, help="Shortcut: device name")
@click.option("--created-at", default=None, help="Shortcut: ISO timestamp (default: now)")
@click.pass_context
def devicestatus_add(
    ctx: click.Context,
    body_json: str | None,
    body_file: str | None,
    device: str | None,
    created_at: str | None,
) -> None:
    """Post a devicestatus snapshot."""
    conn = _conn(ctx)
    _require_url(conn)
    if body_json or body_file:
        payload = _load_body(body_json, body_file)
    else:
        if not device:
            raise click.ClickException("pass --body-json/--body-file or --device <name>")
        from datetime import datetime, timezone

        payload = {
            "device": device,
            "created_at": created_at
            or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        }
    if _dry_run_block(ctx, "POST /devicestatus.json", payload=payload):
        return
    res = ds_mod.add_devicestatus(payload, conn=conn)
    _maybe_save_session(ctx, action="devicestatus.add")
    _emit(ctx, res, human="posted devicestatus")


# ─── notifications ────────────────────────────────────────────────────────


@cli.group("notifications")
def notifications_grp() -> None:
    """Alarms and admin notices."""


@notifications_grp.command("ack")
@click.option("--level", required=True, type=click.IntRange(0, 2), help="0=info, 1=warn, 2=urgent")
@click.option(
    "--time-minutes",
    type=int,
    default=None,
    help="Silence window in minutes (default: server-side default)",
)
@click.option("--group", default="default")
@click.pass_context
def notifications_ack(ctx: click.Context, level: int, time_minutes: int | None, group: str) -> None:
    """Acknowledge an outstanding alarm at the given urgency level."""
    conn = _conn(ctx)
    _require_url(conn)
    if _dry_run_block(
        ctx,
        f"POST /notifications/ack (level={level} group={group})",
        payload={"level": level, "time_minutes": time_minutes, "group": group},
    ):
        return
    res = notifications_mod.ack(level=level, time_minutes=time_minutes, group=group, conn=conn)
    _maybe_save_session(ctx, action="notifications.ack", detail=f"level={level} group={group}")
    _emit(ctx, res, human=f"acked level={level} group={group}")


@notifications_grp.command("admin")
@click.pass_context
def notifications_admin(ctx: click.Context) -> None:
    """List admin notifications (filtered server-side by permissions)."""
    conn = _conn(ctx)
    _require_url(conn)
    res = notifications_mod.admin_notifies(conn=conn)
    if _is_json(ctx):
        _emit(ctx, res)
    else:
        notifies = res.get("notifies") or []
        click.echo(
            f"  {res.get('notifyCount', 0)} admin notice(s) "
            f"({'visible' if notifies else 'hidden — non-admin token'})"
        )
        for n in notifies[:50]:
            click.echo(f"  - {n.get('title', '?')}: {n.get('message', '?')}")


# ─── report: sensor-life / iob-cob ─────────────────────────────────────────


@report_grp.command("sensor-life")
@click.option("--days", default=30, type=int, help="History window for sensor-session detection")
@click.option(
    "--threshold-hours",
    default=168.0,
    type=float,
    help="Replace-after threshold in hours (default 168 = 7 days)",
)
@click.pass_context
def report_sensor_life(ctx: click.Context, days: int, threshold_hours: float) -> None:
    """Current sensor age vs replacement threshold."""
    from datetime import datetime, timedelta, timezone

    conn = _conn(ctx)
    _require_url(conn)
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    txs = treatments_mod.list_treatments(
        conn=conn,
        count=10000,
        date_gte=start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        date_lte=end.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
    )
    sessions = sensors_mod.sensor_sessions(txs)
    res = sensors_mod.sensor_life_report(sessions, threshold_hours=threshold_hours)
    if _is_json(ctx):
        _emit(ctx, res)
    else:
        cs = res.get("current_session")
        if not cs:
            click.echo("  no sensor sessions detected in window")
            return
        click.echo(f"  current sensor:  started {cs['start'][:19]}  ({cs['marker_event_type']})")
        click.echo(f"  age:             {res['age_hours']}h")
        click.echo(f"  threshold:       {res['threshold_hours']}h")
        click.echo(f"  remaining:       {res['hours_remaining']}h")
        if res["is_stale"]:
            click.echo("  status:          STALE — replace now")
        elif res["should_replace_soon"]:
            click.echo("  status:          replace within 12h")
        else:
            click.echo("  status:          fresh")


@report_grp.command("iob-cob")
@click.pass_context
def report_iob_cob(ctx: click.Context) -> None:
    """One-call IOB/COB/bgnow/delta/loop snapshot from /api/v2/properties."""
    conn = _conn(ctx)
    _require_url(conn)
    res = properties_mod.iob_cob_report(conn=conn)
    if _is_json(ctx):
        _emit(ctx, res)
    else:
        s = res.get("summary") or {}
        click.echo(f"  IOB:        {s.get('iob') if s.get('iob') is not None else '—'} U")
        click.echo(f"  COB:        {s.get('cob') if s.get('cob') is not None else '—'} g")
        click.echo(f"  BG now:     {s.get('bgnow') if s.get('bgnow') is not None else '—'}")
        click.echo(
            f"  Δ5min:      {s.get('delta_5min') if s.get('delta_5min') is not None else '—'}"
        )
        click.echo(f"  Loop:       {s.get('loop_label') or '—'}")


# ─── treatments: Care Portal event builders ────────────────────────────────
#
# `treatments add` posts a generic record. These verbs cover the Care Portal
# event types that need *structured, validated* extra fields — a Temp Basal
# with no percent/absolute, or a Temporary Target with swapped bounds, is a
# record the server happily stores and every consumer silently misreads.


def _parse_field_pairs(pairs: tuple[str, ...]) -> dict[str, Any]:
    """Parse repeated ``--field key=value`` into a payload dict.

    Values are coerced: ints/floats stay numeric, ``true``/``false`` become
    booleans, ``null`` becomes None, everything else stays a string. Quote the
    value to force a string (``--field percent="50"`` is still numeric — use
    ``--field notes='50'`` semantics only where the field is textual).
    """
    out: dict[str, Any] = {}
    for raw in pairs or ():
        if "=" not in raw:
            raise click.ClickException(f"--field expects key=value (got {raw!r})")
        key, _, value = raw.partition("=")
        key = key.strip()
        if not key:
            raise click.ClickException(f"--field has an empty key (got {raw!r})")
        val = value.strip()
        low = val.lower()
        parsed: Any
        if low in ("true", "false"):
            parsed = low == "true"
        elif low in ("null", "none"):
            parsed = None
        else:
            try:
                parsed = int(val)
            except ValueError:
                try:
                    parsed = float(val)
                except ValueError:
                    parsed = val
        out[key] = parsed
    return out


def _post_treatment(
    ctx: click.Context,
    builder: Any,
    *,
    event_type: str,
    action: str,
    preview: dict[str, Any],
    pass_event_type: bool = False,
    **kwargs: Any,
) -> None:
    """Shared plumbing for the Care Portal verbs: dry-run, POST, save, emit.

    ``pass_event_type`` forwards ``event_type`` to the builder as well (needed
    by the generic care-event builder, which validates the string itself).
    """
    conn = _conn(ctx)
    _require_url(conn)
    # Show the fields that decide WHERE the record lands, not just the
    # verb-specific ones: a backfill with a mistyped --created-at is the
    # mistake a dry run exists to catch.
    if _dry_run_block(
        ctx,
        "POST /treatments.json",
        payload={
            "eventType": event_type,
            "enteredBy": kwargs.get("entered_by"),
            "created_at": kwargs.get("created_at") or "(now, at send time)",
            **preview,
        },
    ):
        return
    if pass_event_type:
        kwargs["event_type"] = event_type
    try:
        res = builder(conn=conn, **kwargs)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    _maybe_save_session(ctx, action=action, detail=event_type)
    _emit(ctx, res, human=f"posted treatment: {event_type}")


@treatments_grp.command("temp-basal")
@click.option("--duration", required=True, type=float, help="Minutes; 0 cancels a running temp.")
@click.option(
    "--percent",
    type=float,
    default=None,
    help="Relative delta vs profile basal (-50 = half basal, 0 = no change).",
)
@click.option("--absolute", type=float, default=None, help="Flat rate in U/hr.")
@click.option("--reason", default=None, help="Free-text reason (loop algorithms set this).")
@click.option("--notes", default=None)
@click.option("--entered-by", default="cli-anything-nightscout")
@click.option("--created-at", default=None, help="ISO timestamp (default: now)")
@click.pass_context
def treatments_temp_basal(
    ctx: click.Context,
    duration: float,
    percent: float | None,
    absolute: float | None,
    reason: str | None,
    notes: str | None,
    entered_by: str,
    created_at: str | None,
) -> None:
    """Record a Temp Basal (--percent OR --absolute; --duration 0 cancels)."""
    _post_treatment(
        ctx,
        treatments_mod.add_temp_basal,
        event_type="Temp Basal",
        action="treatments.temp_basal",
        preview={"duration": duration, "percent": percent, "absolute": absolute},
        duration=duration,
        percent=percent,
        absolute=absolute,
        reason=reason,
        notes=notes,
        entered_by=entered_by,
        created_at=created_at,
    )


@treatments_grp.command("temp-target")
@click.option("--target-top", type=float, default=None, help="Upper bound of the override target.")
@click.option("--target-bottom", type=float, default=None, help="Lower bound.")
@click.option(
    "--duration", required=True, type=float, help="Minutes; 0 cancels a running temp target."
)
@click.option("--reason", default=None, help="e.g. 'Activity', 'Eating Soon', 'Hypo'.")
@click.option(
    "--units",
    "target_units",
    default=None,
    type=click.Choice(["mg/dl", "mmol"]),
    help="Units the targets are expressed in (stored on the record).",
)
@click.option("--notes", default=None)
@click.option("--entered-by", default="cli-anything-nightscout")
@click.option("--created-at", default=None, help="ISO timestamp (default: now)")
@click.pass_context
def treatments_temp_target(
    ctx: click.Context,
    target_top: float | None,
    target_bottom: float | None,
    duration: float,
    reason: str | None,
    target_units: str | None,
    notes: str | None,
    entered_by: str,
    created_at: str | None,
) -> None:
    """Record a Temporary Target (--duration 0 with no targets cancels)."""
    _post_treatment(
        ctx,
        treatments_mod.add_temp_target,
        event_type="Temporary Target",
        action="treatments.temp_target",
        preview={
            "duration": duration,
            "targetTop": target_top,
            "targetBottom": target_bottom,
            "reason": reason,
        },
        target_top=target_top,
        target_bottom=target_bottom,
        duration=duration,
        reason=reason,
        units=target_units,
        notes=notes,
        entered_by=entered_by,
        created_at=created_at,
    )


@treatments_grp.command("profile-switch")
@click.option("--profile", required=True, help="Name of the profile to switch to.")
@click.option("--duration", type=float, default=None, help="Minutes; omit for open-ended.")
@click.option("--percentage", type=float, default=None, help="Scale the profile (100 = unchanged).")
@click.option("--timeshift", type=float, default=None, help="Shift the profile by N hours.")
@click.option("--notes", default=None)
@click.option("--entered-by", default="cli-anything-nightscout")
@click.option("--created-at", default=None, help="ISO timestamp (default: now)")
@click.pass_context
def treatments_profile_switch(
    ctx: click.Context,
    profile: str,
    duration: float | None,
    percentage: float | None,
    timeshift: float | None,
    notes: str | None,
    entered_by: str,
    created_at: str | None,
) -> None:
    """Record a Profile Switch treatment."""
    _post_treatment(
        ctx,
        treatments_mod.add_profile_switch,
        event_type="Profile Switch",
        action="treatments.profile_switch",
        preview={"profile": profile, "duration": duration, "percentage": percentage},
        profile=profile,
        duration=duration,
        percentage=percentage,
        timeshift=timeshift,
        notes=notes,
        entered_by=entered_by,
        created_at=created_at,
    )


@treatments_grp.command("combo-bolus")
@click.option("--insulin", required=True, type=float, help="TOTAL dose in units.")
@click.option("--split-now", required=True, type=float, help="Percent delivered immediately.")
@click.option("--split-ext", type=float, default=None, help="Percent extended (default: 100-now).")
@click.option("--duration", type=float, default=0.0, help="Minutes over which the tail is spread.")
@click.option("--carbs", type=float, default=None)
@click.option("--notes", default=None)
@click.option("--entered-by", default="cli-anything-nightscout")
@click.option("--created-at", default=None, help="ISO timestamp (default: now)")
@click.pass_context
def treatments_combo_bolus(
    ctx: click.Context,
    insulin: float,
    split_now: float,
    split_ext: float | None,
    duration: float,
    carbs: float | None,
    notes: str | None,
    entered_by: str,
    created_at: str | None,
) -> None:
    """Record a Combo Bolus (dual-wave: part now, part extended)."""
    _post_treatment(
        ctx,
        treatments_mod.add_combo_bolus,
        event_type="Combo Bolus",
        action="treatments.combo_bolus",
        preview={
            "enteredinsulin": insulin,
            "splitNow": split_now,
            "splitExt": split_ext,
            "duration": duration,
        },
        insulin=insulin,
        split_now=split_now,
        split_ext=split_ext,
        duration=duration,
        carbs=carbs,
        notes=notes,
        entered_by=entered_by,
        created_at=created_at,
    )


@treatments_grp.command("announcement")
@click.option(
    "--message", "notes", required=True, help="Announcement body (broadcast to watchers)."
)
@click.option("--entered-by", default="cli-anything-nightscout")
@click.option("--created-at", default=None, help="ISO timestamp (default: now)")
@click.pass_context
def treatments_announcement(
    ctx: click.Context, notes: str, entered_by: str, created_at: str | None
) -> None:
    """Post an Announcement (isAnnouncement=1 — alarms/pushes to watchers)."""
    _post_treatment(
        ctx,
        treatments_mod.add_announcement,
        event_type="Announcement",
        action="treatments.announcement",
        preview={"notes": notes, "isAnnouncement": 1},
        notes=notes,
        entered_by=entered_by,
        created_at=created_at,
    )


@treatments_grp.command("note")
@click.option("--message", "notes", required=True, help="Note text.")
@click.option("--duration", type=float, default=None, help="Optional span in minutes.")
@click.option("--entered-by", default="cli-anything-nightscout")
@click.option("--created-at", default=None, help="ISO timestamp (default: now)")
@click.pass_context
def treatments_note(
    ctx: click.Context,
    notes: str,
    duration: float | None,
    entered_by: str,
    created_at: str | None,
) -> None:
    """Record a plain Note treatment."""
    _post_treatment(
        ctx,
        treatments_mod.add_note,
        event_type="Note",
        action="treatments.note",
        preview={"notes": notes, "duration": duration},
        notes=notes,
        duration=duration,
        entered_by=entered_by,
        created_at=created_at,
    )


@treatments_grp.command("exercise")
@click.option("--duration", required=True, type=float, help="Minutes of activity.")
@click.option("--notes", default=None)
@click.option("--entered-by", default="cli-anything-nightscout")
@click.option("--created-at", default=None, help="ISO timestamp (default: now)")
@click.pass_context
def treatments_exercise(
    ctx: click.Context,
    duration: float,
    notes: str | None,
    entered_by: str,
    created_at: str | None,
) -> None:
    """Record an Exercise event lasting --duration minutes."""
    _post_treatment(
        ctx,
        treatments_mod.add_exercise,
        event_type="Exercise",
        action="treatments.exercise",
        preview={"duration": duration},
        duration=duration,
        notes=notes,
        entered_by=entered_by,
        created_at=created_at,
    )


@treatments_grp.command("care-event")
@click.argument("event_type", type=click.Choice(list(treatments_mod.CARE_EVENT_TYPES)))
@click.option("--notes", default=None)
@click.option("--entered-by", default="cli-anything-nightscout")
@click.option("--created-at", default=None, help="ISO timestamp (default: now)")
@click.pass_context
def treatments_care_event(
    ctx: click.Context,
    event_type: str,
    notes: str | None,
    entered_by: str,
    created_at: str | None,
) -> None:
    """Record a timestamp-only care event (Site Change, Sensor Start, …).

    These exact strings drive the CAGE/SAGE/IAGE age counters, so the event
    type is validated against the Care Portal list.
    """
    _post_treatment(
        ctx,
        treatments_mod.add_care_event,
        event_type=event_type,
        action="treatments.care_event",
        preview={"notes": notes},
        pass_event_type=True,
        notes=notes,
        entered_by=entered_by,
        created_at=created_at,
    )


@treatments_grp.command("event-types")
@click.pass_context
def treatments_event_types(ctx: click.Context) -> None:
    """List the Care Portal event types this CLI knows about."""
    payload = {
        "common": list(treatments_mod.COMMON_EVENT_TYPES),
        "care_events": list(treatments_mod.CARE_EVENT_TYPES),
        "known": list(treatments_mod.KNOWN_EVENT_TYPES),
        "glucose_types": list(treatments_mod.VALID_GLUCOSE_TYPES),
    }
    if _is_json(ctx):
        _emit(ctx, payload)
    else:
        click.echo("  care events (timestamp-only):")
        for e in payload["care_events"]:
            click.echo(f"    {e}")
        click.echo("  other known event types:")
        for e in payload["known"]:
            if e not in payload["care_events"]:
                click.echo(f"    {e}")


@treatments_grp.command("active")
@click.option("--hours", default=24, type=int, help="Look-back window for candidate records.")
@click.option(
    "--event-type",
    "event_types",
    multiple=True,
    help="Restrict to these eventTypes (repeatable).",
)
@click.pass_context
def treatments_active(ctx: click.Context, hours: int, event_types: tuple[str, ...]) -> None:
    """Duration-bearing treatments still in effect right now.

    Answers "is a temp basal / temp target / profile switch running?" — the
    thing an agent must check before stacking another override.
    """
    from datetime import datetime, timedelta, timezone

    conn = _conn(ctx)
    _require_url(conn)
    end = datetime.now(timezone.utc)
    start = end - timedelta(hours=hours)
    txs = treatments_mod.list_treatments(
        conn=conn,
        count=5000,
        date_gte=start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
    )
    rows = report_mod.active_treatments(
        txs if isinstance(txs, list) else [],
        now=end,
        include_types=list(event_types) or None,
    )
    if _is_json(ctx):
        _emit(ctx, rows)
    elif not rows:
        click.echo("  nothing active")
    else:
        for r in rows:
            detail = []
            for key in ("percent", "absolute", "targetBottom", "targetTop", "profile", "reason"):
                if r.get(key) is not None:
                    detail.append(f"{key}={r[key]}")
            click.echo(
                f"  {r['eventType']:<18} {r['remaining_minutes']:>6.1f}min left  "
                f"(of {r['duration_minutes']:g})  {' '.join(detail)}"
            )


_BASAL_LOOKBACK_HOURS = 12


def _basal_window(
    days: int,
    date_gte: str | None,
    date_lte: str | None,
) -> tuple[Any, Any, str, str | None]:
    """Resolve a report window into (start_dt, end_dt, date_gte, date_lte).

    Explicit ``--from``/``--to`` win; otherwise the window is the last
    ``days`` days ending now. The datetimes are what the basal replay
    integrates over; the strings are what the API query uses.
    """
    from datetime import datetime, timedelta, timezone

    if date_gte:
        start = basal_mod.parse_timestamp(date_gte) or (
            datetime.now(timezone.utc) - timedelta(days=days)
        )
        end = basal_mod.parse_timestamp(date_lte) if date_lte else None
        if end is None:
            end = datetime.now(timezone.utc)
        return start, end, date_gte, date_lte
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    return (
        start,
        end,
        start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        date_lte or end.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
    )


def _basal_report(
    ctx: click.Context,
    conn: dict[str, Any],
    *,
    start: Any,
    end: Any,
    tz: str,
    profile_name: str | None,
) -> dict[str, Any]:
    """Fetch the inputs and replay basal delivery over ``[start, end]``.

    Treatments are fetched from ``_BASAL_LOOKBACK_HOURS`` *before* the window
    so a temp basal or suspend that began earlier and is still running at the
    window start is honoured instead of vanishing.
    """
    from datetime import timedelta

    store, resolved = _basal_profile_store(conn, profile_name)
    limit = 50000
    txs = treatments_mod.list_treatments(
        conn=conn,
        count=limit,
        date_gte=(start - timedelta(hours=_BASAL_LOOKBACK_HOURS)).strftime(
            "%Y-%m-%dT%H:%M:%S.000Z"
        ),
        date_lte=end.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
    )
    _warn_truncation(txs, limit=limit, ctx=ctx)
    return basal_mod.basal_delivery(
        txs if isinstance(txs, list) else [],
        store,
        start=start,
        end=end,
        tz=tz,
        profile_name=resolved,
    )


@report_grp.command("basal")
@click.option("--days", default=7, type=int, help="Window size in days (default 7).")
@click.option("--from", "date_gte", default=None, help="ISO date lower bound (overrides --days).")
@click.option("--to", "date_lte", default=None)
@click.option(
    "--tz", "tz_name", default=None, help="Day-boundary timezone (default: local system tz)."
)
@click.option(
    "--profile",
    "profile_name",
    default=None,
    help="Named profile to replay (default: the active one).",
)
@click.pass_context
def report_basal(
    ctx: click.Context,
    days: int,
    date_gte: str | None,
    date_lte: str | None,
    tz_name: str | None,
    profile_name: str | None,
) -> None:
    """Per-day basal insulin actually delivered — schedule replayed against overrides.

    Integrates the profile's basal schedule over the window, then applies
    ``Temp Basal`` (percent or absolute, later records superseding earlier
    ones) and ``Suspend Pump`` / ``Resume Pump``. Reports scheduled vs
    delivered units so an agent can see how far the loop moved basal.

    Time with no defined rate is reported as ``unknown_minutes``, never as
    0 U/hr, and clipped first/last days are flagged ``partial``.
    """
    conn = _conn(ctx)
    _require_url(conn)
    tz = tz_name or _default_tz_name()
    start, end, _gte, _lte = _basal_window(days, date_gte, date_lte)
    res = _basal_report(ctx, conn, start=start, end=end, tz=tz, profile_name=profile_name)
    if _is_json(ctx):
        _emit(ctx, res)
        return
    if not res["found"]:
        click.echo("  basal delivery could not be computed")
        for w in res["warnings"]:
            click.echo(f"  ⚠ {w}")
        return
    click.echo(f"  profile {res['profile_name'] or '?'}  (schedule tz {res['schedule_tz']})")
    click.echo("  date         scheduled  delivered   temp min  susp min  unknown")
    for d in res["days"]:
        flag = " partial" if d["partial"] else ""
        click.echo(
            f"  {d['date']}  {d['scheduled_units']:>9.2f}  {d['delivered_units']:>9.2f}  "
            f"{d['temp_basal_minutes']:>8.0f}  {d['suspended_minutes']:>8.0f}  "
            f"{d['unknown_minutes']:>7.0f}{flag}"
        )
    t = res["totals"]
    click.echo(
        f"  ── {res['day_count']} day(s): {t['delivered_units']:.2f} U delivered vs "
        f"{t['scheduled_units']:.2f} U scheduled"
    )
    if res["avg_daily_delivered_units"] is not None:
        click.echo(
            f"  avg/full day {res['avg_daily_delivered_units']:.2f} U "
            f"({res['full_day_count']} full day(s))"
        )
    for w in res["warnings"]:
        click.echo(f"  ⚠ {w}")


@report_grp.command("tdd")
@click.option("--days", default=7, type=int, help="Window size in days (default 7).")
@click.option("--from", "date_gte", default=None, help="ISO date lower bound (overrides --days).")
@click.option("--to", "date_lte", default=None)
@click.option(
    "--tz", "tz_name", default=None, help="Day-boundary timezone (default: local system tz)."
)
@click.option(
    "--include-basal",
    is_flag=True,
    default=False,
    help="Add reconstructed basal for a true TDD with a basal/bolus split.",
)
@click.option(
    "--profile",
    "profile_name",
    default=None,
    help="Named profile for --include-basal (default: the active one).",
)
@click.pass_context
def report_tdd(
    ctx: click.Context,
    days: int,
    date_gte: str | None,
    date_lte: str | None,
    tz_name: str | None,
    include_basal: bool,
    profile_name: str | None,
) -> None:
    """Per-day bolus insulin + carbs totals from treatment records.

    By default basal delivery is NOT included (a Temp Basal is a rate, not a
    dose), so the payload carries ``includes_basal: false``. Pass
    --include-basal to replay the profile's basal schedule against temp basals
    and suspends and get a true TDD with a basal/bolus split.
    """
    from datetime import datetime, timedelta, timezone

    conn = _conn(ctx)
    _require_url(conn)
    tz = tz_name or _default_tz_name()
    if not date_gte:
        end = datetime.now(timezone.utc)
        start = end - timedelta(days=days)
        date_gte = start.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        date_lte = date_lte or end.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    limit = 50000
    txs = treatments_mod.list_treatments(
        conn=conn,
        count=limit,
        date_gte=date_gte,
        date_lte=date_lte,
    )
    _warn_truncation(txs, limit=limit, ctx=ctx)
    res = report_mod.treatment_totals(txs if isinstance(txs, list) else [], tz=tz)

    if include_basal:
        start_dt, end_dt, _gte, _lte = _basal_window(days, date_gte, date_lte)
        basal_res = _basal_report(
            ctx, conn, start=start_dt, end=end_dt, tz=tz, profile_name=profile_name
        )
        full = basal_mod.true_tdd(res, basal_res)
        full["bolus_only"] = res
        full["basal"] = basal_res
        if _is_json(ctx):
            _emit(ctx, full)
            return
        if not full["days"]:
            click.echo("  no data in window")
            return
        click.echo("  date          bolus    basal    total   basal%")
        for d in full["days"]:
            basal_u = f"{d['basal_units']:>7.2f}" if d["basal_units"] is not None else "      ?"
            total_u = f"{d['total_units']:>7.2f}" if d["total_units"] is not None else "      ?"
            pct = f"{d['basal_percent']:>6.1f}%" if d["basal_percent"] is not None else "      ?"
            flag = " partial" if d["partial"] else ""
            click.echo(
                f"  {d['date']}  {d['bolus_units']:>7.2f}  {basal_u}  {total_u}  {pct}{flag}"
            )
        tot = full["totals"]
        basal_txt = f"{tot['basal_units']:.2f}" if tot["basal_units"] is not None else "?"
        total_txt = f"{tot['total_units']:.2f}" if tot["total_units"] is not None else "?"
        click.echo(
            f"  ── {full['day_count']} day(s): {tot['bolus_units']:.2f} U bolus + "
            f"{basal_txt} U basal = {total_txt} U"
        )
        if full["avg_daily_total_units"] is not None:
            click.echo(
                f"  avg/full day {full['avg_daily_total_units']:.2f} U "
                f"(basal {full['basal_percent']:.1f}% of total)"
            )
        for w in full["warnings"]:
            click.echo(f"  ⚠ {w}")
        return

    if _is_json(ctx):
        _emit(ctx, res)
    elif not res["days"]:
        click.echo("  no treatments in window")
    else:
        click.echo("  date          insulin   boluses    carbs   carb events")
        for d in res["days"]:
            click.echo(
                f"  {d['date']}  {d['insulin_units']:>8.2f}  {d['bolus_count']:>7d}  "
                f"{d['carbs_g']:>7.1f}  {d['carb_event_count']:>11d}"
            )
        t = res["totals"]
        click.echo(
            f"  ── {res['day_count']} day(s): {t['insulin_units']:.2f}U bolus, "
            f"{t['carbs_g']:.0f}g carbs; avg/day "
            f"{res['avg_daily_insulin_units']:.2f}U / {res['avg_daily_carbs_g']:.0f}g"
        )
        click.echo(
            "  (bolus only — basal delivery is not included; pass --include-basal for a true TDD)"
        )


@report_grp.command("day")
@click.option(
    "--date",
    "date_str",
    default=None,
    help="Calendar day YYYY-MM-DD (default: today in the --tz zone).",
)
@click.option(
    "--tz",
    "tz_name",
    default=None,
    help="Day-boundary timezone (default: local system tz).",
)
@click.option(
    "--units",
    "units_flag",
    default=None,
    type=click.Choice(["mg/dl", "mmol", "mmol/l"]),
    help="Override session units for the glucose blocks.",
)
@click.option(
    "--include-basal",
    is_flag=True,
    default=False,
    help="Add reconstructed basal delivery for the day (needs a profile).",
)
@click.option(
    "--profile",
    "profile_name",
    default=None,
    help="Named profile for --include-basal (default: the active one).",
)
@click.pass_context
def report_day(
    ctx: click.Context,
    date_str: str | None,
    tz_name: str | None,
    units_flag: str | None,
    include_basal: bool,
    profile_name: str | None,
) -> None:
    """One-day clinical snapshot: glucose, bands, hypos, insulin, events.

    Composes what would otherwise take five commands for a single calendar
    day (day boundary = --tz): glucose summary (mean/CV/GMI/min/max),
    consensus band split plus the level-2 extremes (<54 / >250 mg/dL),
    distinct hypo events, bolus insulin + carbs totals (bolus-only, like
    `report tdd`), a per-event-type treatment breakdown and the care-portal
    events. A date with no data is `found: false`; an unfinished day is
    flagged `day_in_progress`.
    """
    conn = _conn(ctx)
    _require_url(conn)
    tz = tz_name or _default_tz_name()
    units = units_flag or conn.get("units", "mg/dl")
    try:
        window = day_report_mod.day_window(date_str or _today_in(tz), tz=tz)
        entries = entries_mod.list_entries(
            conn=conn,
            count=_REPORT_DAY_FETCH_LIMIT,
            date_gte=window["date_gte"],
            date_lte=window["date_lte"],
        )
        _warn_truncation(entries, limit=_REPORT_DAY_FETCH_LIMIT, ctx=ctx)
        txs = treatments_mod.list_treatments(
            conn=conn,
            count=_REPORT_DAY_FETCH_LIMIT,
            date_gte=window["date_gte"],
            date_lte=window["date_lte"],
        )
        _warn_truncation(txs, limit=_REPORT_DAY_FETCH_LIMIT, ctx=ctx)
        res = day_report_mod.day_report(
            entries if isinstance(entries, list) else [],
            txs if isinstance(txs, list) else [],
            date=window["date"],
            units=units,
            tz=tz,
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    if include_basal:
        basal_res = _basal_report(
            ctx,
            conn,
            start=window["start"],
            end=window["end"],
            tz=tz,
            profile_name=profile_name,
        )
        row = next(
            (d for d in basal_res.get("days") or [] if d.get("date") == window["date"]),
            None,
        )
        res["basal"] = {
            "found": bool(row) and bool(basal_res.get("found")),
            "profile_name": basal_res.get("profile_name"),
            "warnings": list(basal_res.get("warnings") or []),
            **(row or {}),
        }

    if _is_json(ctx):
        _emit(ctx, res)
        return
    _render_day_report(ctx, res, units)


def _today_in(tz_name: str) -> str:
    """Today's calendar date in ``tz_name`` as YYYY-MM-DD."""
    try:
        from zoneinfo import ZoneInfo

        tz = ZoneInfo(tz_name)
    except (KeyError, ValueError, ImportError):
        tz = None
    from datetime import datetime

    now = datetime.now(tz) if tz else datetime.now()
    return now.strftime("%Y-%m-%d")


_REPORT_DAY_FETCH_LIMIT = 50000


def _render_day_report(ctx: click.Context, res: dict[str, Any], units: str) -> None:
    """Human rendering for `report day` (JSON is the agent-facing output)."""
    mmol = _is_mmol_units(units)
    head = f"  report day {res['date']} (tz: {res['tz']})"
    if res["day_in_progress"]:
        head += "  [day in progress]"
    click.echo(head)
    if not res["found"]:
        click.echo("  no CGM readings and no treatments for this date")
        for w in res["warnings"]:
            click.echo(f"  ⚠ {w}")
        return

    g = res["glucose"] or {}
    mean = g.get("mean_mmol") if mmol else g.get("mean_mgdl")
    mn = g.get("min_mmol") if mmol else g.get("min_mgdl")
    mx = g.get("max_mmol") if mmol else g.get("max_mgdl")
    click.echo(f"  readings: {g.get('count', 0)}")
    click.echo(
        f"  mean {_fmt_glucose(mean, mmol)}  min {_fmt_glucose(mn, mmol)}  "
        f"max {_fmt_glucose(mx, mmol)}  CV {g.get('cv_pct')}%  GMI {g.get('gmi_pct')}%"
    )
    if g.get("first_reading"):
        click.echo(f"  first {g['first_reading']}  last {g['last_reading']}")

    b = res["bands"] or {}
    lo, hi = b.get("low_threshold"), b.get("high_threshold")
    click.echo(
        f"  TIR ({lo}–{hi}): {b.get('tir_pct', 0)}%   "
        f"TBR: {b.get('tbr_pct', 0)}%   TAR: {b.get('tar_pct', 0)}%"
    )
    l2_lo = b.get("below_54_count")
    l2_hi = b.get("above_250_count")
    l2_lo_txt = "?" if l2_lo is None else str(l2_lo)
    l2_hi_txt = "?" if l2_hi is None else str(l2_hi)
    click.echo(f"  <54 mg/dL: {l2_lo_txt} readings   >250 mg/dL: {l2_hi_txt} readings")
    click.echo(f"  hypo events: {res['hypo_count']}")
    for ev in res["hypo_events"][:5]:
        click.echo(
            f"    - {ev.get('start')} ({ev.get('duration_min')} min, min {ev.get('min_mgdl')})"
        )

    ins = res["insulin"] or {}
    basal_txt = ""
    basal = res.get("basal")
    if basal and basal.get("found"):
        basal_txt = f" + {basal['delivered_units']}U basal (scheduled {basal['scheduled_units']}U)"
    click.echo(
        f"  insulin: {ins.get('bolus_units', 0)}U in {ins.get('bolus_count', 0)} bolus(es); "
        f"{ins.get('carbs_g', 0)}g carbs{basal_txt}"
    )
    click.echo(f"  treatments: {res['treatment_count']}")
    if res["events_by_type"]:
        parts = [f"{k} ×{v}" for k, v in res["events_by_type"].items()]
        click.echo("    " + ", ".join(parts))
    if res["care_events"]:
        click.echo("  care events:")
        for ev in res["care_events"]:
            click.echo(
                f"    - {ev['event_type']}{(' @ ' + ev['timestamp']) if ev['timestamp'] else ''}"
            )
    for w in res["warnings"]:
        click.echo(f"  ⚠ {w}")
    if not res.get("basal"):
        click.echo("  (insulin is bolus-only — pass --include-basal for reconstructed basal)")


# ─── v2.12.0: report logbook — the multi-day treatment log ─────────────────


def _render_logbook_events(
    ctx: click.Context, rows: list[dict[str, Any]], units: str, limit: int
) -> None:
    """Human event-table for one logbook day (JSON is the agent-facing output)."""
    mmol = _is_mmol_units(units)
    shown = rows[:limit]
    for row in shown:
        parts = [f"  {row.get('time') or '??:??':<5}  {row['event_type']}"]
        if row.get("insulin") is not None:
            parts.append(f"{row['insulin']}U insulin")
        if row.get("carbs_g") is not None:
            parts.append(f"{row['carbs_g']}g carbs")
        if row.get("bg_mgdl") is not None:
            if mmol:
                parts.append(f"bg {report_mod._from_mgdl(row['bg_mgdl'], 'mmol/l')} mmol/L")
            else:
                parts.append(f"bg {row['bg_mgdl']} mg/dL")
        if row.get("duration_minutes") is not None:
            parts.append(f"{row['duration_minutes']} min")
        if row.get("rate") is not None:
            parts.append(f"rate {row['rate']}U/h")
        if row.get("note"):
            parts.append(f"note: {row['note']}")
        click.echo(" | ".join(parts))
    hidden = len(rows) - len(shown)
    if hidden > 0:
        click.echo(f"  … and {hidden} more events today (JSON is never cut)")


def _render_logbook(ctx: click.Context, res: dict[str, Any], units: str, limit: int) -> None:
    """Human rendering for `report logbook` (JSON is the agent-facing output)."""
    mmol = _is_mmol_units(units)
    head = f"  report logbook {res['from_date']} → {res['to_date']} (tz: {res['tz']})"
    click.echo(head)
    if not res["found"]:
        click.echo("  no CGM readings and no treatments in the whole window")
        for w in res["warnings"]:
            click.echo(f"  ⚠ {w}")
        return

    wb = res["window"].get("bands") or {}
    wt = res["window"].get("totals") or {}
    click.echo(
        f"  window TIR ({wb.get('low_threshold')}–{wb.get('high_threshold')}): "
        f"{wb.get('tir_pct', 0)}%   TBR: {wb.get('tbr_pct', 0)}%   TAR: {wb.get('tar_pct', 0)}%"
    )
    click.echo(
        f"  insulin: {wt.get('insulin_units', 0)}U in {wt.get('bolus_count', 0)} bolus(es); "
        f"{wt.get('carbs_g', 0)}g carbs (bolus only, basal not included)"
    )
    if res["events_by_type"]:
        parts = [f"{k} ×{v}" for k, v in res["events_by_type"].items()]
        click.echo("    " + ", ".join(parts))

    for d in res["days"]:
        head = f"  ── {d['date']}"
        if d["day_in_progress"]:
            head += "  [day in progress]"
        click.echo(head)
        g = d["glucose"] or {}
        if g:
            mean = g.get("mean_mmol") if mmol else g.get("mean_mgdl")
            mn = g.get("min_mmol") if mmol else g.get("min_mgdl")
            mx = g.get("max_mmol") if mmol else g.get("max_mgdl")
            click.echo(
                f"    {g.get('count', 0)} readings  mean {_fmt_glucose(mean, mmol)}  "
                f"min {_fmt_glucose(mn, mmol)}  max {_fmt_glucose(mx, mmol)}  "
                f"TIR {(d['bands'] or {}).get('tir_pct', 0)}%"
            )
            click.echo(f"    hypo events: {d['hypo_count']}")
        else:
            click.echo("    no CGM readings this day")
        ins = d["insulin"]
        if ins:
            click.echo(
                f"    insulin: {ins.get('bolus_units', 0)}U in {ins.get('bolus_count', 0)} "
                f"bolus(es); {ins.get('carbs_g', 0)}g carbs"
            )
        if d["events"]:
            _render_logbook_events(ctx, d["events"], units, limit)
        elif not d["found"]:
            click.echo("    no treatments and no readings this day")
        for w in d["warnings"]:
            click.echo(f"    ⚠ {w}")
    for w in res["warnings"]:
        click.echo(f"  ⚠ {w}")


@report_grp.command("logbook")
@click.option(
    "--days",
    default=3,
    type=int,
    help="Window size ending at --to or today (default 3).",
)
@click.option(
    "--from",
    "date_from",
    default=None,
    help="First day YYYY-MM-DD (overrides --days).",
)
@click.option(
    "--to",
    "date_to",
    default=None,
    help="Last day YYYY-MM-DD (default: today in the --tz zone).",
)
@click.option(
    "--tz",
    "tz_name",
    default=None,
    help="Day-boundary timezone (default: local system tz).",
)
@click.option(
    "--units",
    "units_flag",
    default=None,
    type=click.Choice(["mg/dl", "mmol", "mmol/l"]),
    help="Override session units for the glucose blocks.",
)
@click.option(
    "--low",
    type=float,
    default=None,
    help="Band low threshold in mg/dL (default 70).",
)
@click.option(
    "--high",
    type=float,
    default=None,
    help="Band high threshold in mg/dL (default 180).",
)
@click.option(
    "--limit",
    default=20,
    type=int,
    help="Max event rows per day printed (JSON is never cut).",
)
@click.pass_context
def report_logbook(
    ctx: click.Context,
    days: int,
    date_from: str | None,
    date_to: str | None,
    tz_name: str | None,
    units_flag: str | None,
    low: float | None,
    high: float | None,
    limit: int,
) -> None:
    """The multi-day treatment logbook: date-by-date CGM bands + event log.

    The web UI's Reports ▸ Logbook as a CLI command. For each calendar day
    (day boundary = --tz) it prints the glucose summary, the band split with
    the level-2 extremes, distinct hypo events, bolus insulin + carbs and the
    ordered treatment event log. A date with no data is `found: false`, never
    a zero day; an unfinished day is flagged `day_in_progress`.
    """
    conn = _conn(ctx)
    _require_url(conn)
    tz = tz_name or _default_tz_name()
    units = units_flag or conn.get("units", "mg/dl")
    if days < 1:
        raise click.ClickException("--days must be at least 1")
    try:
        import datetime as _dt

        to_date = date_to or _today_in(tz)
        if date_from:
            from_date = date_from
        else:
            end_day = (
                _dt.datetime.strptime(to_date, "%Y-%m-%d").replace(tzinfo=_dt.timezone.utc).date()
            )
            from_date = (end_day - _dt.timedelta(days=days - 1)).strftime("%Y-%m-%d")
        win_from = day_report_mod.day_window(from_date, tz=tz)
        win_to = day_report_mod.day_window(to_date, tz=tz)
        entries = entries_mod.list_entries(
            conn=conn,
            count=_REPORT_DAY_FETCH_LIMIT,
            date_gte=win_from["date_gte"],
            date_lte=win_to["date_lte"],
        )
        _warn_truncation(entries, limit=_REPORT_DAY_FETCH_LIMIT, ctx=ctx)
        txs = treatments_mod.list_treatments(
            conn=conn,
            count=_REPORT_DAY_FETCH_LIMIT,
            date_gte=win_from["date_gte"],
            date_lte=win_to["date_lte"],
        )
        _warn_truncation(txs, limit=_REPORT_DAY_FETCH_LIMIT, ctx=ctx)
        res = logbook_mod.build_logbook(
            entries if isinstance(entries, list) else [],
            txs if isinstance(txs, list) else [],
            from_date=from_date,
            to_date=to_date,
            units=units,
            tz=tz,
            low=low,
            high=high,
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    if _is_json(ctx):
        _emit(ctx, res)
        return
    _render_logbook(ctx, res, units, limit)


# ─── rig health: devicestatus payload parsing + consumable age counters ────


def _health_level_line(label: str, level: str) -> str:
    """One human status line, prefixed with a severity marker."""
    mark = {"ok": "✔", "info": "·", "warn": "⚠", "urgent": "✖", "unknown": "?"}.get(level, "?")
    return f"  {mark} {label:<12} {level}"


@devicestatus_grp.command("pump")
@click.option(
    "--count",
    default=10,
    type=int,
    help="How many recent records to scan for a pump document (default 10).",
)
@click.pass_context
def devicestatus_pump(ctx: click.Context, count: int) -> None:
    """Latest pump battery / reservoir / suspend state, parsed.

    Scans back over the last --count devicestatus records because a rig with
    several uploaders interleaves records that carry no pump document.
    """
    conn = _conn(ctx)
    _require_url(conn)
    recs = ds_mod.latest(count=count, conn=conn)
    res = health_mod.pump_status(recs if isinstance(recs, list) else [])
    if _is_json(ctx):
        _emit(ctx, res)
        return
    if not res["found"]:
        click.echo(f"  no pump data in the last {count} devicestatus records")
        return
    batt = (
        f"{res['battery_percent']:g}%"
        if res["battery_percent"] is not None
        else (f"{res['battery_voltage']:g}V" if res["battery_voltage"] is not None else "?")
    )
    reservoir = f"{res['reservoir_units']:g}U" if res["reservoir_units"] is not None else "?"
    click.echo(f"  device      {res['device']}")
    click.echo(f"  age         {res['age_minutes']}min")
    click.echo(f"  battery     {batt} ({res['battery_level']})")
    click.echo(f"  reservoir   {reservoir} ({res['reservoir_level']})")
    click.echo(
        f"  status      {res['status']} suspended={res['suspended']} bolusing={res['bolusing']}"
    )
    for w in res["warnings"]:
        click.echo(f"  ⚠ {w}")


@devicestatus_grp.command("uploader")
@click.option("--count", default=10, type=int, help="Records to scan (default 10).")
@click.pass_context
def devicestatus_uploader(ctx: click.Context, count: int) -> None:
    """Latest uploader (phone / rig) battery level."""
    conn = _conn(ctx)
    _require_url(conn)
    recs = ds_mod.latest(count=count, conn=conn)
    res = health_mod.uploader_status(recs if isinstance(recs, list) else [])
    if _is_json(ctx):
        _emit(ctx, res)
        return
    if not res["found"]:
        click.echo(f"  no uploader battery in the last {count} devicestatus records")
        return
    pct = f"{res['battery_percent']:g}%" if res["battery_percent"] is not None else "?"
    click.echo(f"  {res['device']}  battery {pct} ({res['level']}), {res['age_minutes']}min old")
    for w in res["warnings"]:
        click.echo(f"  ⚠ {w}")


@devicestatus_grp.command("loop")
@click.option("--count", default=10, type=int, help="Records to scan (default 10).")
@click.option(
    "--stale-minutes",
    default=health_mod.LOOP_STALE_WARN_MIN,
    type=float,
    help="Minutes since the last loop cycle that counts as stale (default 30).",
)
@click.pass_context
def devicestatus_loop(ctx: click.Context, count: int, stale_minutes: float) -> None:
    """Latest closed-loop cycle (Loop / OpenAPS / AAPS), normalised.

    Reports whether the last cycle was enacted, the temp basal it set, IOB/COB
    and how long ago it ran — a loop that stopped reporting is the failure
    mode that matters.
    """
    conn = _conn(ctx)
    _require_url(conn)
    recs = ds_mod.latest(count=count, conn=conn)
    res = health_mod.loop_status(
        recs if isinstance(recs, list) else [],
        stale_warn_minutes=stale_minutes,
        stale_urgent_minutes=stale_minutes * 2,
    )
    if _is_json(ctx):
        _emit(ctx, res)
        return
    if not res["found"]:
        click.echo(f"  no loop/openaps data in the last {count} devicestatus records")
        return
    click.echo(f"  {res['flavour']} {res['name'] or ''} {res['version'] or ''} on {res['device']}")
    click.echo(f"  last cycle  {res['age_minutes']}min ago (enacted={res['enacted']})")
    if res["rate"] is not None:
        click.echo(f"  temp basal  {res['rate']:g} U/hr for {res['duration_minutes']}min")
    click.echo(f"  iob={res['iob']} cob={res['cob']}")
    for w in res["warnings"]:
        click.echo(f"  ⚠ {w}")


@report_grp.command("device-health")
@click.option("--count", default=50, type=int, help="Devicestatus records to examine.")
@click.option(
    "--stale-minutes",
    default=health_mod.DEVICESTATUS_STALE_WARN_MIN,
    type=float,
    help="Silence after which a device counts as stale (default 30).",
)
@click.pass_context
def report_device_health(ctx: click.Context, count: int, stale_minutes: float) -> None:
    """Composed rig health: pump + uploader + loop + which devices went quiet.

    One call answers "is the hardware OK?". ``level`` in the JSON payload is
    the worst of the sections, so an agent can branch on a single field.
    """
    conn = _conn(ctx)
    _require_url(conn)
    recs = ds_mod.latest(count=count, conn=conn)
    res = health_mod.device_health(
        recs if isinstance(recs, list) else [],
        stale_minutes=stale_minutes,
    )
    if _is_json(ctx):
        _emit(ctx, res)
        return
    click.echo(f"  overall: {res['level']}  ({res['records_examined']} records examined)")
    click.echo(_health_level_line("pump", res["pump"]["level"]))
    click.echo(_health_level_line("uploader", res["uploader"]["level"]))
    click.echo(_health_level_line("loop", res["loop"]["level"]))
    for dev in res["devices"]:
        age = dev["age_minutes"]
        click.echo(
            f"    {dev['device']:<28} last seen {age}min ago{' STALE' if dev['stale'] else ''}"
        )
    for w in res["warnings"]:
        click.echo(f"  ⚠ {w}")
    if not res["warnings"]:
        click.echo("  no warnings")


# ─── report: data trustworthiness (accuracy + capture) ─────────────────────
#
# TIR/GMI/AGP/MAGE all answer "how good is the glucose?". These two answer the
# question that has to come first: "is the glucose data real?".


@report_grp.command("loop")
@click.option("--days", default=3, type=int, help="Window size in days (default 3).")
@click.option("--from", "date_gte", default=None, help="ISO lower bound (overrides --days).")
@click.option("--to", "date_lte", default=None, help="ISO upper bound.")
@click.option(
    "--count",
    default=10000,
    type=int,
    help="Max devicestatus records to fetch (scan depth, default 10000).",
)
@click.option(
    "--stale-minutes",
    default=health_mod.LOOP_STALE_WARN_MIN,
    type=float,
    help="Minutes since the last cycle that counts as stale (default 30).",
)
@click.pass_context
def report_loop(
    ctx: click.Context,
    days: int,
    date_gte: str | None,
    date_lte: str | None,
    count: int,
    stale_minutes: float,
) -> None:
    """Closed-loop automation summary — cadence, enactments, failures, IOB/COB.

    Aggregates every ``loop``/``openaps`` devicestatus document in the window
    (Loop / OpenAPS / AndroidAPS post one per cycle) — unlike
    ``devicestatus loop`` which shows only the latest cycle. Answers: how
    regular is the loop, what fraction enacted, what failed, what did it
    decide on.

    A window with no loop documents returns ``found: false`` — unknown rig
    state, never a healthy loop. ``commanded_basal`` is what the loop
    *commanded* (rate x duration of enacted temps), not pump-confirmed
    delivery; ``report basal`` is the schedule-replay cross-check.
    """
    conn = _conn(ctx)
    _require_url(conn)
    start, end, gte, lte = _basal_window(days, date_gte, date_lte)
    recs = ds_mod.list_devicestatus(
        conn=conn,
        count=count,
        date_gte=gte,
        date_lte=lte,
    )
    _warn_truncation(recs, limit=count, ctx=ctx)
    res = loop_report_mod.loop_report(
        recs if isinstance(recs, list) else [],
        start=start,
        end=end,
        stale_warn_minutes=stale_minutes,
        stale_urgent_minutes=stale_minutes * 2,
    )
    if _is_json(ctx):
        _emit(ctx, res)
        return
    if not res["found"]:
        click.echo(f"  no loop/openaps data in {count} devicestatus records in the window")
        for w in res["warnings"]:
            click.echo(f"  ⚠ {w}")
        return
    span = res["span"]
    click.echo(
        f"  {res['cycle_count']} cycles over {span['hours']:g}h — "
        f"{res['enacted']['pct']:g}% enacted"
        + (
            f", {', '.join(f'{k} x{v}' for k, v in res['flavours'].items())}"
            if res["flavours"]
            else ""
        )
    )
    if res["devices"]:
        click.echo(f"  devices: {', '.join(res['devices'])}")
    cad = res["cadence"]
    if cad["count"]:
        click.echo(
            f"  cadence   median {cad['median_minutes']:g}min, mean {cad['mean_minutes']:g}min, "
            f"max {cad['max_minutes']:g}min"
        )
    click.echo(
        f"  enacted   {res['enacted']['count']}/{res['cycle_count']}"
        + (
            f", ack received {res['enacted']['received']['count']}"
            if res["enacted"]["received"]["count"]
            else ""
        )
        + f"; suggestion-only {res['suggestion_only']['count']}"
    )
    f = res["failures"]
    if f["count"]:
        top = ", ".join(f"{r['reason']!r} x{r['count']}" for r in f["reasons"][:3])
        click.echo(f"  failures  {f['count']} ({f['pct']:g}%) — {top}")
    else:
        click.echo("  failures  none")
    for label, key in (("iob", "iob"), ("cob", "cob"), ("bolus rec", "recommended_bolus")):
        s = res[key]
        if s["present"]:
            click.echo(
                f"  {label:<9} n={s['present']}  mean {s['mean']:g}  median {s['median']:g}  max {s['max']:g}"
            )
    cb = res["commanded_basal"]
    click.echo(
        f"  temps     {cb['enacted_temp_minutes']:g}min enacted, {cb['units']:.2f} U commanded"
    )
    last = res["last"]
    age = f"{last['age_minutes']:g}min ago" if last["age_minutes"] is not None else "?"
    last_txt = f"last cycle {age}, enacted={last['enacted']}"
    if last["rate"] is not None:
        last_txt += f", {last['rate']:g} U/hr x{last['duration_minutes']:g}min"
    click.echo(f"  {last_txt}")
    for w in res["warnings"]:
        click.echo(f"  ⚠ {w}")


@report_grp.command("accuracy")
@click.option("--days", default=14, type=int, help="Look-back window in days (default 14)")
@click.option("--from", "date_gte", default=None, help="ISO lower bound (overrides --days)")
@click.option("--to", "date_lte", default=None, help="ISO upper bound")
@click.option(
    "--window-minutes",
    default=calibration_mod.DEFAULT_PAIR_WINDOW_MIN,
    type=float,
    help="Max minutes between a meter reading and the sensor reading it is paired with",
)
@click.option(
    "--include-sensor-meter",
    is_flag=True,
    default=False,
    help="Also use `BG Check` treatments whose glucoseType is Sensor (normally excluded — "
    "scoring the CGM against itself measures nothing)",
)
@click.option("--units", "units_flag", default=None, type=click.Choice(["mg/dl", "mmol", "mmol/l"]))
@click.option("--min-pairs", default=5, type=int, help="Pairs required before a verdict is given")
@click.option("--limit", default=20, type=int, help="Max pairs to print (JSON carries more)")
@click.pass_context
def report_accuracy(
    ctx: click.Context,
    days: int,
    date_gte: str | None,
    date_lte: str | None,
    window_minutes: float,
    include_sensor_meter: bool,
    units_flag: str | None,
    min_pairs: int,
    limit: int,
) -> None:
    """Meter vs sensor — MARD, bias, %15/20/40 agreement, Clarke error grid.

    Pairs every finger-stick (`mbg` entries AND `BG Check` treatments) with the
    nearest sensor reading, then scores the sensor against it. This is the only
    report here with an external reference: everything else grades the CGM
    using the CGM.

    Zone D/E pairs are called out separately because they are the ones that
    would have driven the WRONG treatment — a D is a real hypo the sensor said
    was fine. Below `--min-pairs` matches the verdict is withheld
    (`found: false`) rather than computed off a handful of sticks.
    """
    conn = _conn(ctx)
    _require_url(conn)
    units = units_flag or conn.get("units", "mg/dl")
    rows, gte, lte = _entries_window(ctx, conn, days=days, date_gte=date_gte, date_lte=date_lte)
    txs = treatments_mod.list_treatments(conn=conn, count=10000, date_gte=gte, date_lte=lte)
    res = calibration_mod.accuracy_report(
        rows,
        treatments=txs if isinstance(txs, list) else [],
        window_minutes=window_minutes,
        include_sensor_sourced=include_sensor_meter,
        units=units,
        min_pairs=min_pairs,
    )
    if _is_json(ctx):
        _emit(ctx, {"window_start": gte, "window_end": lte, **res})
        return
    click.echo(
        f"  {res['pairs']} matched pair(s) from {res['references']} meter reading(s)"
        f"  [{res['level']}]"
    )
    if not res["pairs"]:
        for w in res["warnings"]:
            click.echo(f"  ⚠ {w}")
        return
    click.echo(f"  MARD           {res['mard_pct']}%   (median {res['median_ard_pct']}%)")
    click.echo(f"  bias           {res['bias_mgdl']} mg/dL   MAD {res['mad_mgdl']} mg/dL")
    click.echo(
        f"  agreement      15/15 {res['within_15_15_pct']}%"
        f"   20/20 {res['within_20_20_pct']}%   40/40 {res['within_40_40_pct']}%"
    )
    c = res["clarke"]
    click.echo(
        f"  Clarke         A={c['A']} B={c['B']} C={c['C']} D={c['D']} E={c['E']}"
        f"   (A+B {c['a_b_pct']}%)"
    )
    click.echo("  by range       pairs    MARD%    bias")
    for bucket in ("hypo", "target", "hyper"):
        b = res["by_range"][bucket]
        click.echo(
            f"    {bucket:<12} {b['pairs']:>5}   {b['mard_pct']!s:>6}   {b['bias_mgdl']!s:>6}"
        )
    click.echo("  meter    sensor    Δ      zone   when")
    for p in res["pairs_detail"][:limit]:
        click.echo(
            f"  {p['meter_mgdl']!s:>6}   {p['sensor_mgdl']!s:>6}  {p['diff_mgdl']!s:>6}"
            f"     {p['clarke_zone']}     {p['meter_date'][:19]}"
        )
    for w in res["warnings"]:
        click.echo(f"  ⚠ {w}")


@report_grp.command("data-quality")
@click.option("--days", default=14, type=int, help="Look-back window in days (default 14)")
@click.option("--from", "date_gte", default=None, help="ISO lower bound (overrides --days)")
@click.option("--to", "date_lte", default=None, help="ISO upper bound")
@click.option(
    "--interval",
    default=quality_mod.DEFAULT_INTERVAL_MIN,
    type=float,
    help="Expected minutes between readings (default 5)",
)
@click.option(
    "--min-gap",
    default=None,
    type=float,
    help="Minimum minutes of silence to count as a gap (default: 3 x --interval)",
)
@click.option(
    "--exclude-warmup",
    is_flag=True,
    default=False,
    help="Discount sensor warm-up after each Sensor Start/Change from the expected count",
)
@click.option("--warmup-minutes", default=120.0, type=float, help="Warm-up length (default 120)")
@click.option("--tz", "tz_name", default=None, help="Timezone for the per-day breakdown")
@click.pass_context
def report_data_quality(
    ctx: click.Context,
    days: int,
    date_gte: str | None,
    date_lte: str | None,
    interval: float,
    min_gap: float | None,
    exclude_warmup: bool,
    warmup_minutes: float,
    tz_name: str | None,
) -> None:
    """CGM capture completeness — expected vs actual readings, gaps, hygiene.

    Run this BEFORE trusting `report tir`/`gmi`/`agp`. Those weight the
    readings they were handed equally, so a window that is 55% empty still
    yields a confident TIR; this command is what tells you it was 55% empty.

    `--exclude-warmup` removes the ~2h of expected silence after each sensor
    change from the denominator by composing with the same Care Portal events
    `sensors sessions` uses. Gaps covered by a warm-up are still LISTED, marked
    `explained: true` — a dead uploader must not be able to hide behind a
    sensor change.
    """
    conn = _conn(ctx)
    _require_url(conn)
    tz = tz_name or _default_tz_name()
    rows, gte, lte = _entries_window(
        ctx, conn, days=days, date_gte=date_gte, date_lte=date_lte, type_="sgv"
    )
    exclude = None
    if exclude_warmup:
        txs = treatments_mod.list_treatments(conn=conn, count=10000, date_gte=gte, date_lte=lte)
        sessions = sensors_mod.sensor_sessions(txs if isinstance(txs, list) else [])
        exclude = quality_mod.warmup_windows(sessions, warmup_minutes=warmup_minutes)
    res = quality_mod.capture_report(
        rows,
        expected_interval_minutes=interval,
        min_gap_minutes=min_gap,
        start=gte,
        end=lte,
        tz=tz,
        exclude_windows=exclude,
    )
    if _is_json(ctx):
        _emit(ctx, res)
        return
    if not res["found"]:
        click.echo(f"  no usable sgv entries between {gte[:19]} and {lte[:19]}")
        for w in res["warnings"]:
            click.echo(f"  ⚠ {w}")
        return
    click.echo(
        f"  capture   {res['capture_pct']}%  "
        f"({res['readings']} of {res['expected']} expected over {res['window_hours']}h)"
        f"  [{res['level']}]"
    )
    if res["excluded_hours"]:
        click.echo(f"  excluded  {res['excluded_hours']}h of warm-up / no-sensor time")
    click.echo(
        f"  gaps      {res['gap_count']}  longest {res['longest_gap_minutes']}min"
        f"  total {res['total_gap_minutes']}min"
    )
    click.echo(
        f"  hygiene   {res['duplicates']} duplicate ts, "
        f"{res['out_of_order']} out-of-order, {res['noise_flagged']} noisy"
    )
    click.echo("  date         count   expected   capture%   gaps")
    for d in res["days"]:
        flag = " (partial)" if d["partial"] else ""
        click.echo(
            f"  {d['date']}   {d['count']:>5}   {d['expected']:>8}"
            f"   {d['capture_pct']!s:>8}   {d['gaps']:>4}{flag}"
        )
    for w in res["warnings"]:
        click.echo(f"  ⚠ {w}")


@report_grp.command("ages")
@click.option(
    "--days",
    default=45,
    type=int,
    help="Look-back window for change events (default 45 — BAGE runs to 15 days).",
)
@click.option("--from", "date_gte", default=None, help="ISO lower bound (overrides --days).")
@click.pass_context
def report_ages(ctx: click.Context, days: int, date_gte: str | None) -> None:
    """CAGE / SAGE / IAGE / BAGE — hours since site, sensor, insulin, battery change.

    Computed locally from Care Portal treatments, so it works with a
    read-only token and even when the server-side plugins are disabled. A
    counter with no matching event reports ``found: false`` rather than 0h.
    """
    from datetime import datetime, timedelta, timezone

    conn = _conn(ctx)
    _require_url(conn)
    if not date_gte:
        start = datetime.now(timezone.utc) - timedelta(days=days)
        date_gte = start.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    limit = 5000
    txs = treatments_mod.list_treatments(conn=conn, count=limit, date_gte=date_gte)
    _warn_truncation(txs, limit=limit, ctx=ctx)
    res = health_mod.age_counters(txs if isinstance(txs, list) else [])
    if _is_json(ctx):
        _emit(ctx, res)
        return
    for key, row in res["counters"].items():
        if not row["found"]:
            click.echo(f"  {key.upper():<5} {row['label']:<18} no event in window")
            continue
        click.echo(
            f"  {key.upper():<5} {row['label']:<18} {row['age_hours']:>7.1f}h "
            f"({row['age_days']:.1f}d)  {row['level']}"
        )
    for w in res["warnings"]:
        click.echo(f"  ⚠ {w}")


# ─── v2.16.0: bulk backfill import (array POST /entries + /treatments) ──────


def _read_import_file(file_path: str) -> str:
    if file_path == "-":
        return sys.stdin.read()
    try:
        with open(file_path, encoding="utf-8") as fh:
            return fh.read()
    except OSError as exc:
        raise click.ClickException(f"cannot read {file_path!r}: {exc}") from None


def _export_text(envelope: dict[str, Any], fmt: str) -> str:
    """Serialize an export envelope to the requested file format."""
    if fmt == "json":
        return json.dumps(envelope, indent=2, ensure_ascii=False)
    if fmt == "ndjson":
        return export_mod.to_ndjson(envelope["records"])
    return export_mod.to_csv(
        envelope["records"],
        kind="treatments" if envelope["kind"].endswith("treatments export") else "entries",
    )


def _write_export(
    ctx: click.Context,
    envelope: dict[str, Any],
    *,
    file_path: str,
    fmt: str,
    what: str,
) -> None:
    """Shared writer for `entries export` / `treatments export`.

    Read-only fetches, so — like `profile export` — there is no preview
    step: the file IS the output. Truncation is never silent: a capped run
    warns on stderr AND carries `truncated: true` in the summary and
    envelope, with the hint that a narrower `--from/--to` or a raised
    `--max-records` re-runs it.
    """
    text = _export_text(envelope, fmt)
    if file_path == "-":
        click.echo(text, nl=False)
    else:
        try:
            with open(file_path, "w", encoding="utf-8") as fh:
                fh.write(text + ("" if text.endswith("\n") else "\n"))
        except OSError as exc:
            raise click.ClickException(f"cannot write {file_path!r}: {exc}") from None
        summary = {
            "exported": file_path,
            "format": fmt,
            "kind": envelope["kind"],
            "count": envelope["count"],
            "pages": envelope["pages"],
            "truncated": envelope["truncated"],
            "filters": envelope["filters"],
            "bytes": len(text),
        }
        human = (
            f"exported {envelope['count']} {what} record(s) → {file_path} "
            f"({len(text)} bytes, {envelope['pages']} page(s))"
        )
        if envelope["truncated"]:
            click.echo(
                f"  ⚠ export hit the --max-records cap ({envelope['count']} written): "
                "it is truncated — narrow --from/--to or raise --max-records and re-run",
                err=True,
            )
            human += " [truncated]"
        _emit(ctx, summary, human=human)


def _bulk_import(
    ctx: click.Context,
    *,
    what: str,
    path: str,
    file_path: str,
    fmt: str,
    chunk_size: int,
    skip_invalid: bool,
    apply_: bool,
    coerce_fn: Any,
    coerce_kwargs: dict[str, Any],
    import_fn: Any,
    action: str,
) -> None:
    """Shared engine for `entries import` / `treatments import`.

    Order of operations: read → parse rows → validate every row → refuse the
    run if any row is invalid (unless --skip-invalid) → preview or chunked
    array POST. Validation errors always carry the row index so the caller
    can fix the exact line in the file.
    """
    conn = _conn(ctx)
    _require_url(conn)
    text = _read_import_file(file_path)
    try:
        rows = import_mod.parse_records(text, fmt=fmt, source=file_path)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    canonical: list[dict[str, Any]] = []
    invalid: list[dict[str, str]] = []
    for i, raw in enumerate(rows):
        try:
            canonical.append(coerce_fn(raw, row=i, **coerce_kwargs))
        except ValueError as exc:
            invalid.append({"row": i, "error": str(exc)})
    if invalid and not skip_invalid:
        _emit(
            ctx,
            {
                "dry_run": True,
                "refused": True,
                "parsed": len(rows),
                "valid": len(canonical),
                "invalid": invalid,
            },
            human=f"[refused] {len(invalid)} invalid row(s) of {len(rows)} parsed",
        )
        raise click.ClickException(
            f"{len(invalid)} invalid row(s) (e.g. {invalid[0]['error']}); "
            "fix them or pass --skip-invalid"
        )
    imported = canonical
    if not imported:
        raise click.ClickException(f"no valid rows to import from {file_path!r}")
    n_chunks = max(1, math.ceil(len(imported) / chunk_size))
    if not apply_:
        _emit(
            ctx,
            {
                "dry_run": True,
                "would": f"POST {path}",
                "parsed": len(rows),
                "valid": len(imported),
                "skipped": invalid,
                "chunk_size": chunk_size,
                "chunks": n_chunks,
                "rows_preview": imported[:3],
                "hint": "pass --apply to upload",
            },
            human=(
                f"[preview] {len(imported)}/{len(rows)} {what} row(s) validated → "
                f"{n_chunks} chunk(s); pass --apply to upload"
            ),
        )
        return
    if _dry_run_block(
        ctx,
        f"POST {path} (bulk import: {len(imported)} row(s) in {n_chunks} chunk(s))",
    ):
        return
    res = import_fn(imported, conn=conn, chunk_size=chunk_size)
    res.update({"parsed": len(rows), "skipped": invalid, "chunk_size": chunk_size})
    _maybe_save_session(ctx, action=action, detail=f"posted={res['posted']}/{res['count']}")
    _emit(
        ctx,
        res,
        human=(
            f"posted {res['posted']}/{res['count']} {what} record(s) across "
            f"{len(res['chunks'])} chunk(s)"
            + (f"; skipped {len(invalid)} invalid row(s)" if invalid else "")
        ),
    )


@entries_grp.command("import")
@click.option(
    "--file",
    "file_path",
    required=True,
    help="JSON array / NDJSON / CSV file of entry rows, or '-' for stdin.",
)
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["auto", "json", "ndjson", "csv"]),
    default="auto",
    show_default=True,
    help="Row format (auto detects JSON array, NDJSON or CSV).",
)
@click.option(
    "--device", default="cli-anything-nightscout", help="Device stamped on rows without one."
)
@click.option(
    "--chunk-size",
    type=click.IntRange(min=1, max=2000),
    default=100,
    show_default=True,
    help="Rows per array POST.",
)
@click.option(
    "--skip-invalid",
    is_flag=True,
    default=False,
    help="Upload the valid rows even when some rows fail validation.",
)
@click.option(
    "--apply",
    "apply_",
    is_flag=True,
    default=False,
    help="Actually upload. Without this the command validates and previews only.",
)
@click.pass_context
def entries_import(
    ctx: click.Context,
    file_path: str,
    fmt: str,
    device: str,
    chunk_size: int,
    skip_invalid: bool,
    apply_: bool,
) -> None:
    """Backfill many glucose readings from one file (bulk mutation).

    Nightscout's v1 API accepts a JSON array on POST /entries.json — this is
    how uploaders and migration tools backfill history; until now the harness
    could only post one reading per invocation (entries add). Accepted types
    are sgv and mbg (cal/etr are refused: a malformed cal record quietly
    shifts every raw-BG reading). The server does NOT de-duplicate, so
    re-importing the same file duplicates the records.

    Default is preview-only (rows are parsed and validated, nothing is sent).
    Pass --apply to commit. Global --dry-run stays network-safe.
    """
    _bulk_import(
        ctx,
        what="entries",
        path="/entries.json",
        file_path=file_path,
        fmt=fmt,
        chunk_size=chunk_size,
        skip_invalid=skip_invalid,
        apply_=apply_,
        coerce_fn=import_mod.coerce_entry_row,
        coerce_kwargs={"device": device},
        import_fn=import_mod.import_entries,
        action="entries.import",
    )


@entries_grp.command("export")
@click.option(
    "--file",
    "file_path",
    required=True,
    help="Write the export to this path, or '-' for stdout.",
)
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["json", "ndjson", "csv"]),
    default="json",
    show_default=True,
    help=(
        "json = transferable envelope with filters echoed (backup; accepted "
        "verbatim by `entries import`); ndjson/csv = the bulk-import line formats."
    ),
)
@click.option("--type", "type_", default=None, help="Filter by type (sgv/mbg/cal/etr).")
@click.option("--from", "date_gte", default=None, help="ISO date lower bound (e.g. 2025-01-01).")
@click.option("--to", "date_lte", default=None, help="ISO date upper bound.")
@click.option(
    "--max-records",
    "max_records",
    type=click.IntRange(min=1),
    default=export_mod.DEFAULT_MAX_RECORDS,
    show_default=True,
    help="Hard cap on exported records (the run is flagged truncated when exceeded).",
)
@click.option(
    "--page-size",
    type=click.IntRange(min=1, max=1000),
    default=export_mod.EXPORT_PAGE_SIZE,
    show_default=True,
    help="Records requested per page while walking the window backwards.",
)
@click.option(
    "--find", "find_pairs", multiple=True, help="KEY=VALUE server-side filter (repeatable)."
)
@click.pass_context
def entries_export(
    ctx: click.Context,
    file_path: str,
    fmt: str,
    type_: str | None,
    date_gte: str | None,
    date_lte: str | None,
    max_records: int,
    page_size: int,
    find_pairs: tuple[str, ...],
) -> None:
    """Export a window of glucose history to a file (backup / migration).

    Completes the backup story: `entries import` could backfill history but
    nothing could pull it back out in bulk — a full window had to be
    re-fetched with repeated hand-capped `entries list` calls. The fetcher
    walks the newest-first v1 endpoint backwards with a date cursor,
    de-duplicates by _id, and returns records oldest-first; the cap is
    flagged honestly (truncated: true on stderr and in the summary) rather
    than silently partial.

    --format json writes an envelope (kind/version/exported_at/count/
    filters/records) that `entries import` accepts verbatim — the intended
    export → import round-trip onto another rig. ndjson/csv are the
    line/table shapes the importer also accepts. Read-only: nothing on the
    server is touched, so there is no preview step; the file IS the output.
    """
    conn = _conn(ctx)
    _require_url(conn)
    try:
        find = query_mod.parse_find(find_pairs) if find_pairs else None
        envelope = export_mod.export_entries(
            conn,
            page_size=page_size,
            max_records=max_records,
            type_=type_,
            date_gte=date_gte,
            date_lte=date_lte,
            find=find,
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from None
    if not envelope["records"]:
        raise click.ClickException("no entries matched the requested window — nothing to export")
    _write_export(ctx, envelope, file_path=file_path, fmt=fmt, what="entries")


@treatments_grp.command("import")
@click.option(
    "--file",
    "file_path",
    required=True,
    help="JSON array / NDJSON / CSV file of treatment rows, or '-' for stdin.",
)
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["auto", "json", "ndjson", "csv"]),
    default="auto",
    show_default=True,
    help="Row format (auto detects JSON array, NDJSON or CSV).",
)
@click.option(
    "--entered-by",
    default="cli-anything-nightscout",
    help="Default enteredBy for rows that do not carry one.",
)
@click.option(
    "--chunk-size",
    type=click.IntRange(min=1, max=2000),
    default=100,
    show_default=True,
    help="Rows per array POST.",
)
@click.option(
    "--skip-invalid",
    is_flag=True,
    default=False,
    help="Upload the valid rows even when some rows fail validation.",
)
@click.option(
    "--apply",
    "apply_",
    is_flag=True,
    default=False,
    help="Actually upload. Without this the command validates and previews only.",
)
@click.pass_context
def treatments_import(
    ctx: click.Context,
    file_path: str,
    fmt: str,
    entered_by: str,
    chunk_size: int,
    skip_invalid: bool,
    apply_: bool,
) -> None:
    """Backfill many treatment events from one file (bulk mutation).

    Each row needs an eventType (see `treatments event-types` — a stored
    record without one is read by no plugin) and a timestamp (created_at /
    timestamp / dateString); without it the event would be filed at import
    time instead of the past it belongs to. Rows may override enteredBy.
    Unrecognized event types are sent but warned about, same as
    `treatments add`. The server does NOT de-duplicate.

    Default is preview-only. Pass --apply to commit; global --dry-run stays
    network-safe.
    """
    text = _read_import_file(file_path)
    conn = _conn(ctx)
    _require_url(conn)
    try:
        rows = import_mod.parse_records(text, fmt=fmt, source=file_path)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    # Peek at event types so probable typos warn like `treatments add` does.
    bogus_types: list[str] = []
    for raw in rows:
        et = raw.get("eventType") or raw.get("event_type") if isinstance(raw, dict) else None
        if isinstance(et, str) and et not in treatments_mod.KNOWN_EVENT_TYPES:
            if et not in bogus_types:
                bogus_types.append(et)
    if bogus_types:
        click.echo(
            f"  ⚠ unrecognized event type(s): {', '.join(bogus_types)} — sent as-is, "
            "but no plugin may read them (`treatments event-types` lists the strings)",
            err=True,
        )
    canonical: list[dict[str, Any]] = []
    invalid: list[dict[str, str]] = []
    for i, raw in enumerate(rows):
        try:
            rec = import_mod.coerce_treatment_row(raw, row=i)
        except ValueError as exc:
            invalid.append({"row": i, "error": str(exc)})
            continue
        if "enteredBy" not in rec:
            rec["enteredBy"] = entered_by
        canonical.append(rec)
    if invalid and not skip_invalid:
        _emit(
            ctx,
            {
                "dry_run": True,
                "refused": True,
                "parsed": len(rows),
                "valid": len(canonical),
                "invalid": invalid,
            },
            human=f"[refused] {len(invalid)} invalid row(s) of {len(rows)} parsed",
        )
        raise click.ClickException(
            f"{len(invalid)} invalid row(s) (e.g. {invalid[0]['error']}); "
            "fix them or pass --skip-invalid"
        )
    if not canonical:
        raise click.ClickException(f"no valid rows to import from {file_path!r}")
    n_chunks = max(1, math.ceil(len(canonical) / chunk_size))
    if not apply_:
        _emit(
            ctx,
            {
                "dry_run": True,
                "would": "POST /treatments.json",
                "parsed": len(rows),
                "valid": len(canonical),
                "skipped": invalid,
                "unrecognized_event_types": bogus_types,
                "chunk_size": chunk_size,
                "chunks": n_chunks,
                "rows_preview": canonical[:3],
                "hint": "pass --apply to upload",
            },
            human=(
                f"[preview] {len(canonical)}/{len(rows)} treatment row(s) validated → "
                f"{n_chunks} chunk(s); pass --apply to upload"
            ),
        )
        return
    if _dry_run_block(
        ctx,
        f"POST /treatments.json (bulk import: {len(canonical)} row(s) in {n_chunks} chunk(s))",
    ):
        return
    res = import_mod.import_treatments(canonical, conn=conn, chunk_size=chunk_size)
    res.update({"parsed": len(rows), "skipped": invalid, "chunk_size": chunk_size})
    _maybe_save_session(
        ctx, action="treatments.import", detail=f"posted={res['posted']}/{res['count']}"
    )
    _emit(
        ctx,
        res,
        human=(
            f"posted {res['posted']}/{res['count']} treatment record(s) across "
            f"{len(res['chunks'])} chunk(s)"
            + (f"; skipped {len(invalid)} invalid row(s)" if invalid else "")
        ),
    )


@treatments_grp.command("export")
@click.option(
    "--file",
    "file_path",
    required=True,
    help="Write the export to this path, or '-' for stdout.",
)
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["json", "ndjson", "csv"]),
    default="json",
    show_default=True,
    help=(
        "json = transferable envelope with filters echoed (backup; accepted "
        "verbatim by `treatments import`); ndjson/csv = the bulk-import line formats."
    ),
)
@click.option(
    "--event-type", "event_type", default=None, help="Filter by event type (e.g. 'Meal Bolus')."
)
@click.option("--from", "date_gte", default=None, help="ISO date lower bound (e.g. 2025-01-01).")
@click.option("--to", "date_lte", default=None, help="ISO date upper bound.")
@click.option(
    "--max-records",
    "max_records",
    type=click.IntRange(min=1),
    default=export_mod.DEFAULT_MAX_RECORDS,
    show_default=True,
    help="Hard cap on exported records (the run is flagged truncated when exceeded).",
)
@click.option(
    "--page-size",
    type=click.IntRange(min=1, max=1000),
    default=export_mod.EXPORT_PAGE_SIZE,
    show_default=True,
    help="Records requested per page while walking the window backwards.",
)
@click.option(
    "--find", "find_pairs", multiple=True, help="KEY=VALUE server-side filter (repeatable)."
)
@click.pass_context
def treatments_export(
    ctx: click.Context,
    file_path: str,
    fmt: str,
    event_type: str | None,
    date_gte: str | None,
    date_lte: str | None,
    max_records: int,
    page_size: int,
    find_pairs: tuple[str, ...],
) -> None:
    """Export a window of treatment events to a file (backup / migration).

    Same engine as `entries export`, pointed at /treatments.json: a
    backwards date walk over the newest-first endpoint, de-duplicated by
    _id, records oldest-first, capped with an honest truncated flag. The
    --format json envelope is accepted verbatim by `treatments import`;
    ndjson/csv re-import through the same row validation (eventType and a
    timestamp required per row). CSV drops nested container values and
    names them in a `dropped_nonscalar_columns` cell so nothing
    disappears silently. Read-only: nothing on the server is touched.
    """
    conn = _conn(ctx)
    _require_url(conn)
    try:
        find = query_mod.parse_find(find_pairs) if find_pairs else None
        envelope = export_mod.export_treatments(
            conn,
            page_size=page_size,
            max_records=max_records,
            event_type=event_type,
            date_gte=date_gte,
            date_lte=date_lte,
            find=find,
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from None
    if not envelope["records"]:
        raise click.ClickException("no treatments matched the requested window — nothing to export")
    _write_export(ctx, envelope, file_path=file_path, fmt=fmt, what="treatments")


# ─── v2.18.0: window comparison (baseline vs current) ──────────────────────


def _compare_iso(dt: Any) -> str:
    """Format an aware datetime as a Nightscout-style ISO UTC Z string."""
    from datetime import timezone as _tz

    return dt.astimezone(_tz.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


@report_grp.command("compare")
@click.option("--days", default=7, type=int, help="Window size in days (default 7).")
@click.option(
    "--baseline-from",
    default=None,
    help="ISO start of the baseline window (overrides the --days split).",
)
@click.option("--baseline-to", default=None, help="ISO end of the baseline window.")
@click.option(
    "--current-from",
    default=None,
    help="ISO start of the current window (overrides the --days split).",
)
@click.option("--current-to", default=None, help="ISO end of the current window.")
@click.option(
    "--low", default=None, type=float, help="Low threshold (default: 70 mg/dL or 3.9 mmol/L)"
)
@click.option(
    "--high", default=None, type=float, help="High threshold (default: 180 mg/dL or 10.0 mmol/L)"
)
@click.option(
    "--units",
    "units_flag",
    default=None,
    type=click.Choice(["mg/dl", "mmol", "mmol/l"]),
    help="Override session units for this report",
)
@click.option(
    "--tz", "tz_name", default=None, help="Day-boundary timezone (default: local system tz)."
)
@click.pass_context
def report_compare(
    ctx: click.Context,
    days: int,
    baseline_from: str | None,
    baseline_to: str | None,
    current_from: str | None,
    current_to: str | None,
    low: float | None,
    high: float | None,
    units_flag: str | None,
    tz_name: str | None,
) -> None:
    """Head-to-head comparison of two windows: baseline vs current.

    Every therapy question is comparative — "did the profile switch lower my
    TIR?", "is the new sensor reading high?" — and single-window reports
    (`report summary`, `report tir`) cannot answer it. This fetches the SAME
    metrics for a baseline window and a current window and emits their deltas:
    mean, stdev, CV%, GMI, the TIR/TBR/TAR band split, plus bolus insulin and
    carb totals.

    Default windows: the current window is the last --days days (today in the
    --tz zone back to --days-1); the baseline window is the --days immediately
    before it. Explicit --baseline-from/--baseline-to and
    --current-from/--current-to override the split so any two windows can be
    compared. The band thresholds are computed ONCE and applied to both
    windows, so the deltas are always an apples-to-apples comparison.
    """
    import datetime as _dt_mod

    conn = _conn(ctx)
    _require_url(conn)
    units = units_flag or conn.get("units", "mg/dl")
    tz = tz_name or _default_tz_name()
    tzinfo = report_mod._resolve_tz(tz)
    now_local = _dt_mod.datetime.now(_dt_mod.timezone.utc).astimezone(tzinfo)
    explicit = any([baseline_from, baseline_to, current_from, current_to])
    if explicit and not (baseline_from and baseline_to and current_from and current_to):
        raise click.ClickException(
            "report compare: pass all four of --baseline-from/--baseline-to and "
            "--current-from/--current-to (or none of them to use the --days split)."
        )
    if explicit:
        base_s, base_e = baseline_from, baseline_to
        cur_s, cur_e = current_from, current_to
        windows = {
            "baseline": {"from": base_s, "to": base_e},
            "current": {"from": cur_s, "to": cur_e},
            "tz_used": tz,
        }
    else:
        if days < 1:
            raise click.ClickException("report compare: --days must be >= 1.")
        today = now_local.date()
        cur_start = _dt_mod.datetime.combine(
            today - _dt_mod.timedelta(days=days - 1), _dt_mod.time.min
        ).replace(tzinfo=tzinfo)
        base_start = cur_start - _dt_mod.timedelta(days=days)
        base_s = _compare_iso(base_start)
        base_e = _compare_iso(cur_start)
        cur_s = _compare_iso(cur_start)
        cur_e = _compare_iso(now_local)
        windows = {
            "baseline": {"from": base_s, "to": base_e, "days": days},
            "current": {"from": cur_s, "to": cur_e},
            "tz_used": tz,
        }
    base_sgv = entries_mod.list_entries(
        conn=conn, count=100000, type_="sgv", date_gte=base_s, date_lte=base_e
    )
    cur_sgv = entries_mod.list_entries(
        conn=conn, count=100000, type_="sgv", date_gte=cur_s, date_lte=cur_e
    )
    base_tx = treatments_mod.list_treatments(
        conn=conn, count=10000, date_gte=base_s, date_lte=base_e
    )
    cur_tx = treatments_mod.list_treatments(conn=conn, count=10000, date_gte=cur_s, date_lte=cur_e)
    res = report_mod.compare_windows(
        base_sgv,
        cur_sgv,
        units=units,
        input_units="mg/dl",
        low=low,
        high=high,
        tz=tz,
        baseline_treatments=base_tx,
        current_treatments=cur_tx,
    )
    res["windows"] = windows
    base_sgv_n = len([e for e in base_sgv if e.get("type", "sgv") == "sgv"])
    cur_sgv_n = len([e for e in cur_sgv if e.get("type", "sgv") == "sgv"])
    if base_sgv_n >= 100000 or cur_sgv_n >= 100000:
        click.echo(
            "  ⚠ window hit the 100000-reading fetch cap; deltas may compare truncated data",
            err=True,
        )
    _maybe_save_session(ctx, action="report.compare", detail=f"days={days}")
    if _is_json(ctx):
        _emit(ctx, res)
        return
    mmol = _is_mmol_units(units)
    u = "mmol/L" if mmol else "mg/dL"
    bg = res["baseline"]["glucose"]
    cg = res["current"]["glucose"]
    d = res["deltas"]
    if not res["found"]:
        empty = [w["label"] for w in (res["baseline"], res["current"]) if not w["found"]]
        click.echo(f"  no glucose readings in the {', '.join(empty)} window(s); nothing to compare")
        return

    def fnum(v: Any, suffix: str = "") -> str:
        return "—" if v is None else f"{v:g}{suffix}"

    click.echo(f"  {'metric':<12} {'baseline':>10} {'current':>10} {'Δ':>10}")
    click.echo(f"  {'-' * 46}")
    click.echo(
        f"  {'readings':<12} {bg['total_readings']:>10} {cg['total_readings']:>10} {fnum(d['readings'], ''):>10}"
    )
    mean_key = "mean_mmol" if mmol else "mean_mgdl"
    dmean_key = "mean_mmol" if mmol else "mean_mgdl"
    mean_d = fnum(d.get(dmean_key))
    if d["mean_pct_change"] is not None:
        mean_d += f" ({d['mean_pct_change']:+g}%)"
    click.echo(
        f"  {'mean':<12} {fnum(bg.get(mean_key)):>10} {fnum(cg.get(mean_key)):>10} {mean_d:>10}"
    )
    click.echo(
        f"  {'GMI %':<12} {fnum(bg['gmi_pct']):>10} {fnum(cg['gmi_pct']):>10} {fnum(d['gmi_pct']):>10}"
    )
    click.echo(
        f"  {'CV %':<12} {fnum(bg['cv_pct']):>10} {fnum(cg['cv_pct']):>10} {fnum(d['cv_pct']):>10}"
    )
    click.echo(
        f"  {'TIR %':<12} {fnum(bg['tir_pct']):>10} {fnum(cg['tir_pct']):>10} {fnum(d['tir_pct']):>10}"
    )
    click.echo(
        f"  {'TBR %':<12} {fnum(bg['tbr_pct']):>10} {fnum(cg['tbr_pct']):>10} {fnum(d['tbr_pct']):>10}"
    )
    click.echo(
        f"  {'TAR %':<12} {fnum(bg['tar_pct']):>10} {fnum(cg['tar_pct']):>10} {fnum(d['tar_pct']):>10}"
    )
    bt = res["baseline"].get("treatments")
    ct = res["current"].get("treatments")
    if bt and ct:
        click.echo(
            f"  {'insulin U':<12} {bt['totals']['insulin_units']:>10g} {ct['totals']['insulin_units']:>10g} {fnum(d['insulin_units']):>10}"
        )
        click.echo(
            f"  {'carbs g':<12} {bt['totals']['carbs_g']:>10g} {ct['totals']['carbs_g']:>10g} {fnum(d['carbs_g']):>10}"
        )
    bth = res["baseline"]["thresholds"]
    click.echo(f"  thresholds {fnum(bth['low'])}–{fnum(bth['high'])} {u}")


# ─── v2.20.0: per-meal post-prandial outcome report (`report meals`) ───────


def _render_meals(res: dict[str, Any], units: str, limit: int) -> None:
    """Human rendering for `report meals` (JSON is the agent-facing output)."""

    def _disp(v_mgdl: float | None) -> str:
        if v_mgdl is None:
            return "-"
        return f"{v_mgdl / 18.0:.1f}" if _is_mmol_units(units) else f"{v_mgdl:.0f}"

    if not res.get("found"):
        for w in res.get("warnings", []):
            click.echo(f"  ⚠ {w}")
        return
    totals = res["totals"]
    click.echo(
        f"  meals       {totals['meal_count']} "
        f"(with CGM outcome: {totals['meals_with_glucose']}, "
        f"still in progress: {totals['meals_in_progress']})"
    )
    click.echo(f"  carbs       {totals['total_carbs_g']:g} g total")
    click.echo(f"  insulin     {totals['total_insulin_units']:g} U total (basal excluded)")
    avg_peak = (
        f", avg peak +{totals['avg_peak_minutes']:.0f} min"
        if totals.get("avg_peak_minutes") is not None
        else ""
    )
    click.echo(f"  avg start   {_disp(totals.get('avg_start_mgdl'))} {units}{avg_peak}")
    click.echo(f"  avg Δ end   {_disp(totals.get('avg_delta_mgdl'))} {units}")
    click.echo()
    click.echo(
        f"  {'when':<17}{'carbs g':>8}{'units':>8}{'start':>8}{'peak':>8}"
        f"{'@min':>6}{'end':>8}{'Δend':>8}{'TIR%':>7}"
    )
    shown = 0
    for m in res["meals"]:
        if shown >= limit:
            click.echo(f"  … {len(res['meals']) - limit} more meals (JSON is never cut)")
            break
        shown += 1
        g = m["glucose"]
        has_g = g.get("found")
        start = _disp(g.get("start_mgdl"))
        end = _disp(g.get("end_mgdl"))
        delta = _disp(g.get("delta_end_mgdl"))
        peak = _disp(g.get("peak_mgdl")) if has_g else "-"
        peak_min = (
            f"{g['peak_minutes']:.0f}" if has_g and g.get("peak_minutes") is not None else "-"
        )
        tir = f"{g['tir_pct']:g}%" if has_g else "-"
        ins = f"{m['insulin_units']:.1f}" if m.get("insulin_units") is not None else "-"
        flag = " *" if g.get("meal_in_progress") else ""
        click.echo(
            f"  {m['local_date']} {m['local_time']:<6}{m['carbs_g']:>8g}"
            f"{ins:>8}{start:>8}{peak:>8}{peak_min:>6}{end:>8}{delta:>8}{tir:>7}{flag}"
        )
    extras = []
    for w in res.get("warnings", [])[:5]:
        extras.append(w)
    for w in extras:
        click.echo(f"  ⚠ {w}")


@report_grp.command("meals")
@click.option(
    "--days",
    default=7,
    type=int,
    help="Window size ending at --to or today (default 7).",
)
@click.option(
    "--from",
    "date_from",
    default=None,
    help="First day YYYY-MM-DD (overrides --days).",
)
@click.option(
    "--to",
    "date_to",
    default=None,
    help="Last day YYYY-MM-DD (default: today in the --tz zone).",
)
@click.option(
    "--tz",
    "tz_name",
    default=None,
    help="Day-boundary timezone (default: local system tz).",
)
@click.option(
    "--units",
    "units_flag",
    default=None,
    type=click.Choice(["mg/dl", "mmol", "mmol/l"]),
    help="Override session units for the glucose blocks.",
)
@click.option("--low", type=float, default=None, help="Band low threshold (default 70 mg/dL).")
@click.option("--high", type=float, default=None, help="Band high threshold (default 180 mg/dL).")
@click.option(
    "--min-carbs",
    default=5,
    type=float,
    help="Records below this many carbs are not meals (default 5 g).",
)
@click.option(
    "--max-cluster-minutes",
    default=30,
    type=float,
    help="Gap between carb records that still counts as one meal (default 30).",
)
@click.option(
    "--window-hours",
    default=3.0,
    type=float,
    help="Outcome window after the first carb (default 3 h).",
)
@click.option(
    "--limit",
    default=20,
    type=int,
    help="Max meal rows printed in human mode (JSON is never cut).",
)
@click.pass_context
def report_meals(
    ctx: click.Context,
    days: int,
    date_from: str | None,
    date_to: str | None,
    tz_name: str | None,
    units_flag: str | None,
    low: float | None,
    high: float | None,
    min_carbs: float,
    max_cluster_minutes: float,
    window_hours: float,
    limit: int,
) -> None:
    """Per-meal outcome: carbs + insulin joined with the post-meal CGM curve.

    Carb-bearing treatments within --max-cluster-minutes of each other are
    one eating event (split carb/bolus records and stacked snacks collapse
    together; bolus insulin is summed over the cluster, basal never). From
    the CGM stream over --window-hours after the first carb each meal gets:
    starting BG, peak + minutes to peak, trough, ending BG, end-vs-start
    delta and the TIR/TBR/TAR band split. A meal with no CGM in its window
    is `glucose.found: false` — unknown, never zeros; a meal whose window
    has not fully elapsed is `meal_in_progress: true`. Run `report
    data-quality` first when capture looks thin.
    """
    conn = _conn(ctx)
    _require_url(conn)
    tz = tz_name or _default_tz_name()
    units = units_flag or conn.get("units", "mg/dl")
    if days < 1:
        raise click.ClickException("report meals: --days must be at least 1")
    if min_carbs < 1:
        raise click.ClickException("report meals: --min-carbs must be at least 1 g")
    if max_cluster_minutes < 1:
        raise click.ClickException("report meals: --max-cluster-minutes must be at least 1")
    if not 0.25 <= window_hours <= 24:
        raise click.ClickException("report meals: --window-hours must be between 0.25 and 24")
    try:
        import datetime as _dt

        to_date = date_to or _today_in(tz)
        if date_from:
            from_date = date_from
        else:
            end_day = (
                _dt.datetime.strptime(to_date, "%Y-%m-%d").replace(tzinfo=_dt.timezone.utc).date()
            )
            from_date = (end_day - _dt.timedelta(days=days - 1)).strftime("%Y-%m-%d")
        win_from = day_report_mod.day_window(from_date, tz=tz)
        win_to = day_report_mod.day_window(to_date, tz=tz)
        entries = entries_mod.list_entries(
            conn=conn,
            count=_REPORT_DAY_FETCH_LIMIT,
            type_="sgv",
            date_gte=win_from["date_gte"],
            date_lte=win_to["date_lte"],
        )
        _warn_truncation(entries, limit=_REPORT_DAY_FETCH_LIMIT, ctx=ctx)
        txs = treatments_mod.list_treatments(
            conn=conn,
            count=_REPORT_DAY_FETCH_LIMIT,
            date_gte=win_from["date_gte"],
            date_lte=win_to["date_lte"],
        )
        _warn_truncation(txs, limit=_REPORT_DAY_FETCH_LIMIT, ctx=ctx)
        res = meals_mod.build_meals(
            entries if isinstance(entries, list) else [],
            txs if isinstance(txs, list) else [],
            units=units,
            input_units="mg/dl",
            low=low,
            high=high,
            tz=tz,
            min_carbs=min_carbs,
            cluster_minutes=max_cluster_minutes,
            window_hours=window_hours,
            window_from=win_from.get("date_gte"),
            window_to=win_to.get("date_lte"),
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    if _is_json(ctx):
        _emit(ctx, res)
        return
    _render_meals(res, units, limit)


# ─── v2.21.0: pair-based variability (CONGA + MODD) ────────────────────────


@report_grp.command("variability")
@click.option("--days", default=14, type=int, help="Window size ending today (default 14).")
@click.option(
    "--hours",
    default=variability_mod.DEFAULT_CONGA_HOURS,
    type=click.IntRange(1, variability_mod.MAX_CONGA_HOURS),
    help="CONGA horizon in hours (default 2; MODD is always 24 h).",
)
@click.option(
    "--tolerance-minutes",
    default=variability_mod.DEFAULT_TOLERANCE_MINUTES,
    type=click.IntRange(1, 60),
    help="Max clock-time slack when pairing readings (default 5 min).",
)
@click.option(
    "--units",
    "units_flag",
    default=None,
    type=click.Choice(["mg/dl", "mmol", "mmol/l"]),
    help="Override session units for the metrics.",
)
@click.pass_context
def report_variability(
    ctx: click.Context, days: int, hours: int, tolerance_minutes: int, units_flag: str | None
) -> None:
    """CONGA and MODD — the pair-based glycemic variability metrics.

    MAGE/summary/LBGI-HBGI score the readings; CONGA and MODD score the
    temporal structure. Each sgv reading is paired with the reading closest
    to `--hours` before it (CONGA, signed differences → mean + SD) and ~24 h
    before it (MODD, mean of absolute differences). Under 3 pairs a metric
    is `found: false` — a small-sample SD is noise, never quoted as a
    number. Pairs only reach as far back as the fetched window, so the
    first CONGA window before each reading is unmatched and the pair count
    is always reported alongside the metric.
    """
    from datetime import datetime, timedelta, timezone

    conn = _conn(ctx)
    _require_url(conn)
    units = units_flag or conn.get("units", "mg/dl")
    if days < 2:
        raise click.ClickException(
            "report variability: --days must be at least 2 (MODD pairs need a previous day)"
        )
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    data = entries_mod.list_entries(
        conn=conn,
        count=100000,
        type_="sgv",
        date_gte=start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        date_lte=end.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
    )
    res = variability_mod.build_variability(
        data if isinstance(data, list) else [],
        hours=hours,
        tolerance_minutes=tolerance_minutes,
        units=units,
        input_units="mg/dl",
    )
    if _is_json(ctx):
        _emit(ctx, res)
        return
    _render_variability(res, units)


def _render_variability(res: dict[str, Any], units: str) -> None:
    """Human rendering for `report variability` (JSON is the agent-facing output)."""
    u = "mmol/L" if _is_mmol_units(units) else "mg/dL"

    def _num(m: dict[str, Any], field: str) -> str:
        key = f"{field}_mmol" if _is_mmol_units(units) else f"{field}_mgdl"
        v = m.get(key)
        if v is None:
            key, v = f"{field}_mgdl", m.get(f"{field}_mgdl")
        if v is None:
            return "—"
        return f"{v:.2f}" if _is_mmol_units(units) else f"{v:.1f}"

    for w in res.get("warnings", []):
        click.echo(f"  ⚠ {w}")
    click.echo(
        f"  Variability — {res['readings']} readings, tolerance ±{res['tolerance_minutes']} min"
    )
    conga = res["conga"]
    if conga["found"]:
        click.echo(
            f"  CONGA-{res['hours']}h: SD {_num(conga, 'sd')} {u},"
            f" mean {_num(conga, 'mean')} {u}  ({conga['pairs']} pairs)"
        )
    else:
        click.echo(f"  CONGA-{res['hours']}h: insufficient pairs ({conga['pairs']})")
    modd = res["modd"]
    if modd["found"]:
        click.echo(f"  MODD (24 h): {_num(modd, 'mean')} {u}  ({modd['pairs']} pairs)")
    else:
        click.echo(f"  MODD: insufficient pairs ({modd['pairs']})")


# ─── v2.22.0: bolus behavior (`report boluses`) ─────────────────────────────


@report_grp.command("boluses")
@click.option(
    "--days",
    default=14,
    type=int,
    help="Window size ending at --to or today (default 14).",
)
@click.option(
    "--from",
    "date_from",
    default=None,
    help="First day YYYY-MM-DD (overrides --days).",
)
@click.option(
    "--to",
    "date_to",
    default=None,
    help="Last day YYYY-MM-DD (default: today in the --tz zone).",
)
@click.option(
    "--tz",
    "tz_name",
    default=None,
    help="Day-boundary timezone (default: local system tz).",
)
@click.option(
    "--top",
    default=5,
    type=click.IntRange(1, 20),
    help="How many largest boluses to echo (default 5).",
)
@click.pass_context
def report_boluses(
    ctx: click.Context,
    days: int,
    date_from: str | None,
    date_to: str | None,
    tz_name: str | None,
    top: int,
) -> None:
    """Bolus behavior: dose sizes, meal vs correction split, time-of-day.

    Only insulin-bearing bolus records count (same rule as `report tdd` —
    a `Temp Basal` is a rate, never a dose). Combo/dual-wave doses use the
    full `enteredinsulin` amount, not just the immediate part the `insulin`
    field carries. An empty window is `found: false` with a warning, never
    zero doses. No glucose and no mmol scale here — the numbers are insulin
    Units and carb grams, so there is no `--units` knob.
    """
    import datetime as _dt

    conn = _conn(ctx)
    _require_url(conn)
    tz = tz_name or _default_tz_name()
    if days < 1:
        raise click.ClickException("report boluses: --days must be at least 1")
    try:
        to_date = date_to or _today_in(tz)
        from_date = date_from
        if not from_date:
            end_day = (
                _dt.datetime.strptime(to_date, "%Y-%m-%d").replace(tzinfo=_dt.timezone.utc).date()
            )
            from_date = (end_day - _dt.timedelta(days=days - 1)).strftime("%Y-%m-%d")
        win_from = day_report_mod.day_window(from_date, tz=tz)
        win_to = day_report_mod.day_window(to_date, tz=tz)
        txs = treatments_mod.list_treatments(
            conn=conn,
            count=_REPORT_DAY_FETCH_LIMIT,
            date_gte=win_from["date_gte"],
            date_lte=win_to["date_lte"],
        )
        _warn_truncation(txs, limit=_REPORT_DAY_FETCH_LIMIT, ctx=ctx)
        res = boluses_mod.build_boluses(
            txs if isinstance(txs, list) else [],
            tz=tz,
            top=top,
            window_from=win_from.get("date_gte"),
            window_to=win_to.get("date_lte"),
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    if _is_json(ctx):
        _emit(ctx, res)
        return
    _render_boluses(res)


def _render_boluses(res: dict[str, Any]) -> None:
    """Human rendering for `report boluses` (JSON is the agent-facing output)."""

    def _u(v: Any) -> str:
        return "—" if v is None else f"{v:.2f}" if isinstance(v, float) else str(v)

    for w in res.get("warnings", []):
        click.echo(f"  ⚠ {w}")
    if not res.get("found"):
        click.echo("  Bolus report: no bolus records in the window")
        return
    click.echo(
        f"  Bolus report — {res['bolus_count']} doses over {res['days_with_bolus']} day(s)"
        f" (tz: {res['tz']})"
    )
    click.echo(
        f"  total {res['total_units']} U · mean {_u(res['mean_units'])} U ·"
        f" median {_u(res['median_units'])} U · min {_u(res['min_units'])} U ·"
        f" max {_u(res['max_units'])} U"
    )
    wc, cor = res["with_carbs"], res["corrections"]
    ratio = f", mean {wc['mean_g_per_unit']} g/U" if wc.get("mean_g_per_unit") is not None else ""
    click.echo(
        f"  with carbs: {wc['count']} ({wc['total_units']} U,"
        f" {wc['total_carbs_g']} g{ratio})"
        f" · corrections (no carbs): {cor['count']} ({cor['total_units']} U)"
    )
    buckets = res["by_time"]
    if any(b["count"] for b in buckets):
        parts = [f"{b['bucket']} {b['count']} ({b['total_units']} U)" for b in buckets]
        click.echo("  by time: " + " · ".join(parts))
    ext = res["extended"]
    if ext["found"]:
        click.echo(
            f"  dual-wave: {ext['count']} doses, {ext['total_units']} U"
            + (f", longest {ext['max_minutes']} min" if ext["max_minutes"] else "")
        )
    top_rows = res.get("largest") or []
    if top_rows:
        rows = ", ".join(f"{r['time'][:16].replace('T', ' ')} {r['units']} U" for r in top_rows)
        click.echo(f"  largest: {rows}")


if __name__ == "__main__":
    main()
