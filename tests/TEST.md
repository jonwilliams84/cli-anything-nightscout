# cli-anything-nightscout — Test Plan & Results

## Part 1: Test Plan

### Test inventory

| File | Estimated tests | Scope |
|------|-----------------|-------|
| `test_core.py` | ~30 unit tests | Pure-Python logic: hashing, URL building, config IO, session IO, report math, payload shaping. No network. |
| `test_full_e2e.py` | ~15 tests | End-to-end flow against a real (or stand-in) Nightscout HTTP server. Includes installed-CLI subprocess tests. |

### Unit test plan (`test_core.py`)

**`utils/nightscout_backend.py`**
- `hash_api_secret` produces SHA-1 lowercase hex (verify against known fixture).
- `_resolve_secret_hash` passes through 40-hex strings unchanged, hashes plaintext.
- `normalize_url` adds `https://` when no scheme, strips trailing slashes.
- `_build_url` raises `NightscoutAPIError` when no base url is set, prefixes `/api/v1` and `/api/v3` correctly.
- `host_label` returns the netloc for normal URLs, sentinel for missing.
- `_handle_response` raises `NightscoutAPIError` for 4xx/5xx, returns `{}` for 204, returns parsed JSON otherwise.

**`core/project.py`**
- `load_config` returns defaults when file is missing.
- `save_config` round-trips a config dict via `load_config` (override `CLI_ANYTHING_HOME`).
- `clear_config` removes the file.
- `get_connection` precedence: explicit args > env vars > saved config.
- `new_session` returns a clean baseline; `load_session` falls back to baseline on missing or corrupt files.
- `save_session` is atomic — interrupting mid-write does not leave a partial file (verified by writing then loading several times).
- `record_history` appends and caps at 200 entries.

**`core/entries.py`**
- `_epoch_ms_to_iso` formats ms timestamps to the expected ISO8601 with Z suffix.
- `add_sgv` rejects invalid type strings.
- `add_sgv` builds the expected payload (mocked HTTP) — sgv, dateString, type, direction.
- `list_entries` builds the right query params (mocked HTTP).

**`core/treatments.py`**
- `add_treatment` builds the expected payload skeleton: eventType, enteredBy, created_at, optional carbs/insulin/glucose.
- `list_treatments` propagates date filters as `find[created_at][$gte]/$lte]`.

**`core/report.py`**
- `time_in_range` correctly partitions readings around 70/180.
- `time_in_range` honors custom thresholds and converts mmol→mg/dL when units=mmol.
- `summary` computes mean/stdev/min/max/CV%/GMI; behaves on empty input.
- `gmi` formula: `3.31 + 0.02392 * mean_mgdl`.
- `daily` groups by UTC date and includes TIR + count per day.

**Total: ~30 unit tests**

### E2E test plan (`test_full_e2e.py`)

**Server modes**
- `LIVE` — `NIGHTSCOUT_URL` and `NIGHTSCOUT_API_SECRET` env vars are set;
  tests hit the real server.
- `STAND-IN` — when the env vars are not set, a tiny in-process HTTP server
  (`stdlib.http.server.ThreadingHTTPServer`) implements just enough of the
  Nightscout v1 surface (`/api/v1/status.json`, `/api/v1/entries.json`,
  `/api/v1/treatments.json`, `/api/v1/devicestatus.json`,
  `/api/v1/profile.json`, `/api/v1/verifyauth.json`,
  `/api/v3/version`, `/api/v3/lastModified`, `/api/v3/food`)
  to exercise the same code paths. The stand-in checks that the CLI sends
  the SHA-1 `api-secret` header for v1 requests and exposes that to the test
  for assertion.

**Tests**
1. `test_status_info` — GET /status.json round-trip.
2. `test_status_version` — GET /api/v3/version.
3. `test_status_verifyauth` — GET /verifyauth.json.
4. `test_entries_post_then_latest` — Upload an SGV, then read it back via `entries latest`.
5. `test_entries_list_filters` — Filter by type/date range.
6. `test_treatments_post_then_latest` — Upload a Meal Bolus, fetch latest.
7. `test_devicestatus_latest` — GET devicestatus.
8. `test_profile_current` — GET profile, ensure most-recent is selected.
9. `test_food_list_v3` — GET v3 /food.
10. `test_report_tir_via_real_data` — Upload several SGVs, run `report tir`, verify percentages.

**CLI subprocess tests (`TestCLISubprocess`)** — uses `_resolve_cli("cli-anything-nightscout")`:

11. `test_cli_help` — `--help` exits 0 and lists all groups.
12. `test_cli_version` — `--version` matches `1.0.0`.
13. `test_cli_config_show_no_secrets` — `config show --json` masks secrets.
14. `test_cli_status_info_json` — `status info --json` returns valid JSON with version.
15. `test_cli_full_workflow` — End-to-end via the installed binary:
    - `entries add --sgv 142 --direction Flat`
    - `entries latest --count 1 --json` and verify the value round-trips.
    - `report tir --count 5 --json` and verify a `tir_pct` field is present.
    - `session info --json`.

### Realistic workflow scenarios

**Workflow 1 — Daily glucose check**
- Simulates: caregiver opens dashboard, asks "what's the last hour look like?"
- Operations chained:
  1. `config test` — confirm we're connected.
  2. `entries latest --count 12` — get last hour of 5-min readings.
  3. `report summary --count 12` — compute mean, GMI, CV%.
  4. `report tir --count 12` — Time-In-Range for the hour.
- Verified: counts match, GMI plausibly in 4–10%.

**Workflow 2 — Meal logging**
- Simulates: user posts a meal bolus and verifies it landed.
- Operations:
  1. `treatments add --event-type "Meal Bolus" --carbs 45 --insulin 4.5 --notes "lunch"`
  2. `treatments latest --count 1`
- Verified: returned record has `carbs == 45`, `insulin == 4.5`, eventType matches.

**Workflow 3 — Auto-save / dry-run**
- Simulates: agent runs a one-shot `entries add` and a `--dry-run` add.
- Operations:
  1. `entries add --sgv 110` (auto-save).
  2. `entries add --sgv 111 --dry-run` (no save).
- Verified: session JSON has `modified=true` after step 1, history grows by 1; not by 2.

**Workflow 4 — Time-In-Range over a date range**
- Simulates: weekly report.
- Operations:
  1. Pre-populate stand-in with a known distribution of SGVs.
  2. `report tir --from 2025-04-28 --to 2025-05-04 --json`.
- Verified: TIR/TBR/TAR percentages match hand-computed values.

---

## Part 2: Test Results

Run command:

```bash
CLI_ANYTHING_FORCE_INSTALLED=1 python3 -m pytest cli_anything/nightscout/tests/ -v --tb=no
```

### Summary

| Metric | Value |
|--------|-------|
| Total tests | **57** |
| Passed | **57** |
| Failed | **0** |
| Skipped | 0 |
| Duration | 2.06 s |
| Mode | STAND-IN (no live Nightscout server configured) |

### Full output

```text
============================= test session starts ==============================
platform linux -- Python 3.12.3, pytest-9.0.3, pluggy-1.6.0 -- /usr/bin/python3
cachedir: .pytest_cache
rootdir: /home/jonwi/workspace/cgm-remote-monitor/agent-harness
plugins: anyio-4.13.0
collecting ... collected 57 items

cli_anything/nightscout/tests/test_core.py::TestBackend::test_hash_api_secret_is_lowercase_sha1 PASSED [  1%]
cli_anything/nightscout/tests/test_core.py::TestBackend::test_resolve_secret_passthrough_when_already_hashed PASSED [  3%]
cli_anything/nightscout/tests/test_core.py::TestBackend::test_resolve_secret_hashes_plaintext PASSED [  5%]
cli_anything/nightscout/tests/test_core.py::TestBackend::test_resolve_secret_none_returns_none PASSED [  7%]
cli_anything/nightscout/tests/test_core.py::TestBackend::test_normalize_url_adds_scheme PASSED [  8%]
cli_anything/nightscout/tests/test_core.py::TestBackend::test_normalize_url_strips_trailing_slash PASSED [ 10%]
cli_anything/nightscout/tests/test_core.py::TestBackend::test_normalize_url_keeps_http PASSED [ 12%]
cli_anything/nightscout/tests/test_core.py::TestBackend::test_build_url_v1 PASSED [ 14%]
cli_anything/nightscout/tests/test_core.py::TestBackend::test_build_url_v3 PASSED [ 15%]
cli_anything/nightscout/tests/test_core.py::TestBackend::test_build_url_no_base_raises PASSED [ 17%]
cli_anything/nightscout/tests/test_core.py::TestBackend::test_host_label PASSED [ 19%]
cli_anything/nightscout/tests/test_core.py::TestBackend::test_handle_response_204 PASSED [ 21%]
cli_anything/nightscout/tests/test_core.py::TestBackend::test_handle_response_200_json PASSED [ 22%]
cli_anything/nightscout/tests/test_core.py::TestBackend::test_handle_response_4xx_raises PASSED [ 24%]
cli_anything/nightscout/tests/test_core.py::TestBackend::test_handle_response_500_non_json PASSED [ 26%]
cli_anything/nightscout/tests/test_core.py::TestProject::test_load_config_defaults_when_missing PASSED [ 28%]
cli_anything/nightscout/tests/test_core.py::TestProject::test_save_then_load_roundtrip PASSED [ 29%]
cli_anything/nightscout/tests/test_core.py::TestProject::test_clear_config_removes_file PASSED [ 31%]
cli_anything/nightscout/tests/test_core.py::TestProject::test_get_connection_precedence_args_over_env PASSED [ 33%]
cli_anything/nightscout/tests/test_core.py::TestProject::test_get_connection_env_over_config PASSED [ 35%]
cli_anything/nightscout/tests/test_core.py::TestProject::test_new_session_baseline PASSED [ 36%]
cli_anything/nightscout/tests/test_core.py::TestProject::test_session_save_load_roundtrip PASSED [ 38%]
cli_anything/nightscout/tests/test_core.py::TestProject::test_load_session_missing_returns_baseline PASSED [ 40%]
cli_anything/nightscout/tests/test_core.py::TestProject::test_load_session_corrupt_returns_baseline PASSED [ 42%]
cli_anything/nightscout/tests/test_core.py::TestProject::test_record_history_caps_at_200 PASSED [ 43%]
cli_anything/nightscout/tests/test_core.py::TestEntries::test_epoch_ms_to_iso PASSED [ 45%]
cli_anything/nightscout/tests/test_core.py::TestEntries::test_add_sgv_rejects_bad_type PASSED [ 47%]
cli_anything/nightscout/tests/test_core.py::TestEntries::test_add_sgv_payload_shape PASSED [ 49%]
cli_anything/nightscout/tests/test_core.py::TestEntries::test_list_entries_query_params PASSED [ 50%]
cli_anything/nightscout/tests/test_core.py::TestTreatments::test_add_treatment_payload PASSED [ 52%]
cli_anything/nightscout/tests/test_core.py::TestTreatments::test_list_treatments_propagates_dates PASSED [ 54%]
cli_anything/nightscout/tests/test_core.py::TestReport::test_tir_default_thresholds PASSED [ 56%]
cli_anything/nightscout/tests/test_core.py::TestReport::test_tir_custom_thresholds PASSED [ 57%]
cli_anything/nightscout/tests/test_core.py::TestReport::test_tir_mmol_units_converts_to_mgdl PASSED [ 59%]
cli_anything/nightscout/tests/test_core.py::TestReport::test_tir_empty_safe PASSED [ 61%]
cli_anything/nightscout/tests/test_core.py::TestReport::test_summary_basics PASSED [ 63%]
cli_anything/nightscout/tests/test_core.py::TestReport::test_summary_empty PASSED [ 64%]
cli_anything/nightscout/tests/test_core.py::TestReport::test_gmi_formula PASSED [ 66%]
cli_anything/nightscout/tests/test_core.py::TestReport::test_daily_groups_by_date PASSED [ 68%]
cli_anything/nightscout/tests/test_core.py::TestReport::test_filters_non_sgv_types PASSED [ 70%]
cli_anything/nightscout/tests/test_full_e2e.py::TestStatusE2E::test_status_info PASSED [ 71%]
cli_anything/nightscout/tests/test_full_e2e.py::TestStatusE2E::test_status_version_v3 PASSED [ 73%]
cli_anything/nightscout/tests/test_full_e2e.py::TestStatusE2E::test_verifyauth PASSED [ 75%]
cli_anything/nightscout/tests/test_full_e2e.py::TestEntriesE2E::test_post_then_latest PASSED [ 77%]
cli_anything/nightscout/tests/test_full_e2e.py::TestEntriesE2E::test_list_filters_propagate PASSED [ 78%]
cli_anything/nightscout/tests/test_full_e2e.py::TestTreatmentsE2E::test_post_then_latest PASSED [ 80%]
cli_anything/nightscout/tests/test_full_e2e.py::TestProfileFoodDeviceStatusE2E::test_profile_current PASSED [ 82%]
cli_anything/nightscout/tests/test_full_e2e.py::TestProfileFoodDeviceStatusE2E::test_food_v3 PASSED [ 84%]
cli_anything/nightscout/tests/test_full_e2e.py::TestProfileFoodDeviceStatusE2E::test_devicestatus_latest PASSED [ 85%]
cli_anything/nightscout/tests/test_full_e2e.py::TestReportPipelineE2E::test_report_tir_via_real_data PASSED [ 87%]
cli_anything/nightscout/tests/test_full_e2e.py::TestCLISubprocess::test_help PASSED [ 89%]
cli_anything/nightscout/tests/test_full_e2e.py::TestCLISubprocess::test_version PASSED [ 91%]
cli_anything/nightscout/tests/test_full_e2e.py::TestCLISubprocess::test_config_show_masks_secrets PASSED [ 92%]
cli_anything/nightscout/tests/test_full_e2e.py::TestCLISubprocess::test_status_info_json PASSED [ 94%]
cli_anything/nightscout/tests/test_full_e2e.py::TestCLISubprocess::test_status_verifyauth_json PASSED [ 96%]
cli_anything/nightscout/tests/test_full_e2e.py::TestCLISubprocess::test_full_workflow PASSED [ 98%]
cli_anything/nightscout/tests/test_full_e2e.py::TestCLISubprocess::test_dry_run_skips_save PASSED [100%]

============================== 57 passed in 2.06s ==============================
```

### Coverage notes

- All 9 command groups (`config`, `status`, `entries`, `treatments`, `profile`,
  `devicestatus`, `food`, `report`, `session`) are exercised — either through
  the in-process module API (`TestStatusE2E`, `TestEntriesE2E`,
  `TestTreatmentsE2E`, `TestProfileFoodDeviceStatusE2E`, `TestReportPipelineE2E`)
  or through the installed binary (`TestCLISubprocess`).
- The CLI subprocess class uses `_resolve_cli("cli-anything-nightscout")`
  with `CLI_ANYTHING_FORCE_INSTALLED=1`, so the actually-installed PATH
  command is what gets tested — not a `python -m` fallback.
- Mutations (`entries add`, `treatments add`) are tested for both auto-save
  (`test_full_workflow`) and `--dry-run` suppression
  (`test_dry_run_skips_save`).
- The stand-in server validates SHA-1 `api-secret` headers, so any regression
  in v1 auth hashing would surface as a 401 in the E2E suite.

### Gaps / not covered

- **GUI round-trip** — Nightscout has a web dashboard; the CLI's
  responsibility ends at the JSON API and we do not screenshot or visually
  verify the dashboard.
- **Live Nightscout server** — Setting `NIGHTSCOUT_URL` and
  `NIGHTSCOUT_API_SECRET` switches the same E2E suite to LIVE mode and runs
  it against a real upstream. The repository ships `docker-compose.test.yml`
  so a contributor can boot one with
  `docker compose -f docker-compose.test.yml up -d` before running the suite.

---

## Refine Pass — 2026-05-25

### Added coverage

New command groups and commands (CLI surface expanded from ~14 to ~16 groups,
adding ~25 commands):

| Tier | Added | Where |
|------|-------|-------|
| A | `properties get [names]` (`/api/v2/properties`) | `core/properties.py` |
| A | `v3 create / update / patch / search / history` | `core/v3.py` (`v3_patch`, `v3_history`, richer `v3_search`) |
| A | `treatments update` (PUT /api/v1/treatments) | `core/treatments.py` |
| A | `food add / update / delete / quickpicks / regular` | `core/food.py` |
| B | `entries current / count / times / normalize` | `core/entries.py` |
| B | `profile get-named / setting-at` (CLI wrappers for existing core fns) | `nightscout_cli.py` |
| B | `status versions` | `core/status.py` |
| C | `notifications ack / admin` | `core/notifications.py` |
| C | `profile create / update / delete` (v1 POST/PUT/DELETE) | `core/profile.py` |
| C | `devicestatus add` (v1 POST) | `core/devicestatus.py` |
| C | `report sensor-life` (composes `sensors sessions` with age threshold) | `core/sensors.py` |
| C | `report iob-cob` (composes properties for a single-call snapshot) | `core/properties.py` |

Backend addition: `version="v2"` now uses v1-style auth (`api-secret` header)
so the properties endpoint authorises correctly.

### Test additions

| File | New tests | Scope |
|------|-----------|-------|
| `test_refine.py` | 50 unit tests | Pure mocked-backend coverage of every new core function, including: v2 auth header propagation, properties path joins / name validation, v3 search field merging, v3 patch/history paths, treatments update merge semantics, food write paths, profile write merge, entries current/count/times/normalize, status versions, notifications ack params, devicestatus add validation, sensor-life thresholds (fresh / stale / replace-soon / ongoing-vs-closed). |
| `test_full_e2e.py` (`TestRefineCLISubprocess`) | 13 subprocess E2E tests | Installed-binary tests for: `properties get [all/subset]`, `report iob-cob` summary shape, `status versions`, `entries current`, `entries count --field/--op/--value`, `food add → quickpicks`, `notifications ack / admin`, `devicestatus add → list`, `report sensor-life`, `treatments update` round-trip (add → update → get), `v3 search --filter`. |
| stand-in server | +5 routes + PUT/PATCH handlers | Added `/api/v2/properties[/names]`, `/api/v1/versions`, `/api/v1/entries/current.json`, `/api/v1/food/quickpicks` + `/regular`, `/api/v1/notifications/ack`, `/api/v1/adminnotifies`, `/api/v1/count/<storage>/where`, `/api/v1/times/<prefix>[/regex].json`, `/api/v1/{coll}/<id>.json` (single-record GET), POST handlers for food/devicestatus/profile, full `do_PUT` for v1 collection edits, full `do_PATCH` for v3. |

### Test results — 2026-05-25

```text
$ python3 -m pytest --no-header -q
357 passed in 6.03s
```

Breakdown:

- `test_backend_v2.py`: 31
- `test_core.py`: ~119
- `test_entries_normalize.py`: 12
- `test_excursions.py`: 23
- `test_profile.py`: 13
- `test_refine.py`: **50** ← new
- `test_report_metrics.py`: 18
- `test_sensors.py`: 19
- `test_treatments_validation.py`: 4
- `test_v3.py`: 26
- `test_watch.py`: 9
- `test_full_e2e.py`: ~33 (including 13 new `TestRefineCLISubprocess`)

No regressions; pre-existing 294 tests + 63 new = 357 total.

### Notes on coverage gaps still open

- **API v3 PATCH against live servers** — the stand-in implements PATCH but
  some Nightscout deployments may not have v3 PATCH enabled (gated on
  storage backend). The CLI surfaces the upstream 404 cleanly via
  `NightscoutAPIError`.
- **WebSocket / live alarms** — unchanged; `watch entries` still requires
  the optional socket.io extra and is not exercised in CI.
- **Alexa / Google Home intent endpoints** — `POST /api/v1/alexa` and
  `POST /api/v1/googlehome` are explicitly out of scope (intent-shaped, not
  useful for CLI agents).
- **Smart insulin pen profile push** — `/api/v3/settings` is still reachable
  through the generic `v3` group; a dedicated `settings` shortcut group has
  not been added (low impact for the bridge use case).


---

## Refine Pass — 2026-08-10 (Care Portal event coverage)

### Gap that was closed

The CLI could post the *flat* treatment fields only (carbs / insulin /
glucose / notes). Every Care Portal event type that carries **state** was
therefore unreachable: `Temp Basal` (needs `duration` + `percent`/`absolute`),
`Temporary Target` (`targetTop`/`targetBottom` + `duration`), `Profile Switch`
(`profile`, `percentage`, `timeshift`) and `Combo Bolus`
(`splitNow`/`splitExt`/`enteredinsulin`). Agents could read those records back
but could not create, extend or cancel one — and there was no way to ask
"is an override running right now?".

### Added coverage

| Layer | Added |
|-------|-------|
| `core/treatments.py` | `add_temp_basal`, `add_temp_target`, `add_profile_switch`, `add_combo_bolus`, `add_announcement`, `add_note`, `add_exercise`, `add_care_event`, `_require_non_negative`, `_canonical_target_units`, `CARE_EVENT_TYPES`, `KNOWN_EVENT_TYPES` |
| `core/report.py` | `treatment_totals` (per-day bolus insulin + carbs), `active_treatments` (duration-bearing overrides in effect now), `_num` |
| CLI (`treatments`) | `temp-basal`, `temp-target`, `profile-switch`, `combo-bolus`, `announcement`, `note`, `exercise`, `care-event`, `event-types`, `active`; `add` gains `--duration`, `--pre-bolus`, `--reason`, repeatable `--field KEY=VALUE`, and an unknown-event-type warning |
| CLI (`report`) | `tdd` |

### Test additions

| File | New tests | Scope |
|------|-----------|-------|
| `test_careportal_events.py` | **100** | Builder payload shape + every validation rejection (missing/duplicate rate form, `percent < -100`, negative `absolute`, swapped temp-target bounds, missing bound, bogus units, splits not summing to 100, extended portion without duration, non-positive insulin, blank profile/notes, zero-duration exercise, care-event typo, NaN/non-numeric duration); cancel semantics (`duration=0` → `percent 0` / zero targets); `treatment_totals` (per-day rollup, Temp-Basal insulin excluded, averages/ratio, tz day-boundary shift, epoch-ms timestamps, garbage/NaN/inf/bool inputs, empty); `active_treatments` (running/expired/future, zero-duration cancels never active, ordering, `include_types` filter, field surfacing, naive `now` and naive `created_at` → UTC, garbage); CLI dry-run network-safety for all 8 new mutating verbs; CLI validation errors surface as clean `ClickException` with no request sent; `_parse_field_pairs` coercions and rejections; `treatments active` / `report tdd` / `event-types` in both `--json` and human modes. |
| `test_full_e2e.py` (`TestRefineCLISubprocess`) | **6** | Installed-binary workflows against the stand-in: `temp-basal` → `treatments active` (asserts `remaining_minutes` and `is_override`); `temp-target` round-trip → cancel record; `event-types` → `care-event "Site Change"`; `temp-basal` with no rate exits non-zero client-side; `Meal Bolus` + `Temp Basal` → `report tdd` (asserts the temp basal is *not* summed and `includes_basal: false`); `--field`/`--pre-bolus` passthrough reaching the server as real record fields. |

### Test results — 2026-08-10

```text
$ python3 -m pytest --no-header -q
946 passed in 8.13s

$ python3 -m pytest tests --cov=cli_anything --cov-fail-under=78 -q
TOTAL  3593  608  1110  101  82%
Required test coverage of 78% reached. Total coverage: 82.03%
```

Per-file breakdown after this pass:

- `test_cli_helpers_and_skin.py`: 102
- `test_careportal_events.py`: **100** ← new
- `test_core.py`: 89
- `test_cli_helpers.py`: 66
- `test_refine_v06.py`: 60
- `test_refine.py`: 55
- `test_coverage_gaps3.py`: 53
- `test_coverage_gaps4.py`: 43
- `test_v3.py`: 39
- `test_coverage_gaps2.py`: 38
- `test_full_e2e.py`: 36 (including 6 new Care Portal workflows)
- `test_coverage_gaps.py`: 33
- `test_cli_command_logic.py`: 31
- `test_backend_v2.py`: 29
- `test_entries_normalize.py`: 27
- others (excursions, report metrics, sensors, security, profile, watch,
  treatments validation, import order, collections regression): 145

No regressions: 840 pre-existing tests still pass; 106 new = 946 total.
Module coverage: `core/treatments.py` 98%, `core/report.py` 98%.

### Notes on coverage gaps still open

- **Basal delivery is not summed.** `report tdd` is bolus-only by design —
  reconstructing true TDD needs the profile basal schedule integrated against
  the temp-basal timeline. That is the obvious next refine target and would
  make `report tdd` a real total-daily-dose report.
- **Loop-specific fields** (`isSMB`, `programmed`, OpenAPS `reason` blobs)
  are reachable via `treatments add --field` but have no dedicated verb.
- **`Bolus Wizard` / `D.A.D. Alert`** have no structured verb (the former
  needs the whole bolus-calculator payload); `--field` covers them.

## Refine Pass — 2026-08-12 (rig health: devicestatus parsing + consumable ages)

### Gap that was closed

`devicestatus` was the last collection the CLI passed through **raw**, and it
is the one collection whose value lives entirely inside a free-form
sub-document. Loop, OpenAPS, AAPS, xDrip+ and the pump bridges each spell it
differently (`pump.battery.percent` vs `pump.battery.voltage` vs a bare
`pump.battery` number; `uploader.battery` vs a bare `uploader` vs the legacy
top-level `uploaderBattery`; `loop.iob.iob` vs `openaps.suggested.IOB`), so an
agent asking "is the pump about to run dry?" or "has the loop stalled?" had to
hand-parse five vendor dialects. Nightscout's own `pump`, `upbat`, `loop` and
`openaps` plugins render exactly these as pills.

The CAGE / SAGE / IAGE / BAGE age counters had no CLI equivalent either, even
though `treatments care-event` already writes the exact event-type strings
that drive them. `sensors sessions` / `report sensor-life` covered the sensor
axis only.

### Added coverage

| Layer | Added |
|-------|-------|
| `core/device_health.py` (new) | `pump_status`, `uploader_status`, `loop_status`, `device_inventory`, `device_health`, `age_counters`; helpers `_num`, `_parse_ts`, `_record_dt`, `_sorted_records`, `_first_with`, `_dig`, `_worst`, `_level_low`, `_level_high`; Nightscout-default threshold constants + `AGE_THRESHOLDS_HOURS` / `AGE_EVENT_TYPES` |
| CLI (`devicestatus`) | `pump`, `uploader`, `loop` (`--count` scan depth, `--stale-minutes`) |
| CLI (`report`) | `device-health` (`--count`, `--stale-minutes`), `ages` (`--days`, `--from`) |

### Test additions

| File | New tests | Scope |
|------|-----------|-------|
| `test_device_health.py` | **58** | Helpers (numeric coercion rejecting bool/NaN/inf, timestamp parsing for ISO-Z / naive / epoch-ms / trailing-junk / garbage, severity ordering, inclusive threshold boundaries, newest-first sorting that drops non-dicts). `pump_status`: healthy record, not-found, low reservoir → urgent, low battery → warn, **percent-healthy-but-voltage-dying still urgent**, bare-numeric battery disambiguated (≤2 → volts, else percent), suspended pump flagged, stale record, clock-skew detection, newest-record-carrying-a-pump-doc selection, custom thresholds, malformed sub-documents. `uploader_status`: all three payload shapes, warn/urgent bands, scanning past records with no battery. `loop_status`: Loop and OpenAPS dialects, enacted vs suggested, stale → urgent, `failureReason`, custom thresholds, timestamp fallback, loop-preferred-over-openaps. `device_inventory`: grouping, record counts, stale flag + sort order, missing/non-string device names. `device_health`: composition, worst-section level, all-unknown, stale-device warning, `now=None` wall-clock path. `age_counters`: all four counters present, **missing events report `found: false` not 0h**, threshold bands, Sensor Start *or* Change driving SAGE, newest event wins, future-dated records ignored, custom thresholds, garbage skipped, epoch-ms support, unrelated event types not resetting counters, naive `now` treated as UTC. |
| `test_device_health_cli.py` | **26** | Command wiring with the core mocked: JSON contract for all five commands, `--count`/`--days`/`--from`/`--stale-minutes` plumbing (including the default 45-day window arithmetic and warn-vs-urgent bands), human-readable rendering (warning lines, `no pump data`, `no warnings`, counter table), non-list and empty server responses tolerated, missing-URL guard. |
| `test_full_e2e.py` (`TestRefineCLISubprocess`) | **5** | Installed-binary round-trips against the stand-in server: post a real-shaped pump record → `devicestatus pump` reports urgent reservoir *and* battery; post uploader+loop record → `devicestatus uploader` / `devicestatus loop` parse it; `report device-health` composes all sections and lists the device; three `treatments care-event` posts → `report ages` shows CAGE/IAGE/BAGE found and fresh; `report ages` human output lists all four counters. |

### Test results — 2026-08-12

```text
$ python3 -m pytest --no-header -q
1035 passed in 9.71s

$ python3 -m pytest tests --cov=cli_anything --cov-fail-under=78 -q
TOTAL  3981  615  1280  108  84%
Required test coverage of 78% reached. Total coverage: 83.79%
```

No regressions: all 946 pre-existing tests still pass; 89 new = 1035 total.
Module coverage: `core/device_health.py` **97%**, `core/devicestatus.py` 100%.

Lint: `ruff check cli_anything/` and `ruff format --check cli_anything/` both
clean (the new e2e tests also consumed two previously-unused imports in
`test_full_e2e.py`, dropping the advisory test-lane count from 35 to 33).

### Notes on coverage gaps still open

- **`xdripjs` / CGM transmitter state** (`state`, `stateString`,
  `txStatusString`, transmitter battery) is surfaced in `device_inventory`'s
  `documents` list but has no parsed view of its own — the obvious next
  increment for this domain.
- **No history/trend series.** `report device-health` is a *snapshot*;
  reservoir burn-rate or battery-decay-over-time (which would predict "you
  will run out in ~6 h") is not computed.
- **Thresholds are the Nightscout defaults, not the server's settings.** A
  site that customised `PUMP_WARN_RESERVOIR` etc. will see the CLI's level
  disagree with its own pills; reading `status info`'s settings block to
  inherit them is not wired up. Every threshold is overridable on the core
  functions, but only `--stale-minutes` is exposed as a CLI flag so far.
- **Basal delivery still not summed** in `report tdd` (carried over from the
  previous pass). *Closed in v2.4.0 — see the basal refine section below.*


---

## Refine pass — basal delivery and true TDD (v2.4.0)

### Gap addressed

`report tdd` had shipped since v2.2.0 with `includes_basal: false` because a
`Temp Basal` record is a *rate*, not a dose. The scheduled rate lived in the
profile, the deviations lived in treatments, and nothing joined them — so
delivered basal, and therefore the basal:bolus split, was uncomputable from
this CLI. This pass closes exactly that gap (it was the last open item in the
previous pass's coverage notes).

### Test plan

| File | New tests | Scope |
|------|-----------|-------|
| `tests/test_basal.py` — `TestBasalSchedule` | **17** | Flat and multi-slot schedules totalled correctly; slot lists sorted rather than assumed ordered; `timeAsSeconds` accepted; legacy scalar rate treated as a flat day (with a warning); missing / non-dict / basal-less profiles report `found: false`; unusable slots (bad time, non-numeric or negative value, non-dicts) skipped and counted; all-unusable → not found; duplicate slot times warn; **a schedule not starting at 00:00 leaves the gap undefined** (18 U total, not 24) instead of assuming a rate; implausible rate warns but keeps the value; `scheduled_rate_at` forward-fills and returns `None` (never 0) inside a gap. |
| `tests/test_basal.py` — `TestBasalDelivery` | **29** | No treatments → delivery equals the schedule. `Temp Basal` as percent (relative delta, above and below 100), absolute, and the bare `rate` fallback. **A later temp truncates the running one**; a zero-duration record cancels it; a temp with the same start as its successor is dropped entirely. Temps with no rate fields or no timestamp are ignored *with warnings*. A temp starting before the window still counts. `Suspend Pump`/`Resume Pump`, suspend-with-duration, an unresumed suspend running to the window end (warned), and suspend beating a concurrent temp. **Uncovered schedule time is `unknown_minutes`, not 0 U/hr**, including a percent temp over an undefined slot; percent below −100 clamps at zero. Partial first/last days flagged and excluded from averages; day buckets follow `--tz` while slots are read in the profile's `timezone`; **a DST spring-forward day is 23 h, delivers 23 U and is not mislabelled partial**. No schedule → `found: false`; inverted window rejected; naive datetimes read as UTC; non-dict treatments ignored; **a `Profile Switch` inside the window raises a warning** (its schedule change is not applied) while one before the window does not. |
| `tests/test_basal.py` — `TestTrueTdd` | **6** | Bolus + basal merged into a total with a basal/bolus percentage split; a basal-only day reports 0 U bolus; **a bolus day with no reconstructed basal reports `None`, not 0** (an absent basal figure must not read as "no basal"); an unreconstructable basal falls back to bolus-only with `includes_basal: false`; partial days excluded from averages; empty inputs do not explode. |
| `tests/test_basal.py` — helpers | **4** | Timestamp parsing (ISO-Z, epoch ms, fractional seconds, NaN, out-of-range epoch, bool, junk), numeric coercion rejecting bool/NaN/inf, tz fallback to UTC, and every `HH:MM` / `timeAsSeconds` slot-time variant including the invalid ones. |
| `tests/test_basal.py` — CLI | **21** | Command wiring with the profile/treatment fetchers mocked. `profile basal-total`: JSON contract, human table, `--name`, **an unknown `--name` errors instead of silently using the default**, no-profile path, single-entry store without `defaultProfile`, gap warning rendered. `report basal`: JSON contract, a temp basal reducing delivery, human output, not-computable path, `--days` window, and an assertion that treatments are fetched with the **12 h look-back**. `report tdd`: default stays byte-for-byte bolus-only, `--include-basal` adds the split and preserves `bolus_only`, `--profile` honoured, no-profile degrades to bolus-only, human renderings. |
| `tests/test_full_e2e.py` (`TestRefineCLISubprocess`) | **4** | Installed-binary round-trips against the stand-in server (now seeded with a real basal schedule): `profile basal-total` totals the server's own schedule (21.6 U/day); a **backdated** zero-rate temp basal posted through `treatments temp-basal` drives `report basal` delivered below scheduled; `report tdd --include-basal` exceeds the bolus-only total and reports a sane `basal_percent`; `report basal` human output renders. |

### Test results — 2026-08-19

```text
$ python3 -m pytest --no-header -q
1116 passed in 15.21s

$ python3 -m pytest tests --cov=cli_anything --cov-fail-under=78 -q
TOTAL  4437  620  1480  117  85%
Required test coverage of 78% reached. Total coverage: 85.35%
```

No regressions: all 1035 pre-existing tests still pass; 81 new = 1116 total.
Module coverage: `core/basal.py` **99%** (the three uncovered branches are
defensive `continue`s that the deduplicated breakpoint set cannot reach).

Lint: `ruff check cli_anything/` and `ruff format --check cli_anything/` both
clean.

### Notes on coverage gaps still open

- **`Profile Switch` is not applied during the replay.** A switch mid-window
  (especially with `percentage` or `timeshift`) still replays against the
  profile resolved at call time. The payload now *warns* when a switch falls
  inside the window rather than returning a confidently wrong number, and
  `--profile NAME` is the manual workaround — but honouring the switch is the
  next obvious increment.
- **Basal is reconstructed intent, not confirmed delivery.** Nightscout
  stores commands, not pump acknowledgements; a pump that rejected or
  truncated a temp will not show it here. `basal_source` names this in the
  payload.
- **`report tdd --include-basal` needs write-free profile access** but two
  round trips (profile + treatments); there is no caching between them.
- **Loop performance over time** (percentage of cycles enacted across days,
  loop uptime) is still only a snapshot via `devicestatus loop` — unchanged
  from the previous pass.
- **Thresholds inherited from the server's own settings** remains unwired
  (carried over).

---

## Refine pass — data trustworthiness (v2.5.0)

### Gap addressed

Nightscout's `entries` collection carries four record types (`sgv`, `mbg`,
`cal`, `etr`). The harness could read and write all four, but every analytic
filtered to `type == "sgv"` and discarded the rest — literally
`[e for e in entries if e.get("type", "sgv") == "sgv"]` in both `report.py`
and `excursions.py`. Three holes followed:

1. **`cal` records were opaque.** Dexcom-style uploaders write the affine
   raw→mg/dL transfer function (`slope`/`intercept`/`scale`) that Nightscout's
   own `rawbg` plugin consumes. Nothing parsed or validated it, so the classic
   "the CGM reads 40 points off" root cause was invisible.
2. **Meter-vs-sensor accuracy was uncomputed.** Finger-sticks arrive as `mbg`
   entries and `BG Check` treatments — the only external reference available
   for judging a sensor — and were never paired against `sgv`.
3. **Nothing measured the stream itself.** TIR/GMI/AGP/MAGE/risk weight the
   readings they receive equally, so a window that was 55% empty still produced
   a confident, precise, wrong TIR.

### Test plan

| File | Planned | Scope |
|------|---------|-------|
| `test_calibration.py` | ~85 unit tests | `parse_cal_records` (field parsing, newest-first ordering, interval-since-previous, per-field sanity bands, custom bounds, undated records, non-dict rows); `raw_bg` (all four Nightscout `calc()` branches + the not-computable case); `raw_bg_series` (calibration-in-force selection, entries predating every cal, divergence aggregates, mmol fields); `reference_bgs` (both sources, sensor-sourced exclusion, de-duplication, ordering); `meter_sensor_pairs` (nearest-match, signed offset, window bounds, validation); `clarke_zone` (one case per zone + boundaries); `accuracy_report` (empty, below-min-pairs, clean, MARD warn/urgent escalation, bias direction, zone-D escalation, unmatched refs, by-range buckets, truncation). |
| `test_quality.py` | ~60 unit tests | Timestamp/number helpers and their guard rails; `_overlap_minutes` window merging and clipping; `_normalize_windows` rejection of malformed pairs; `detect_gaps` (threshold default and overrides, missing-reading estimate, ordering, duplicate timestamps, `explained` annotation, validation); `capture_report` (empty→unknown, 100% stream, urgent/warn bands, explicit vs implicit window, duplicates, out-of-order in both input directions, noise histogram incl. unknown codes, gap capping, per-day rows, partial-day exclusion, timezone shift, exclusion windows, ceiling at 100%); `warmup_windows`. |
| `test_data_quality_cli.py` | ~55 CLI tests | Command wiring, JSON contract, human rendering and option plumbing for all five new commands, plus the shared `_entries_window` / `_parse_iso_utc` helpers. Core modules are mocked — no network. |
| `test_full_e2e.py` (additions) | ~18 E2E tests | Seed `cal` / `mbg` records and a deliberately holey sgv stream through the real HTTP transport, then drive the installed CLI as a subprocess. |

**Workflow scenario — "qualify a TIR".** Simulates the question an agent
actually has to answer: *is this Time-In-Range trustworthy?* Operations
chained: seed a stream with a known 2 h hole → `report data-quality` over an
explicit window → `report tir` over the same window. Verified: the TIR is a
real number, and `capture_pct` proves it was computed from only part of the
window.

**Workflow scenario — "explain a gap".** Chained: `report data-quality`
(baseline) → post a `Sensor Change` treatment covering the hole →
`report data-quality --exclude-warmup`. Verified: capture rises, but
`gap_count` is unchanged — the gap is annotated, not suppressed.

### Test results — 2026-08-28

```
tests/test_calibration.py .............................................. 86 passed
tests/test_quality.py ........................................................ 63 passed
tests/test_data_quality_cli.py ............................................... 58 passed
tests/test_full_e2e.py -k DataQuality ......................................... 18 passed

$ python -m pytest tests -q
1341 passed in 13.93s
```

Coverage:

```
cli_anything/nightscout/core/calibration.py    316    3   156    3    99%
cli_anything/nightscout/core/quality.py        239    5   112    5    97%
---------------------------------------------------------------------------
TOTAL                                         5168  631  1802  128    87%
Required test coverage of 78% reached. Total coverage: 87.25%
```

No regressions: all 1116 pre-existing tests still pass; 225 new = 1341 total.
Suite coverage moved 80% → 87%.

Selected E2E artifacts printed by the run (stand-in server):

```
  cal slope=1000.0 intercept=30000.0 sane=True
  raw=100.0 sgv=100.0
  gap 2.08h missing 24 readings
  MARD=8.9% bias=10.0 pairs=7 A+B=100.0%
  capture=58.5% level=urgent gaps=1
  TIR 100.0% computed from only 58.5% of the window
```

That last line is the whole point of the pass: before v2.5.0 the CLI would
have reported `TIR 100.0%` with nothing attached to it.

Lint: `ruff check cli_anything/` and `ruff format --check cli_anything/` both
clean (the two new modules and the modified CLI add zero findings to the
blocking gate).

### Notes on coverage gaps still open

- **`accuracy` cannot separate sensor error from meter error.** MARD here is
  the disagreement between two imperfect devices, attributed entirely to the
  sensor. A meter with its own bias will read as sensor bias. There is no
  Nightscout-side signal that would let the harness split them.
- **Pairing does not interpolate.** A finger-stick is matched to the *nearest*
  sgv within the window rather than to a value interpolated between the two
  neighbours, so `offset_minutes` is exposed for callers who want to tighten
  the match. During a fast rise a 10-minute offset is a real source of apparent
  error, and the report does not currently correct for rate-of-change.
- **Capture assumes a fixed cadence.** `--interval` is a single number for the
  whole window; a rig that changed from 5-minute to 1-minute uploads mid-window
  will be scored against one of them. Detecting the modal cadence per day is
  the obvious next increment.
- **Warm-up exclusion is time-based, not confirmed.** It discounts a fixed
  `--warmup-minutes` after each sensor marker; Nightscout stores no
  "sensor ready" event, so a sensor that warmed up faster or was inserted
  without a Care Portal record is not handled.
- **`entries raw` needs an uploader that exports `unfiltered`.** Libre and most
  Loop rigs do not, and the command correctly reports `raw_mgdl: null` rather
  than fabricating a value — but that means the feature is inert on those
  setups. This is a property of the data source, not a fixable gap.
- **The `etr` entry type is still unused** by any analytic. It is rare in
  practice, but it is the one remaining record type nothing reads.
- **Carried over from earlier passes:** `Profile Switch` is still not applied
  during the basal replay; loop performance over time is still only a snapshot;
  thresholds are still not inherited from the server's own settings.

## Pass: closed-loop automation history (v2.6.0) — 2026-09-04

Gap closed: `devicestatus loop` was a latest-cycle snapshot. A closed-loop
rig posts one devicestatus record per cycle, so the loop's *history* was in
the collection and unread. This pass adds `report loop` over that history.

### Added coverage

| Layer | Added |
|-------|-------|
| `core/loop_report.py` | `loop_cycles` (normalise both `loop` and `openaps` dialects into one cycle shape, window-clipped), `loop_report` (cadence, enactment/received fractions, failure histogram, IOB/COB/recommended-bolus stats, commanded basal, staleness levels) |
| `core/devicestatus.py` | `list_devicestatus` gains `date_lte` (`find[created_at][$lte]`) so windows filter server-side |
| CLI (`report`) | `loop [--days] [--from] [--to] [--count] [--stale-minutes]` |

### Test additions

| File | New tests | Scope |
|------|-----------|-------|
| `test_core.py` (`TestLoopReport`) | **12** | Empty window → `found: false`/`unknown` (never healthy); both dialects normalised (nested `iob.iob`/`enacted.received` vs flat `IOB`/`COB`); window clipping on cycle timestamps; enactment/cadence aggregation math; failure histogram sorted; IOB stats + commanded basal (0.8+1.2+0.9 U/hr × 30 min = 1.45 U); missing fields → `present: 0`, never 0; stale last cycle → `urgent`; < 50 % enactment over ≥ 4 cycles → `warn`; OpenAPS `suggested.reason` counts as a failure only when not enacted; device/flavour breakdowns. |
| `test_full_e2e.py` (`TestReportPipelineE2E`) | **3** | Post 3 loop cycles (one suggestion-only with a reason) → `report loop --days 1 --json` asserts cycle/enactment/failure/cadence/IOB/commanded-basal counts; a historical empty window returns `found: false` with `level: unknown`; human output carries the "cycles over" line. |

### Test results — 2026-09-04

```text
$ python -m pytest tests --cov=cli_anything --cov-fail-under=78 -q
1356 passed; Total coverage: 87%
```

### Notes on coverage gaps still open

- **Carried over from earlier passes, now closed:** loop performance over
  time is no longer only a snapshot — `report loop` aggregates the cycle
  history (cadence, enactments, failures, decision context).
- **`commanded_basal` is intent, not delivery.** It sums rate × duration of
  enacted loop temps; pump confirmations do not exist in the Nightscout
  data model. `report basal` remains the schedule-replay cross-check.
- **`Profile Switch` is still not applied during the basal replay;**
  thresholds are still not inherited from the server's own settings.

## Refine Pass — 2026-09-06 (human-rendering + REPL loop coverage)

### Gap that was closed

Every command's `--json` path was tested, but the **human (non-JSON)
rendering branches** — the default UX when no flag is passed — were largely
unexercised: `nightscout_cli.py` sat at 70 % coverage while every core
module was ≥ 86 %. These branches are pure formatting today, but they are
exactly where a future refactor would silently break an agent's default
view. The REPL command loop (`cli` with no subcommand) was in the same
state: its help/parse-error/ClickException/API-error/unexpected-error/
EOF paths had no tests at all.

### Test additions

| File | New tests | Scope |
|------|-----------|-------|
| `test_cli_human_rendering.py` | **41** | Human tables for `report agp` (incl. count-0 hour buckets → `—`, mmol footer), `report hypos` (events with levels + longest, no-events early return, mmol), `report mage` (value, null → `—`, mmol), `report risk`, `report by-weekday` (mg/dL + mmol), `report daily` (latest path, `--from/--to` path, mmol header), `report gmi` (mg/dL + mmol), `report excursions-by-hour` (mg/dL with missing ICR → `—`, mmol prefers `*_mmol` fields); `profile schedule` (snapshot, missing value → `—`, empty store → "no active profile found"); `sensors sessions` (table, `--with-stats` entry counts, ongoing session); `report loop` human summary (flavours, devices, cadence, suggestion-only, failure histogram, no-failures, not-found is not healthy, last cycle with/without commanded rate); `config set/show/clear/test` human output (secrets masked); `session clear`; and 9 REPL-loop tests (exit/quit/:q, blank lines, help, EOF/KeyboardInterrupt, shlex parse error, unknown command, `NightscoutAPIError` surfaced not raised, unexpected exception surfaced not raised, no-server banner) using a scripted fake `ReplSkin`. |

Report-math tests run against the **real core modules** (entries/
treatments/devicestatus are mocked at the transport level only), so the
tests assert on genuine `report.py` / `sensors.py` / `loop_report.py`
output, not hand-built stubs.

### Test results — 2026-09-06

```text
$ python -m pytest tests --cov=cli_anything --cov-fail-under=78 -q
1397 passed; Total coverage: 91.79%

nightscout_cli.py: 70% → 83% (missing lines 611 → 316)
```

No regressions: all 1356 pre-existing tests still pass; 41 new = 1397 total.

### Notes on coverage gaps still open

- **`nightscout_cli.py` still has ~316 missing lines** — mostly deeply
  interactive branches (prompt-toolkit-dependent REPL paths behind
  `create_prompt_session`) and per-command fallbacks already covered at the
  core layer. Next refine could target the remaining `watch` verbs (86 %).
- Human-rendering tests intentionally assert on stable substrings, not
  exact table geometry, so cosmetic changes don't churn the suite.

## Refine pass 3 — command-surface rendering & safety rails (2026-09-06)

### Gap targeted

The first refine pass covered the `report`/`profile`/`sensors`/`config`
human branches. Still uncovered: the human (non-JSON) rendering of the
`status`, `entries`, `treatments`, `profile`, `devicestatus`, `food`,
`activity` and `notifications` groups, and their validation /
confirmation / dry-run safety rails. `nightscout_cli.py` sat at 83 %.

### Test additions

| File | New tests | Scope |
|------|-----------|-------|
| `test_cli_rendering_gaps.py` | **50** | `status` info/version/last-modified/verifyauth/versions (human field rendering); `entries` latest/list/get/add (human + JSON), slice/times/normalize human tables, and the delete rails (24-hex ObjectId validation, no-TTY abort, `--dry-run` sends nothing, `--yes` success); `entries delete-by-type` (refuses unbounded delete, preview lists IDs without deleting, `--apply --yes` deletes each and collects per-id errors); `treatments` latest/list human, delete rails (abort/dry-run/yes); `profile` current/list/active (slot counts, `no active profile found`), `basal-total --name <unknown>` error; `devicestatus` latest/list/add (no-device error, dry-run, post), delete rails; `food list` human; `activity` latest/list/get; `notifications ack` (dry-run sends nothing, post, human ack line), `notifications admin` (visible vs `hidden — non-admin token`); `report excursions` human table (mg/dL + mmol); `watch entries`/`watch treatments` CLI wiring (callback renders, timeout forwarded); `report loop` human corners (devices line, no-loop-data is not healthy). |

The top-level `--dry-run` flag is passed *before* the subcommand in these
tests — Click does not parse it after the subcommand name — and mutating
runs point `--project` at a throwaway session file so nothing touches the
real HOME. Core modules are mocked at the function level; no network.

### Test results — 2026-09-06

```text
$ python -m pytest tests --cov=cli_anything --cov-fail-under=78 -q
1447 passed; Total coverage: 94.62%

nightscout_cli.py: 83% → 91% (missing lines 316 → 150)
```

No regressions: all 1397 pre-existing tests still pass; 50 new = 1447 total.
CI gate (pytest + ruff check + ruff format + bandit) exits 0.

### Notes on coverage gaps still open

- **`nightscout_cli.py` ~150 missing lines** — mostly prompt-toolkit
  REPL internals behind `create_prompt_session` and deep `v3` /
  `report accuracy` fallbacks already covered at the core layer.
- **`core/watch.py` 86 %** — the socket.io reconnection branches need a
  fake socket transport; a candidate for a future pass.

### Test results — 2026-09-10 (v2.10.0 — `sensors data`)

New coverage for the previously CLI-unexposed per-session glucose
segmentation: `core/sensors.py::session_segments()` (built on
`split_entries_by_session()`) and the `sensors data` command.

| File | New tests | Scope |
|------|-----------|-------|
| `test_core.py` | **14** | `TestSessionSegments`: no sessions/no entries → empty; entries without sessions → pre-first segment; no pre-first bucket when all entries follow the first marker; per-session statistics (count/min/max/mean/first/last/span/in-range percent); the five CGM distribution bands (< 54 / 54-69 / 70-180 / 181-250 / > 250); custom `bands`; ongoing session keeps `session_end: null` + `ongoing: true`; timestamp-less entries are skipped exactly like the bucketing does; empty sessions listed with `readings: 0` / `null` stats; `value`-keyed entries accepted. Plus 4 `TestSensorsDataCommand` CliRunner tests (JSON shape, human table, `--min-readings` filtering, `--from/--to` override wiring). |
| `test_full_e2e.py` | **3** | `TestRefineCLISubprocess`: `sensors data --days 7 --json` shape (segment keys, seeded readings counted), human table output, `--min-readings 1` filtering. |

The top-level `--json` flag is passed before the subcommand (Click parses it
there); the E2E tests seed a `Sensor Change` marker and entries via the CLI
itself so they pass against both the stand-in server and a live one.

```text
$ python -m pytest tests --cov=cli_anything --cov-fail-under=78 -q
1494 passed; Total coverage: 94.66 %

nightscout_cli.py: 91 % · core/sensors.py: 95 %
```

Full CI gate (pytest + `ruff check` + `ruff format --check` + `bandit -ll`)
exits 0.

### Test results — 2026-09-23 (v2.11.0 — `report day`)

New coverage for the one-day clinical snapshot: `core/day_report.py`
(`day_window()` + `day_report()`) and the `report day` command, which
composes glucose summary, band distribution, hypo events, insulin/carb
totals, treatment mix and care events for a single calendar day.

| File | New tests | Scope |
|------|-----------|-------|
| `test_core.py` | **23** | `TestDayWindow` (4): UTC bounds/ISO query strings, day-boundary shift under a non-UTC tz (`Europe/London` local midnight = 23:00Z), `day_in_progress` flag via a `now` override, invalid dates raise `ValueError`. `TestDayReport` (11): glucose block (day slicing excludes neighbours), consensus bands + level-2 extremes (`below_54_count` boundary at 54 mg/dL), severe-low counting, hypo events require ≥15 min, bolus-only insulin/carbs totals (a `Temp Basal` never adds units), `events_by_type` + `care_events`, tz-boundary day slicing, empty date → `found: false` with null blocks, `day_in_progress` warning, half-missing-data warnings, mmol display fields, invalid date. `TestReportDayCommand` (8): JSON shape + window bounds pushed to the server queries, `--include-basal` basal block, `--date` defaults to today, invalid date fails cleanly, human rendering, human empty-day, human basal line. |
| `test_full_e2e.py` | **5** | `TestRefineCLISubprocess`: empty date reads `found: false`; a posted Meal Bolus appears in `insulin` + `events_by_type` with `day_in_progress: true`; human output; invalid date rejected client-side; `--include-basal` returns the `basal` block with the seeded schedule. |

```text
$ /work/venv/bin/python -m pytest tests --cov=cli_anything --cov-fail-under=78 -q
1522 passed; Total coverage: 94.50 %

nightscout_cli.py: 91 % · core/day_report.py: 94 %
```

Full CI gate (pytest + `ruff check` + `ruff format --check` + `bandit -ll`)
exits 0.

### Test results — 2026-10-01 (v2.12.0 — `report logbook`)

New coverage for the web **Reports ▸ Logbook** as a CLI command: the
`logbook` core module (`build_logbook()` + `event_row()`) composes the
per-day CGM/treatment blocks for an inclusive date range, and the
`report logbook` command wires it to the server fetches.

| File | New tests | Scope |
|------|-----------|-------|
| `test_core.py` | **28** | `TestEventRow` (4): fields renamed to logbook names (`carbs` → `carbs_g`, `glucose` → `bg_mgdl`, `duration` → `duration_minutes`, `notes` → `note`) with numeric coercion; fields the server did not send are omitted, never zeroed; unparseable timestamp → `time: null`; non-numeric values kept verbatim. `TestBuildLogbook` (13): inclusive date-range slicing (the previous day's 23:59 reading stays with its own day), events per day in chronological order, missing-field honesty, window bounds include both endpoints, window totals exclude basal (`includes_basal: false`), empty window → `found: false` + bands `null` + per-day null blocks, entries-without-treatments window warning, `to` before `from` raises, `day_in_progress` via a `now` override, `--low/--high` thresholds feeding both bands and hypo detection, mmol display alongside mg/dL storage (sgv is *not* reinterpreted as mmol), tz-boundary day slicing (`Europe/London`). `TestReportLogbookCommand` (11): JSON shape + fetch bounds matching the requested range, `--days N` ending today, `--days` measured back from an explicit `--to`, invalid dates fail client-side, reversed range fails, `--days 0` rejected, human rendering (event rows with insulin/carbs), human empty window, human `--limit` truncation ("… and N more events today"). |
| `test_full_e2e.py` | **4** | `TestRefineCLISubprocess`: empty past window reads `found: false` day-by-day; a posted Meal Bolus appears in today's `events` with insulin/carbs and window totals (totals compared, since the module-scoped stand-in server accumulates rows across tests); human output; reversed range rejected client-side. |

The stand-in server needed no changes — logbook reuses the existing
`/api/v1/entries.json` + `/api/v1/treatments.json` GET surface, so the
tests pass against both the stand-in and a live server.

```text
$ /work/venv/bin/python -m pytest tests --cov=cli_anything --cov-fail-under=78 -q
1560 passed; Total coverage: 94.40 %

nightscout_cli.py: 91 % · core/logbook.py: 100 %
```

Full CI gate (pytest + `ruff check` + `ruff format --check` + `bandit -ll`)
exits 0.

### Test results — 2026-10-08 (v2.13.0 — `report distribution`)

New coverage for the window-wide glucose distribution: the `distribution()`
report in `core/report.py` composes `summary()` + `time_in_range()` with
linear-interpolated percentiles and a fixed-edge histogram, and the
`report distribution` command wires it to the shared `_entries_window`
fetch helper (the same `--days`/`--from/--to` dance every other report
uses, so the window cannot drift).

| File | New tests | Scope |
|------|-----------|-------|
| `test_core.py` | **24** | `TestDistributionCore` (14): `_percentile` exact/interpolated endpoints; known percentiles over a 10-reading ramp (p50 95, p25 72.5, p75 117.5, IQR 45); a single reading is its own p1–p99; empty window → `found: false` with empty bins/percentiles; non-sgv and `sgv: None` readings ignored; bin counts sum to the reading count and pcts to 100 with known 40-wide band membership; readings at/above 400 land in the open-ended top bin (`to_mgdl: null`); custom `--bin-width 100`; mmol display adds `percentile_mmol`/`iqr_mmol`/mmol bin edges while histogram stays mg/dL-sourced; `ranges` block shares the same thresholds (default 70/180 and a custom 110/130 pair); a negative (agent-supplied) reading counts as `outliers.below`; first/last reading ISO stamps; mean/CV/GMI ride along from `summary()`. `TestReportDistributionCommand` (10): JSON shape, window bounds plumbing into `entries.list_entries` (`type_="sgv"`, gte/lte), `--low/--high` plumbing, `--bin-width` plumbing, mmol mode, JSON empty window `found: false`, human output (percentiles/IQR/ranges/populated bins), human empty window message, `--bin-width 0` falls back to the 40-wide default. |
| `test_full_e2e.py` | **5** | `TestDistributionE2E`: posted spread of SGVs read back with the SAME window the report asked for (the module-scoped stand-in server accumulates rows across tests, so the expectation is computed from the server's own answer — `statistics.median` equals linear interpolation at p50), percentiles monotonic p5≤p25≤p75≤p95, bins sum to count, TBR > 0 for the sub-70 readings; empty 2001 window → `found: false`; mmol display twins track mg/dL/18.018; human output lines; workflow consistency — `report distribution`'s `ranges` equals `report tir` over the identical date window. |

No stand-in server changes — `report distribution` reuses the existing
`/api/v1/entries.json` GET surface, so the E2E tests pass against both the
stand-in and a live server.

```text
$ /work/venv/bin/python -m pytest tests --cov=cli_anything --cov-fail-under=78 -q
1590 passed; Total coverage: 94.47 %

nightscout_cli.py: 91 % · core/report.py: distribution fully covered
```

Full CI gate (pytest + `ruff check` + `ruff format --check` + `bandit -ll`)
exits 0.

### Test results — 2026-10-15 (v2.14.0 — `report intraday`)

New coverage for the day × hour glucose heatmap: the `intraday_grid()`
report in `core/report.py` keeps the day dimension and the hour dimension
together (visible to neither `report agp` nor `report daily` alone). The
`report intraday` command wires it to the same window dance as the other
reports (`--days` default 7, `--from/--to` override, `--tz` bucketing both
the day boundary and the hour, `--low/--high` band overrides, mmol display
twins).

| File | New tests | Scope |
|------|-----------|-------|
| `test_core.py` | **8** | `TestIntradayGridCore`: day rows sorted with per-day summary (count/mean/min/max, TIR 66.67 over a 100/200/120/90 spread) and per-hour cells (hour 5 = 2 readings mean 150 TIR 50, hour 8 = 1 reading mean 120); empty window → `found: false` with empty `days`; tz shifts BOTH bucket dimensions (05:00 UTC → hour 14 in Asia/Tokyo; 15:30 UTC Sep 30 → Oct 1 00:30); mmol display adds day and cell `mean_mmol` twins that track mg/dL/18.018; custom `--low/--high` (100/180) drives below/in/above counts at the cell level and the day TIR; mbg, `sgv: null` and timestamp-less entries are ignored (and timestamp-less-only input is `found: false`, not a fabricated grid). |
| `test_full_e2e.py` | **5** | `TestIntradayE2E`: posted SGVs read back through `entries list` with the SAME window (the module-scoped stand-in accumulates rows across tests, so the expectation is computed from the server's own answer); `total_readings` accounts for every reading; per-day cell counts sum to the day count; each day's mean is the reading-weighted mean of its cells; hour cells bounded 0–23; empty 2001 window → `found: false`; mmol twins track mg/dL/18.018 at day and cell level; human output (header row, TIR%, date rows); workflow consistency — every `report intraday` day row (`date`/`count`/`mean_mgdl`/`min_mgdl`/`max_mgdl`/`tir_pct`) equals the `report daily` row for the same date over the identical window. |

No stand-in server changes — `report intraday` reuses the existing
`/api/v1/entries.json` GET surface, so the E2E tests pass against both the
stand-in and a live server.

```text
$ /work/venv/bin/python -m pytest tests --cov=cli_anything --cov-fail-under=78 -q
1603 passed; Total coverage: 93.97 % (78 % gate)

nightscout_cli.py: 89 % · core/report.py: intraday_grid fully covered
```

Full CI gate (pytest + `ruff check` + `ruff format --check` + `bandit -ll`)
exits 0.
### Test results — 2026-10-22 (v2.15.0 — `sensors revoke-last-change`)

New coverage for the sensor-change undo verb: the port of
`scripts/revoke_last_sensor_change.py` into the harness. `core/sensors.py`
gains pure decision logic (`find_last_habridge_pair`), a read-only plan
step (`plan_revoke_last_change`), the executor (`execute_revoke`), and a
dry-run-aware wrapper (`revoke_last_sensor_change`); the `sensors
revoke-last-change` command wires them with the standard rails
(`--json`, global `--dry-run` before any network call, `--yes` /
fails-closed confirm without a TTY).

| File | New tests | Scope |
|------|-----------|-------|
| `test_core.py` | **21** | `TestFindLastHabridgePair` (8): eligible pair found with exact gap/age; most-recent pair wins; non-prefixed (manual) events ignored; empty input is `none` + a reason, never a crash; records > `--max-pair-gap` apart are `unpaired`; stale pair is `too_stale` (age kills it regardless of gap); custom prefix + gap; timezone-naive `created_at` tolerated. `TestPlanAndExecuteRevoke` (6): plan fetches the 2×age window with count + gte/lte and reports `window_from/window_to/scanned`; plan over an empty server is `found: false`; execute deletes both records in order; execute on a refused plan deletes nothing; partial failure surfaces per-record `failed[]` without losing `revoked[]`; `revoke_last_sensor_change(dry_run=True)` never calls delete and returns `would_delete` ids. `TestSensorsRevokeLastChangeCommand` (7): JSON flow with `--yes` (revoked ids + option plumbing), `--max-age-hours`/`--max-pair-gap`/`--entered-by-prefix` propagate, no `--yes` aborts on non-interactive stdin before executing, nothing-to-revoke emits the plan (`found: false` + reason), `--dry-run` makes no HTTP call at all (core mocks that raise on use), human output prints the revoked record list. |
| `test_full_e2e.py` | **7** | `TestSensorsRevokeLastChangeE2E` (real HTTP): seeded ha-bridge-shaped pair (unique per-test `enteredBy` prefix so the shared stand-in server cannot leak pairs across tests) is revoked — `revoked[]` ids match the seeded pair and both records are gone from the server; a ghost prefix yields `found: false` with a reason; enteredBy prefix scope filters records from other senders; `--dry-run` emits the request description and both records survive; without `--yes` it aborts and deletes nothing (fails closed); human output prints "revoked 2 record(s)"; lifecycle workflow — seed → revoke (`found: true`) → revoke again (`found: false`, `status: none`). |

No stand-in server changes — the verb reuses the existing
`/api/v1/treatments.json` GET/POST and `/api/v1/treatments/<id>` DELETE
surface, so the E2E tests pass against both the stand-in and a live server.

```text
$ /work/venv/bin/python -m pytest tests --cov=cli_anything --cov-fail-under=78 -q
1631 passed; Total coverage: 93.93 % (78 % gate)

nightscout_cli.py: 91 % · core/sensors.py: revoke functions fully covered
```

Full CI gate (pytest + `ruff check` + `ruff format --check` + `bandit -ll`)
exits 0.
### Test results — 2026-10-29 (v2.16.0 — bulk backfill import `entries import` / `treatments import`)

New coverage for the gap against the software's array-upload capability:
`POST /api/v1/entries.json` and `POST /api/v1/treatments.json` both accept
a JSON **array** of records (that is how every uploader and migration tool
backfills history), but the harness could only post one record per
invocation. The new `core/import_data.py` module supplies file parsing
(JSON array / NDJSON / CSV, auto-detected), per-row validation into the
exact wire shape (refusing anything that would be stored broken, with the
row index in the error) and chunked array posts where a failed chunk stays
visible and later chunks still run.

| File | New tests | Scope |
|------|-----------|-------|
| `test_core.py` | **57** | `TestParseRecords` (11): JSON array, single object wrapped, NDJSON, NDJSON bad line names the line, CSV with numeric strings, CSV `None` keys dropped, auto-detect of CSV/JSON/NDJSON (a `{`-leading doc parses as JSON and falls back to NDJSON), empty input, unsupported format, non-object rows refused. `TestParseDateToMs` (9): epoch ms, epoch-s → ms (below 1e11), numeric strings, ISO with `Z`, naive ISO taken as UTC, unparseable/None/bool/list refused. `TestCoerceEntryRow` (14): the wire shape (type/sgv/date/dateString/device/direction), sgv default, mbg key mapping, `cal` refused (it silently shifts raw-BG), bogus type, `value` fallback key, missing glucose/date, invalid direction, non-positive value, numeric strings, non-dict rows, row index in every error. `TestCoerceTreatmentRow` (12): the wire shape (`eventType` + `created_at` from `timestamp`), missing eventType/timestamp refused, numeric coercion, negative carbs/insulin, `glucoseType` whitelist, extra scalar passthrough vs. non-scalar refused, notes/enteredBy typing, reserved keys (`sysTime`, `_id`) excluded. `TestImportUploads` (5): chunking (5 rows / chunk 2 → 3 array POSTs, arrays not dicts), failed chunk stays visible (`ok: false`, error text) AND later chunks still run (`posted: 3` of 4), treatments post path (`/treatments.json`), empty input posts nothing, chunk_size < 1 refused. `TestBulkImportCommands` (CliRunner, 11): preview posts nothing (assert zero HTTP calls) with `rows_preview` + hint; `--apply` uploads arrays (`posted`/`count`); invalid rows refuse the file with the first error quoted and **zero** posts; `--skip-invalid` posts exactly the valid rows; stdin + CSV round-trip; global `--dry-run` blocks `--apply` (no HTTP); missing/malformed file are `ClickException`s; treatments preview→apply with `enteredBy` defaulting and `created_at` normalisation; unknown event type warns; missing eventType refuses. |
| `test_full_e2e.py` | **6** | `TestBulkImportE2E` (real HTTP, stand-in + live): preview validates and posts nothing (server check via `entries list --find`); `--apply` backfills 3 entries and round-trips through `entries list --find device=…` with exact sgv values; mixed file refuses without `--skip-invalid` (exit ≠ 0, nothing posted) then posts exactly the valid row with it; global `--dry-run` blocks `--apply` and the server stays empty; treatments workflow — a `Site Change` row imports and feeds the `report ages` CAGE counter (`found: true`, age < 24 h); rows without `eventType` refuse the file. |

No stand-in server changes — the commands reuse the existing
`POST /api/v1/entries.json` / `POST /api/v1/treatments.json` array surface,
so the E2E tests pass against both the stand-in and a live server.

```text
$ /work/venv/bin/python -m pytest tests --cov=cli_anything --cov-fail-under=78 -q
1703 passed; Total coverage: 93.96 % (78 % gate)

core/import_data.py: 92 % · nightscout_cli.py: 90 % (import commands fully covered)
```

Full CI gate (pytest + `ruff check` + `ruff format --check` + `bandit -ll`)
exits 0.
### Test results — 2026-11-07 (v2.17.0 — profile store export / import)

New coverage for the rig-migration gap left open by v2.16.0: the profile
record (wrapper with `defaultProfile` + the named `store` map) could not be
backed up or moved between rigs — `profile create --body-json` required
hand-building the envelope, and nothing validated the store contents that
every basal/IOB consumer reads. The new core functions in
`core/profile.py` (`export_records`, `coerce_profile_record`,
`import_records`, `_check_basal_slots`) and the `profile export` / 
`profile import` CLI commands close it. The transfer is preview-by-default,
chunked, append-only, and validated per record with the row index; the
E2E suite reuses the stand-in's existing `POST /api/v1/profile.json` array
surface, so no stand-in changes were needed.

| File | New tests | Scope |
|------|-----------|-------|
| `test_core.py` | **30** | `TestProfileExport` (3): envelope shape (`kind`/`version` == package version/`exported_at` with `Z`/`count`/`records`), export is strictly read-only (asserts zero HTTP posts), empty server → empty envelope (the CLI layer refuses). `TestCoerceProfileRecord` (15): `_id` stripped and `startDate` kept on the happy path; missing `defaultProfile`, `defaultProfile` not a `store` key, empty `store`, non-object store body, basal-less store body, basal slot without a `time`/`timeAsSeconds` anchor, non-numeric and negative slot rates — all refused with the row index in the message; `rate` alias and string-numeric rates accepted; missing `startDate` stamped with import time; epoch-ms `startDate` normalised to ISO `Z`; object-valued unknown top-level fields refused (wrong payload shape); `--entered-by` stamps missing values but never overrides an existing one; non-dict rows refused. `TestProfileImportUploads` (4): the POST is a JSON **array** on `/profile.json` (the bulk form), a failed chunk is visible (`ok: false` + error text), empty record list and `chunk_size < 1` refused before any HTTP. `TestProfileImportCommands` (CliRunner, 8): `profile export` writes the file and emits a summary with the record count; `--file -` prints the envelope; empty-server export exits 1; import **preview posts nothing** (asserts zero HTTP calls) with `rows_preview` + hint; `--apply` posts the canonical record (array, no `_id`, `enteredBy` stamped); a bad record refuses the file listing the first error with zero posts; `--skip-invalid` posts exactly the valid rows and reports the skipped one; export envelope round-trips through import; foreign `kind` refused; a bare single-record object accepted; NDJSON accepted (2 records); CSV refused with the `profile export` hint; global `--dry-run` blocks `--apply` (no HTTP). |
| `test_full_e2e.py` | **5** | `TestProfileTransferE2E` (real HTTP, stand-in + live): export reads the seeded `Default` profile into a well-formed envelope; preview validates and changes nothing (byte-equal `profile list` before/after); the export → import → `profile list` round-trip posts the store back append-only and verifies it lands; a record without a usable `basal` schedule is refused (exit ≠ 0); import → `profile get-named` → `profile setting-at` → `profile basal-total` workflow resolves the imported named profile's basal (0.7 U/hr → 16.8 U/day). |

```text
$ /work/venv/bin/python -m pytest tests --cov=cli_anything --cov-fail-under=78 -q
1744 passed; Total coverage: 93.90 % (78 % gate)

core/profile.py: export/import fully covered · nightscout_cli.py: 90 %
```

Full CI gate (pytest + `ruff check` + `ruff format --check` + `bandit -ll`)
exits 0.

### Test results — 2026-11-14 (v2.18.0 — window comparison, `report compare`)

New coverage for the therapy-decision gap: every single-window report
(`report summary`, `report tir`, `report daily`) answers "how did it go in
this window?" but never "did it get **better** than the window before?" —
the question every profile switch, sensor change or diet experiment asks.
`report compare` fetches the same metrics for a baseline and a current
window and emits their deltas in one payload, composed from the existing
primitives (`summary`, `time_in_range`, `treatment_totals`) so definitions
cannot drift between the two windows. Core addition in `core/report.py`:
`compare_windows`.

| File | New tests | Scope |
|------|-----------|-------|
| `test_core.py` | **12** | `TestCompareWindows`: deltas are current − baseline (mean absolute + relative %, GMI delta off the 3.31 + 0.02392·mean formula); band-split deltas land in percentage points (TIR 50→100 %, TAR 25→0 %); a dataless window reads `found: false` on its side and every delta it feeds is `null` (never 0); both-windows-empty is safe and the band split is still a well-formed zero result; custom `--low/--high` thresholds apply equally to both windows (asserted identical); mmol display adds `*_mmol` twins while `input_units` stays mg/dL; treatment totals join the payload and deltas (baseline 5 U/60 g vs current 2 U/0 g → −3 U/−60 g) with `Temp Basal` insulin **not** summed (`includes_basal: false`); treatments may be omitted entirely; mbg-only windows are dataless (`found: false`, count == total_readings == 0); custom labels carry through; the `units` field reports the display unit; relative mean-% change is defined for a tiny (0.5 mg/dL) baseline mean. |
| `test_full_e2e.py` | **5** | `TestReportCompareE2E` (real HTTP, stand-in + live): two disjoint historical windows seeded through the stand-in (`3×100 mg/dL` + Meal Bolus 5 U/60 g vs `2×120 mg/dL` + Correction Bolus 2 U) give fully deterministic deltas (mean +20/+20 %, readings −1, insulin −3 U, carbs −60 g) and the windows are echoed in the payload; the human table prints metric/TIR/GMI rows with the mean delta; an empty baseline window is honest (`found: false`, `mean_mgdl`/`gmi_pct` deltas `null`); a half-specified explicit window pair (one flag of four) refuses; the default `--days 1` split stamps a "now" entry into the current window and exits 0 even when the baseline is empty. |

```text
$ /work/venv/bin/python -m pytest tests --cov=cli_anything --cov-fail-under=78 -q
1761 passed; Total coverage: 93 % (78 % gate)

nightscout_cli.py: 87 % (report compare covered) · core/report.py: 98 %
```

Full CI gate (pytest + `ruff check` + `ruff format --check` + `bandit -ll`)
exits 0.

### Test results — 2026-11-22 (v2.19.0 — bulk history export, `entries export` / `treatments export`)

New coverage for the backup/migration gap: v2.16.0 could backfill history
onto a rig and v2.17.0 could move the profile settings, but getting the CGM
/ treatment *history* back **out** of a rig meant repeated hand-capped
`entries list` calls. The two new export commands pull a whole window into
a file the bulk importers accept verbatim, walking the newest-first v1
endpoints backwards with a date cursor (`core/export_data.py`: `fetch_all`,
`export_entries`, `export_treatments`, `to_ndjson`, `to_csv`).

| File | New tests | Scope |
|------|-----------|-------|
| `test_core.py` | **21** | `TestExportData` (21): `fetch_all` paged backwards walk returns oldest-first and each page after the first carries the `$lt` cursor (7 records, page-size 3 → 3 pages, short-page stop without a wasted request); a server that ignores the cursor cannot loop the fetcher or duplicate rows (`_id` de-duplication: first page only); cap cutting mid-page is `truncated: true`; cap landing exactly on a page boundary is probed — `truncated: false` when the store truly ends (6 records, cap 6) and `truncated: true` when more remain (8 records, cap 4); short first page is 1 page / not truncated; `page_size`/`max_records` < 1 refused. `export_entries` envelope shape (`kind`, version, `exported_at` `Z`, `count`, `pages`, `truncated`, filters echo) with the **undated floor** computed and echoed when no `--from/--to` is given and absent when an explicit window is supplied; bad `--type` and non-string date bounds refused. `export_treatments` envelope + `--event-type` server-side filter and no undated floor. Serialization round-trips: `to_ndjson` through `parse_records` verbatim; entries `to_csv` through `parse_records` + `coerce_entry_row` (sgv + mbg rows, `date` ms round-trips); treatments `to_csv` extra scalar columns and the `dropped_nonscalar_columns` cell naming a container value that cannot survive a CSV cell; bad `kind` refused. `parse_records` unwraps both export envelopes under `fmt=json` AND auto-detection, passes profile envelopes through as a single object row, and does not unwrap foreign `kind` values; malformed whole-doc JSON still reports `invalid JSON`. |
| `test_full_e2e.py` | **9** | `TestHistoryExportE2E` (real HTTP, stand-in + live, class-scoped seeding 200 days in the past, `--page-size 2` so the backwards walk is genuinely exercised): json envelope + summary (`count 8`, `pages >= 4`, `truncated false`, echoed `filters`, records oldest-first, envelope `version` == package version); the json export → `entries import` preview round-trip (`parsed 8 / valid 8`, still `POST /entries.json` form); entries CSV export re-imports (mbg row round-trips sparse); truncation is loud (`--max-records 3` → `truncated true` in payload + stderr warning naming `--max-records`); an empty window exits non-zero with `nothing to export` (a backup of nothing is a footgun); treatments json envelope round-trip with `created_at` sorted ascending; `--event-type` filter + ndjson output (2 Meal Boluses, one JSON object per line); human output line `exported 4 treatments record(s) → …`; the migration **workflow**: export → `entries import --apply` (posted 8) → re-export shows the store grew by exactly 8 (append-only, no de-duplication). |

```text
$ /work/venv/bin/python -m pytest tests --cov=cli_anything --cov-fail-under=78 -q
1777 passed; Total coverage: 93 % (78 % gate)

nightscout_cli.py: 88 % (entries/treatments export covered) · core/export_data.py: 97 %
```

Full CI gate (pytest + `ruff check` + `ruff format --check` + `bandit -ll`)
exits 0.

### Test results — 2026-12-03 (v2.20.0 — per-meal outcome report, `report meals`)

New coverage for the meal-analytics gap: `report tdd` answers *how much*
insulin went in and `report summary` answers *what glucose did overall*,
but the one question a meal asks — "this 45 g dinner: what did it do?" —
required eyeballing `report logbook` event rows next to `report intraday`.
`report meals` joins carb-bearing treatments (clustered into eating
events) with the CGM curve over the hours that follow (`core/meals.py`:
`cluster_meals`, `meal_outcome`, `build_meals`).

| File | New tests | Scope |
|------|-----------|-------|
| `test_core.py` | **24** | `TestMealsCore` (16): split-record clustering — carb 45 g + Snack 20 g + post-meal Correction 0.6 U collapse into one 65 g meal with `insulin_units 3.6` and the Temp Basal rate excluded; a gap beyond `--max-cluster-minutes` starts a new meal while a chained 20/20/20 min sequence stays one event; `--min-carbs` filters carb corrections; undated carb records surface a warning instead of vanishing. `meal_outcome`: exact start/peak/trough/end/delta + band split over a rising synthetic curve; NO CGM in the window → `found: false`, no glucose keys at all (never zeros); an open window → `meal_in_progress: true` + `end_basis` naming the latest-reading basis; sparse capture (25-min cadence vs 5 expected) warns; readings before meal start are excluded from the outcome. `build_meals`: payload shape (`local_date`/`local_time`, options echo, `window`), `includes_basal: false` totals, empty window → `found: false` + warning, mmol display adds `*_mmol` twins at the standard divisor. `TestMealsCommand` (8): CLI wiring over mocked fetches — JSON shape with the day-window bounds pushed to BOTH fetchers (`date_gte`/`date_lte`, sgv-only entries query), human table rendering, empty-window `found: false`, `--days 0` / `--min-carbs 0` / `--window-hours 30` validation refusals, `--units mmol` flag. |
| `test_full_e2e.py` | **4** | `TestMealsE2E` (real HTTP, stand-in + live, class-scoped seeding of one split-record meal + a 90-min-to-2 h CGM curve 180 days back): json payload over the CLI subprocess — split records collapsed (65 g / 3.5 U / `bolus_count 2`), full glucose block with rising peak and 100%-summing band split, `meal_in_progress false`; human table output; the **workflow** pairing `report data-quality` (dense seeded window, `capture_pct > 0`) with `report meals` exactly as the SOP recommends; an empty window → `found: false` with empty meal list. |

```text
$ /work/venv/bin/python -m pytest tests --cov=cli_anything --cov-fail-under=78 -q
1818 passed; Total coverage: 92% (78% gate)

nightscout_cli.py: report meals covered · core/meals.py: 94%
```

Full CI gate (pytest + `ruff check` + `ruff format --check` + `bandit -ll`)
exits 0.

### Test results — 2026-12-11 (v2.21.0 — pair-based variability, `report variability`)

New coverage for the variability gap: `summary` (CV), `report mage` and
`report risk` (LBGI/HBGI) all score the *readings*; the two standard
metrics that score the *temporal structure* — CONGA (hour-to-hour
predictability) and MODD (day-to-day repeat) — were missing.
`report variability` computes both from the sgv stream (`core/variability.py`:
`_pair_differences`, `_pair_metric`, `build_variability`).

| File | New tests | Scope |
|------|-----------|-------|
| `test_core.py` | **24** | `TestVariabilityCore` (15): exact-pair CONGA-2 mean/SD math over hourly readings; signed differences kept (falling readings → negative mean) while MODD is absolute; `--hours` horizon selection (CONGA-3 → 2 pairs → `found: false`); empty/invalid windows → `found: false` + `no valid sgv readings`, never zeros; under-MIN_PAIRS metrics left as not-found with warnings; MODD day-vs-day pairs (5 pairs, mean 12.0); tolerance gating ±5 min (7-min-off partner excluded, 4-min partner included, exact beats near); nearest-partner determinism via `_pair_differences` ([35, 10]); epoch-ms `date` vs `dateString` parsing parity; non-sgv/None-sgv filtered; mmol twins at the server divisor (`18.018`) alongside the mg/dL fields; range validation (`hours` 0/13, `tolerance_minutes 0` → ValueError); short-window + under-24 h span warnings; options echo. `TestVariabilityCommand` (9): CLI wiring over mocked fetches — JSON shape (`readings`, `hours`, `tolerance_minutes`, pair counts, `type_ "sgv"`, `count 100000`), human rendering (CONGA-2h/MODD/pairs), empty-window `found: false`, `--days 1` refused, `--hours 13` refused (IntRange), `--hours 6` forwarded, `--units mmol`. |
| `test_full_e2e.py` | **4** | `TestVariabilityE2E` (real HTTP against the stand-in server, class-scoped seeding of two full days of 5-min CGM on a 24 h sinusoid): json payload — `found true`, ≥400 readings, both metrics found with pair counts ≥200, mmol-free mg/dL units, `first_reading`/`last_reading` echo; human output (CONGA-2h/MODD/pairs, no honesty warnings on the dense seed); the **workflow** pairing `report data-quality` (dense `capture_pct ≥ 90`) then `report variability` exactly as the SOP orders it; a short-tolerance run stays honest about pair counts. Exact-value assertions are kept loose because the stand-in server is shared with other E2E classes' entry posts. |

```text
$ /work/venv/bin/python -m pytest tests --cov=cli_anything --cov-fail-under=78 -q
1844 passed; Total coverage: 92% (78% gate)

nightscout_cli.py: report variability covered · core/variability.py: 97%
```

Full CI gate (pytest + `ruff check` + `ruff format --check` + `bandit -ll`)
exits 0.

### Test results — 2026-12-20 (v2.22.0 — bolus behavior report, `report boluses`)

New coverage for the dosing-behavior gap: `report tdd` answers *how much*
insulin went in per day and `report meals` answers *what a meal did to
glucose*, but the bolus **doses themselves** — size distribution, meal vs
correction split, time-of-day pattern, dual-wave handling — had no report.
`report boluses` aggregates the treatment list locally (`core/boluses.py`:
`_extended_dose`, `collect_boluses`, `build_boluses`).

| File | New tests | Scope |
|------|-----------|-------|
| `test_core.py` | **21** | `TestBolusesCore` (14): dose-set statistics (total/mean/median/min/max/population-SD, `days_with_bolus`, first/last); only bolus-type event types count (a `Temp Basal` insulin rate and a `Note` are never doses, same rule as `report tdd`); zero/None/garbage/negative insulin skipped; an undated bolus is skipped *and counted* in `warnings` (never silently dropped); empty window → `found: false`, `mean/max: null`, "unknown, not zero" warning; non-dict rows ignored; epoch-ms `date` accepted; meal-vs-correction split with `mean_g_per_unit` and correction `count_pct`; `by_type` sorted by dose volume with per-type mean; tz-aware time buckets — 05:30Z is the `night` bucket in UTC but `morning` at `Europe/Berlin`, every dose bins exactly once; `largest` top-N sorted descending with carb echo; `top` range validation (0 / "many" → ValueError); dual-wave combo bolus uses the whole `enteredinsulin` dose (a 6 U 50/50 dual-wave is 6 U, extended block `found: true`, `max_minutes 30`); a plain bolus leaves `extended` not-found; window echo. `TestBolusesCommand` (7): CLI wiring over mocked fetches — JSON shape (`bolus_count`, total, max, carbs, `extended`, largest, `count` == `_REPORT_DAY_FETCH_LIMIT`, echoed `date_gte`/`date_lte`), human rendering ("Bolus report", corrections, "3 doses"), empty treatments → `found: false`, `--days 0` refused, `--top 0` refused (IntRange), `--top 1` forwarded (largest capped at the 6 U dual-wave), explicit `--from`/`--to` window forwarding. |
| `test_full_e2e.py` | **4** | `TestBolusesE2E` (real HTTP against the stand-in server, class-scoped seeding of 3 days of meal + correction boluses and one dual-wave `Combo Bolus` whose whole dose lives in `enteredinsulin`): json payload — `found true`, `bolus_count >= 6`, positive totals with `mean <= median <= max`-style ordering checks, `extended.found true` from the seeded combo, the combo visible in `by_type`, `tz` + window echo; human output (Bolus report / corrections / largest); the **workflow** pairing `report tdd` then `report boluses` exactly as the SOP recommends (same dose set behind both); `--days 0` exits non-zero with "at least 1". Exact-value assertions are loose because the stand-in server is shared with other E2E classes' treatment posts. |

```text
$ /work/venv/bin/python -m pytest tests --cov=cli_anything --cov-fail-under=78 -q --durations=10
1869 passed; Total coverage: 92.09% (78% gate)

nightscout_cli.py: report boluses covered · core/boluses.py: 98%
```

Full CI gate (pytest + `ruff check` + `ruff format --check` + `bandit -ll`)
exits 0.
