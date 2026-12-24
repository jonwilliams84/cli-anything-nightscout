---
name: cli-anything-nightscout
description: >-
  Command-line interface for the Nightscout CGM remote monitor.
  Queries and mutates glucose entries, treatments, profiles, device status,
  and the food database on a remote Nightscout server, and computes
  consensus CGM reports (Time-In-Range, GMI/estimated A1C, daily summary)
  plus data-trustworthiness checks (CGM capture completeness, meter-vs-sensor
  MARD and Clarke error grid, calibration records).
  Targets Nightscout REST API v1 + v3 (cgm-remote-monitor 14+/15+).
---

# cli-anything-nightscout

A stateful CLI for the [Nightscout CGM Remote Monitor](https://github.com/nightscout/cgm-remote-monitor)
— useful for AI agents that need to read or post diabetes-management data
on a Nightscout server without a browser.

The CLI talks to a real Nightscout instance over HTTPS. It does not run a
server, ship its own database, or fake data. If no server is reachable,
every network command fails with a clear error.

## Installation

```bash
pip install cli-anything-nightscout
```

**Prerequisites:**

- Python 3.10+
- A running Nightscout server you have credentials for
  (the harness ships `docker-compose.test.yml` to stand one up locally)

## Configuration

Three resolution layers, highest precedence first:

1. CLI flags: `--url`, `--api-secret`, `--token`
2. Env vars: `NIGHTSCOUT_URL`, `NIGHTSCOUT_API_SECRET`, `NIGHTSCOUT_TOKEN`
3. Saved config: `~/.cli-anything/nightscout/config.json`

Additional env-only knobs (no CLI flag — set via env or `config set`):

| Env var | Purpose | Default |
|---|---|---|
| `NIGHTSCOUT_TIMEOUT` | HTTP timeout (seconds) per request | `30` |
| `NIGHTSCOUT_RETRIES` | Retries after the initial attempt (502/503/504, ConnectionError, Timeout). Backoff base-4 from 0.5s. | `2` |
| `NIGHTSCOUT_VERIFY_SSL` | `0` / `false` / `no` disables SSL verification (warns) | `true` |
| `NIGHTSCOUT_CA_BUNDLE` | Path to a custom CA bundle for self-signed / internal-CA hosts | unset |
| `NIGHTSCOUT_UNITS` | Default display units (`mg/dl` or `mmol`) | `mg/dl` |

```bash
cli-anything-nightscout config set \
    --url https://your-site.example.com \
    --api-secret YOUR_PLAINTEXT_SECRET \
    --units mg/dl

cli-anything-nightscout config test       # probe with current creds
cli-anything-nightscout config show       # secrets are masked
```

The plaintext API_SECRET is hashed (SHA-1, lowercase hex) before being sent
to v1 endpoints — matching what the Nightscout web client does. Subject
access tokens (for v3) can be supplied via `--token` or `NIGHTSCOUT_TOKEN`.

## REPL

When invoked without a subcommand, the CLI enters a styled REPL with
prompt-toolkit history and tab-completion.

```bash
cli-anything-nightscout
```

## Command Groups

| Group | Commands | What it does |
|-------|----------|---------------|
| `config` | `set`, `show`, `clear`, `test` | Manage server URL + secret/token |
| `status` | `info`, `version`, `versions`, `last-modified`, `verifyauth` | Server identity / plugin manifest / health |
| `entries` | `latest`, `current`, `list`, `get`, `add`, `import`, `delete`, `delete-by-type`, `slice`, `count`, `times`, `normalize`, `calibrations`, `raw`, `gaps` | CGM glucose readings (sgv, mbg, cal, etr). `calibrations`/`raw` read the `cal` transfer function most reports discard; `gaps` reports the silence *between* readings. |
| `treatments` | `latest`, `list`, `get`, `add`, `import`, `update`, `delete`, `bg-check`, `active`, `event-types`, `temp-basal`, `temp-target`, `profile-switch`, `combo-bolus`, `announcement`, `note`, `exercise`, `care-event` | Treatment events. The named verbs cover the structured Care Portal event types and validate the field combinations before sending. |
| `profile` | `active`, `current`, `list`, `get-named`, `schedule`, `setting-at`, `basal-total`, `create`, `update`, `delete` | Profile records, schedule lookups, scheduled basal U/day |
| `devicestatus` | `latest`, `list`, `add`, `delete`, `pump`, `uploader`, `loop` | Device status snapshots. `pump`/`uploader`/`loop` **parse** the free-form payload (battery, reservoir, suspend state, loop cycle) instead of returning raw JSON. |
| `sensors` | `sessions`, `data`, `revoke-last-change` | **CGM sensor-session detection** — windows between `Sensor Start` / `Sensor Change` treatments. Use this for sensor-change history; `data` slices CGM entries per session with per-segment glucose statistics (min/max/mean, CGM bands, in-range %). `revoke-last-change` (v2.15.0+) deletes the most recent `ha-bridge` Sensor Stop+Start pair (only prefixed `enteredBy`, ≤30 min gap, ≤24 h old — refused otherwise) to undo a double-fired bridge automation. |
| `properties` | `get [names]` | **Derived state from `/api/v2/properties`** — IOB, COB, bgnow, delta, loop, sensor age. The endpoint every HA integration uses. |
| `notifications` | `ack`, `admin` | Acknowledge alarms; list admin notices |
| `activity` | `latest`, `list`, `get`, `add`, `delete` | Activity / exercise records (API v3) |
| `food` | `list`, `quickpicks`, `regular`, `add`, `update`, `delete` | Food database |
| `report` | `tir`, `summary`, `daily`, `gmi`, `agp`, `hypos`, `mage`, `risk`, `by-weekday`, `excursions`, `excursions-by-hour`, `sensor-life`, `iob-cob`, `tdd`, `basal`, `device-health`, `ages`, `data-quality`, `accuracy`, `day`, `logbook`, `distribution`, `meals` (v2.20.0+), `variability` (CONGA + MODD, v2.21.0+), `boluses` (dose-set behavior view, v2.22.0+) | Computed reports + composed snapshots. `data-quality` and `accuracy` grade the **data**, not the glucose; `day` is the one-day clinical snapshot; `logbook` the multi-day treatment log; `distribution` the window-wide percentiles + histogram; `variability` computes the pair-based CONGA and MODD metrics; `meals` joins carb treatments with the post-meal CGM curve (per-meal start/peak/trough/end + band split); `boluses` aggregates the bolus dose set (stats, meal vs correction, time buckets, largest). |
| `v3` | `list`, `get`, `create`, `update`, `patch`, `delete`, `search`, `history` | Generic CRUD + sync over any v3 collection |
| `watch` | (socket.io) | Real-time entries/treatments stream (`pip install '.[watch]'`) |
| `session` | `info`, `save`, `load`, `clear` | Session state (cache + history) |

## Examples

### Daily glucose check

```bash
# Most recent 12 readings (≈ last hour at 5-minute cadence)
cli-anything-nightscout entries latest --count 12

# Time-In-Range over the last 24h
cli-anything-nightscout report tir --count 288

# Mean / GMI / CV summary
cli-anything-nightscout report summary --count 288 --json
```

### Logging a meal

```bash
cli-anything-nightscout treatments add \
    --event-type "Meal Bolus" \
    --carbs 45 --insulin 4.5 \
    --notes "lunch — quesadilla"
```

### Care Portal event types with state

```bash
# Is anything already running? Always check before stacking an override.
cli-anything-nightscout --json treatments active

# Temp basal: --percent is a RELATIVE delta (-50 = half basal), --absolute is U/hr
cli-anything-nightscout treatments temp-basal --duration 30 --percent -50
cli-anything-nightscout treatments temp-basal --duration 0            # cancel

# Temporary target; --duration 0 alone is the cancel record
cli-anything-nightscout treatments temp-target \
    --target-top 120 --target-bottom 100 --duration 60 --reason Activity

# Profile switch / combo (dual-wave) bolus / exercise / note / announcement
cli-anything-nightscout treatments profile-switch --profile Weekend --duration 180
cli-anything-nightscout treatments combo-bolus --insulin 6 --split-now 60 --duration 90
cli-anything-nightscout treatments exercise --duration 45

# Timestamp-only care events — exact strings only (drives the age counters)
cli-anything-nightscout treatments care-event "Site Change"
cli-anything-nightscout treatments event-types --json

# Anything else a plugin defines
cli-anything-nightscout treatments add --event-type "Meal Bolus" --insulin 4 \
    --pre-bolus 15 --field isSMB=true
```

### Filtered query

```bash
cli-anything-nightscout entries list \
    --type sgv --from 2025-04-28 --to 2025-05-04 --count 2016 --json \
  | jq '[.[] | .sgv] | add / length'
```

### Per-day report

```bash
cli-anything-nightscout report daily --from 2025-04-28 --to 2025-05-04
```

## For AI Agents

### Common questions → which command

Before answering a Nightscout question from memory or a local file, check
whether the harness already covers it. Common misses:

| User asks for… | Use this | Notes |
|---|---|---|
| Sensor change dates / sensor-wear history | `sensors sessions --days N` | Detects sessions from `Sensor Start` / `Sensor Change` treatment events stored in Nightscout. Do **not** say "Nightscout doesn't track sensor changes" — it does, via treatments, and this command surfaces them. |
| Sensor age / when to replace | `report sensor-life --threshold-hours 168` | Composes `sensors sessions` with an age threshold. Returns `is_stale` / `should_replace_soon`. |
| **Backfill many readings / migrate from another rig** | `entries import --file F --apply` (v2.16.0+) | Posts a JSON array / NDJSON / CSV file in chunks (the v1 array form uploaders use). Default is preview-only; per-row validation refuses rows with no date / bad direction / bad value with the row index. Append-only — the server does NOT de-duplicate. Treatments: `treatments import` (rows need `eventType` + timestamp). |
| **Move the basal-profile store to another rig / back it up** | `profile export --file F` then `profile import --file F --apply` (v2.17.0+) | Export is read-only and dumps every profile record (defaultProfile + full store map) into one envelope the import accepts verbatim. Import is preview-only by default, validates each record (refuses a defaultProfile that is not a store key, or a profile with no usable basal schedule, with the record index), strips `_id`s, and is append-only — run it once. |
| Undo a double-fired bridge sensor pair | `sensors revoke-last-change --yes` (v2.15.0+) | Deletes the latest `ha-bridge` Sensor Stop+Start pair (≤30 min gap, ≤24 h old) — refuses with `found: false` + `reason` otherwise; pair `--dry-run` first. |
| **Did the change help? (baseline vs current)** | `report compare --days N` (v2.18.0+) | Head-to-head two-window diff: mean, stdev, CV%, GMI, TIR/TBR/TAR and bolus-insulin/carb totals per window with `deltas` = current − baseline, thresholds resolved once for both windows. Default split: last `--days` vs the `--days` before; explicit `--baseline-from/--baseline-to --current-from/--current-to` (all four or none) compare any two windows. An empty window is `found: false` and its deltas are `null`, never 0. |
| **IOB / COB / loop status / right-now snapshot** | `report iob-cob` or `properties get iob,cob,loop` | Derived from `/api/v2/properties` — the canonical "what is happening right now" endpoint. Single round trip. |
| Site changes, cannula changes, pump-battery changes | `treatments list --event-type "Site Change"` (etc.) | Same pattern — they live in `treatments`. |
| **How old is my site / sensor / insulin / pump battery?** | `report ages --days N` | CAGE/SAGE/IAGE/BAGE in hours, with Nightscout's own warn/urgent thresholds. A counter with no event reports `found: false` — say "unknown", never "0 hours old". |
| Pump battery / reservoir / is the pump suspended? | `devicestatus pump` | Parses the pump sub-document. Also reports `clock_skew_minutes`; a drifting pump clock corrupts IOB and basal maths. |
| Phone / uploader battery | `devicestatus uploader` | Handles all three payload shapes uploaders use. |
| Is the loop still running / did it stall? | `devicestatus loop [--stale-minutes M]` | Normalises Loop and OpenAPS/AAPS into one shape; `stale` + `age_minutes` are the "has it stopped?" signal. |
| Overall rig health in one call | `report device-health` | Pump + uploader + loop + which device went quiet. Branch on the single top-level `level`. |
| Recent CGM values | `entries latest --count N` or `entries current` | `current` is a lighter single-record endpoint. |
| Time-in-Range / GMI / daily summary | `report tir` / `report gmi` / `report daily` | Local computation over fetched entries. |
| **What happened on <date>? (one-day snapshot)** | `report day [--date YYYY-MM-DD] [--tz Z]` | Composes glucose summary + bands (<54/>250 extremes), hypo events, bolus/carb totals, treatment mix and care events for one calendar day. No data → `found: false`, never a zero day; unfinished day → `day_in_progress: true`. `--include-basal` adds reconstructed basal. |
| **Day-by-day log over a range (multi-day logbook)** | `report logbook [--from YYYY-MM-DD --to YYYY-MM-DD]` or `--days N` | The web Reports Logbook: per-day glucose/bands/hypos/bolus totals **plus the ordered treatment event list** (`events[]` rows carry only the fields the server sent). No-data day → `found: false`; `--limit` caps the human table only, `--json` is never cut. |
| Edit a logged carb/insulin value | `treatments update <id> --carbs N` | v1 PUT, merges with the existing record. |
| Set / cancel a temp basal or temp target | `treatments temp-basal` / `treatments temp-target` | `--duration 0` cancels. `--percent` is a relative delta, not an absolute rate. Do **not** hand-roll these with `treatments add` — the dedicated verbs validate the field combination. |
| Switch profile, log a combo bolus, log exercise | `treatments profile-switch` / `treatments combo-bolus` / `treatments exercise` | For `combo-bolus`, `--insulin` is the TOTAL dose and the splits must sum to 100. |
| Is a temp basal / temp target / override running now? | `treatments active --hours N` | Returns `remaining_minutes` + `ends_at`. Zero-duration records are cancels and never appear. Check this before stacking another override. |
| Total daily insulin / carbs | `report tdd --days N --tz Z` | **Bolus only** by default — `includes_basal: false`. Do not report that number as a true TDD. |
| **True TDD / basal:bolus split** | `report tdd --include-basal --days N --tz Z` | Replays the profile's basal schedule against temp basals and suspends, then adds bolus. Emits `includes_basal: true` and `basal_percent`. If no profile resolves it degrades to bolus-only — check the flag, don't assume. |
| How much basal was delivered / did the loop cut basal? | `report basal --days N --tz Z` | Per-day scheduled vs delivered basal + minutes under a temp / suspended. `unknown_minutes` is time with no defined rate — that is NOT 0 U/hr. |
| What is my scheduled basal rate / daily basal total? | `profile basal-total [--name NAME]` | Profile intent only, no overrides applied. Per-slot breakdown included. |
| **Can I trust this TIR / how much data is missing?** | `report data-quality --days N --tz Z` | Run this BEFORE `report tir`/`gmi`/`agp`. Those weight the readings they were given equally, so a half-empty window still yields a confident number. Returns `capture_pct`, `level`, per-day rows, gaps, duplicates, out-of-order count, noise histogram. Below 70% capture the glucose statistics are **not interpretable** — say so. |
| When did my CGM drop out / where are the gaps? | `entries gaps --days N` | Start, end, duration and readings lost per dropout, newest first. |
| **What did a meal do? (carbs -> glucose outcome)** | `report meals --days N [--window-hours H] [--min-carbs G]` | Joins carb-bearing treatments (clustered within --max-cluster-minutes, split carb/bolus records collapse together, basal never counted) with the CGM stream: per-meal starting BG, peak + minutes-to-peak, trough, ending BG, end-vs-start delta and the band split over `--window-hours`. No CGM in a window -> `glucose.found: false`; window still open -> `meal_in_progress: true`. Run `report data-quality` first when capture looks thin. |
| **How repeatable is my glucose? (temporal variability)** | `report variability [--days N] [--hours H] [--tolerance-minutes M]` | CONGA-`--hours` (default 2) = mean + SD of the signed differences vs the reading n hours earlier (nearest partner within the tolerance); MODD = mean of the absolute 24 h day-vs-day differences. Under 3 pairs a metric is `found: false` with a warning — never zeros; the pair count is echoed next to each metric. |
| **What does my bolus behavior look like? (doses, not totals)** | `report boluses [--days N] [--from D --to D] [--tz Z] [--top K]` | Dose-set stats (`bolus_count`, `total/mean/median/max_units`), meal (`with_carbs`) vs `corrections` split, night/morning/afternoon/evening `by_time` buckets at `--tz`, `largest` top-K, `extended` dual-wave doses whose whole `enteredinsulin` amount is used. Empty window → `found: false` ("bolus behavior is unknown, not zero"). No glucose in the payload — no `--units` knob. |
| **Is the sensor accurate / does it match my meter?** | `report accuracy --days N` | The only report here with an external reference: pairs `mbg` entries and `BG Check` treatments against the nearest sgv. Returns MARD, bias, %15/15, and Clarke zones. Zone **D** = a real hypo the sensor called fine; zone **E** = would drive the opposite treatment. Under `--min-pairs` (default 5) it returns `found: false` — report "not enough finger-sticks", never a MARD off two sticks. |
| Calibration slope / intercept / when was it last calibrated | `entries calibrations --days N` | Parsed `cal` records with a per-field sanity check. `found: false` means the uploader does not emit them (normal for Libre and most Loop rigs) — it is **not** a clean bill of health. |
| Raw / uncalibrated BG, compression low, calibration drift | `entries raw --count N` | Nightscout's `rawbg`. `raw_mgdl: null` means the uploader exports no `unfiltered` field; do not read it as 0. |
| Which event-type strings are valid | `treatments event-types` | Care-event strings must match exactly or the age counters ignore them. |
| Acknowledge an outstanding alarm | `notifications ack --level N` | `level` 0=info, 1=warn, 2=urgent. |
| Server-side record count | `entries count --field type --op eq --value sgv` | Avoids fetching when you only need the count. |
| Live updates | `watch entries` | Needs `pip install '.[watch]'`. |
| "Does Nightscout have X collection?" | `v3 list <collection>` | Generic v3 CRUD for arbitrary collections. |
| Search by text/notes | `v3 search <collection> --query <regex>` | Multi-field regex; combine with `--filter k=v`. |
| Incremental sync (changes since…) | `v3 history <collection> --since-ms <ms>` | Returns mutations since the given timestamp. |
| **Full glucose distribution (percentiles + histogram)** | `report distribution [--days N/--from ISO --to ISO]` | p1–p99 (interpolated), IQR, fixed-edge histogram (`--bin-width`, default 40 mg/dL, open-ended >=400 top bin), plus the band split under the same thresholds (`ranges`). Empty window → `found: false`; mmol display adds `*_mmol` twins. |

If a question looks like it should be answerable from Nightscout, run
`--help` on the relevant group **before** falling back to local notes or
saying it's unsupported — the answer is usually already there.

- **Always pass `--json`** for machine-readable output. Every command
  supports it.
- **`--dry-run` is network-safe (v2.1.0+).** Mutating verbs print
  `{"dry_run": true, "would": "<verb> <path>", ...}` and DO NOT send the
  request. The session cache is also untouched. Use this freely when
  previewing what an agent would do.
- **Deletes require `--yes` when scripted.** `entries delete`, `treatments
  delete`, `devicestatus delete`, `food delete`, `profile delete`, `activity
  delete`, `v3 delete` all gate on `--yes` (or an interactive Y/N prompt).
- **`entries delete` only accepts an ObjectId.** Type-filter deletes
  (e.g. "drop all sgv") need the explicit, time-bounded `entries
  delete-by-type <type> --before <iso> [--after <iso>] --apply --yes`.
- **Read-only first.** Run `status info` and `status verifyauth` before
  any mutation to confirm both connectivity and credentials. `verifyauth`
  returns `canRead`, `canWrite`, `isAdmin` — only call `entries add` /
  `treatments add` when `canWrite=true`.
- **Units.** The server reports its display units in `status info →
  settings.units`. The local report module assumes mg/dL inputs and
  re-expresses outputs in the requested `--units`. There is **no** silent
  reinterpretation — a reading of 28 is treated as 28 mg/dL, never as
  1.55 mmol/L silently rewritten as 504 mg/dL. Pass `--units mmol`
  explicitly when you want mmol display (or set it via `config set
  --units mmol`).
- **Timestamps.** `entries` use `date` (epoch ms) and `dateString`
  (ISO 8601). `treatments` use `created_at` (ISO 8601).
- **Qualify glucose statistics with capture.** `report tir`/`gmi`/`agp`/`mage`
  weight whatever readings they receive equally — a nine-hour hole does not
  lower a TIR, it just stops contributing. `report data-quality` over the same
  window returns `capture_pct` and a `level`; quote it alongside any glucose
  number computed from a window you did not verify.
- **Unknown is never zero, everywhere in the v2.5.0 surface.** No `cal`
  records → `found: false`. No `unfiltered` field → `raw_mgdl: null`. Fewer
  than `--min-pairs` matched finger-sticks → `found: false` with
  `level: unknown`. An empty entry stream → `capture_pct: null`, not 0%.
- **Report timezones.** `report daily`, `report agp`, `report by-weekday`,
  and `report excursions-by-hour` bucket by hour/day-of-week. v2.1.0+
  defaults to the local system timezone (so 09:00 BST breakfasts land in
  the 09:00 bucket, not 08:00); pass `--tz UTC` or `--tz Europe/London`
  to override.
- **Truncation warnings.** When `--from`/`--to` is supplied, the CLI
  fetches with a large hardcoded count (10000 or 100000). If the result
  hits that limit, a `⚠ result hit count limit …` warning goes to stderr —
  narrow the window or paginate.
- **IDs.** Server-assigned IDs are 24-hex Mongo ObjectIds.
- **Computed reports** are local. `report tir` / `report summary` /
  `report gmi` / `report daily` operate over data fetched from the server;
  there is no server-side report endpoint involved. GMI uses the
  Bergenstal formula: `GMI = 3.31 + 0.02392 × mean_mgdl`.
- **Slice queries** (`entries slice`) accept brace expansion in the regex,
  e.g. `T{15..17}:.*` to match 3pm–5pm entries.
- **Errors.** `NightscoutAPIError` from the backend wraps non-2xx responses
  with the server-supplied `message`. 401s mean the SHA-1 hash, the
  plaintext secret, or the token is wrong.

## Safety note

Nightscout is used for life-critical diabetes management. This CLI is for
monitoring and tooling automation. Do not rely solely on the CLI or any
computed report for therapy decisions; cross-check with the Nightscout web
UI and a healthcare professional.
