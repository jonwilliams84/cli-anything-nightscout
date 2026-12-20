# Nightscout CLI Harness — SOP

A stateful CLI for the [Nightscout CGM Remote Monitor](https://github.com/nightscout/cgm-remote-monitor)
that lets AI agents query and mutate diabetes-management data on a remote
Nightscout server through its REST APIs.

## Backend

The "real software" is a running **Nightscout server** (Node.js + MongoDB).
The CLI does not run a server — it talks to one over HTTPS using:

- **API v1** — `/api/v1/*`, simple REST, auth via SHA-1 hash of `API_SECRET`
  passed in the `api-secret` HTTP header (or `?secret=<sha1>` query param).
- **API v3** — `/api/v3/{collection}`, generic CRUD, auth via subject access
  token passed as `?token=<token>` query param. Bearer JWT is also accepted
  but the subject-token-as-query form is what most ecosystem tools use.

The CLI does **not** reimplement glucose-monitoring logic. It is a structured
client to the Nightscout API; analytic reports (TIR, GMI/A1C estimate, daily
summary) are computed locally from data the server returns.

## Data domains

| Collection | Description | API path |
|------------|-------------|----------|
| `entries` | CGM/glucose readings (sgv, mbg, cal, etr) | `/api/v1/entries` and `/api/v3/entries` |
| `treatments` | Insulin doses, carbs, site change, etc. | `/api/v1/treatments` and `/api/v3/treatments` |
| `profile` | Basal/ratio/sensitivity profile records | `/api/v1/profile` and `/api/v3/profile` |
| `devicestatus` | Pump and CGM device status snapshots | `/api/v1/devicestatus` and `/api/v3/devicestatus` |
| `food` | Food database used by Care Portal | `/api/v1/food` (CRUD + quickpicks/regular) and `/api/v3/food` |
| `activity` | Activity records | `/api/v3/activity` |
| `properties` | Derived state — IOB, COB, bgnow, delta, loop, sensor | `/api/v2/properties[/names]` |
| `notifications` | Alarm ack and admin notices | `/api/v1/notifications/ack`, `/api/v1/adminnotifies` |
| `status` | Server info, version, units, settings | `/api/v1/status`, `/api/v1/versions` |

## Command groups

| Group | Commands | Purpose |
|-------|----------|---------|
| `config` | `set`, `show`, `clear`, `test` | Manage server URL + API secret/token |
| `status` | `info`, `version`, `versions`, `last-modified`, `verifyauth` | Server health, identity, plugin manifest |
| `entries` | `latest`, `current`, `list`, `get`, `add`, `import`, `export`, `delete`, `delete-by-type`, `slice`, `count`, `times`, `normalize`, `calibrations`, `raw`, `gaps` | CGM glucose entries, bulk backfill (`import`) and bulk history export (`export`, v2.19.0+), plus the record types the analytics filter away (`cal` transfer function, raw BG) and the silence *between* readings |
| `treatments` | `latest`, `list`, `get`, `add`, `import`, `export`, `update`, `delete`, `bg-check`, `temp-basal`, `temp-target`, `profile-switch`, `combo-bolus`, `announcement`, `note`, `exercise`, `care-event`, `event-types`, `active` | Treatment events (boluses, meals, site/sensor changes) + the structured Care Portal event types + bulk backfill (`import`) and bulk history export (`export`, v2.19.0+) |
| `profile` | `active`, `current`, `list`, `get-named`, `schedule`, `setting-at`, `basal-total`, `create`, `update`, `delete`, `export`, `import` | Profile records, schedule lookups, scheduled basal totals — plus the full-store export/import pair for backup and rig migration |
| `devicestatus` | `latest`, `list`, `add`, `delete`, `pump`, `uploader`, `loop` | Device status — raw records plus parsed pump / uploader / closed-loop views |
| `sensors` | `sessions`, `data`, `revoke-last-change` | CGM sensor-session detection (windows between `Sensor Start` / `Sensor Change` events) — canonical source for sensor-change history; `data` slices the CGM entries by session with per-segment statistics; `revoke-last-change` undoes the most recent ha-bridge Stop+Start pair |
| `properties` | `get` | Derived state from `/api/v2/properties` — IOB, COB, bgnow, delta, loop, sensor age |
| `notifications` | `ack`, `admin` | Alarm acknowledgement and admin notices |
| `activity` | `latest`, `list`, `get`, `add`, `delete` | Activity / exercise records (API v3) |
| `food` | `list`, `quickpicks`, `regular`, `add`, `update`, `delete` | Food database |
| `report` | `tir`, `summary`, `daily`, `gmi`, `agp`, `distribution`, `intraday`, `hypos`, `mage`, `risk`, `by-weekday`, `excursions`, `excursions-by-hour`, `sensor-life`, `iob-cob`, `tdd`, `basal`, `device-health`, `ages`, `loop`, `data-quality`, `accuracy`, `day`, `compare`, `meals`, `variability`, `boluses` | Computed reports + composed snapshots; `day` is the one-day clinical snapshot; `compare` puts a baseline and a current window head-to-head; `meals` joins carb treatments with the post-meal CGM curve; `variability` is the CONGA + MODD pair-based variability pair; `boluses` is the dose-set behavior view |
| `v3` | `list`, `get`, `create`, `update`, `patch`, `delete`, `search`, `history` | Generic CRUD + sync over any v3 collection |
| `watch` | (socket.io) | Real-time entries/treatments stream (needs `pip install '.[watch]'`) |
| `session` | `info`, `save`, `load`, `clear` | Session state and last-fetched cache |
| `repl` | (interactive) | REPL mode |

## State model

A session JSON file (`session.json`) persists in `~/.cli-anything/nightscout/`
or at a path passed via `--project`. It contains:

- `server_url`, `api_secret`, `api_token` (resolved connection)
- `last_fetched.entries`, `last_fetched.treatments` (most-recent cache)
- `units` (mg/dl or mmol)
- `modified` flag — set when a mutation happens

One-shot mutations (`entries add`, `treatments add`, `entries delete`, etc.)
auto-save the session on success.

## Dry-run and destructive verbs (v2.1.0+)

- `--dry-run` is **network-safe** — mutating commands print
  `{"dry_run": true, "would": "<verb> <path>", ...}` and do not send the
  request. Earlier versions only skipped the session-cache save; that
  behaviour was a silent footgun on a live diabetes dataset.
- `entries delete <id>` accepts only a 24-hex ObjectId. The earlier
  type-filter form (`entries delete sgv` → mass-delete every SGV) is now
  refused. Use `entries delete-by-type <type> --before <iso> --apply --yes`
  for the rare intentional bulk-delete; it requires either `--before` or
  `--after` and lists matched IDs before committing.
- Every delete (`entries`, `treatments`, `devicestatus`, `profile`, `food`,
  `activity`, `v3 delete`) takes `--yes` to bypass the interactive prompt.
  Without `--yes` and without a TTY, the command aborts rather than
  block — agents must always pass `--yes`.

## Care Portal event types (v2.2.0+)

`treatments add` posts any record and takes `--duration`, `--pre-bolus`,
`--reason` and repeatable `--field KEY=VALUE` (values coerced to
int/float/bool/null) for arbitrary Care Portal fields. An event type outside
the known Care Portal list is still sent, but the CLI warns on stderr — a
typo like `Meal bolus` stores a record no plugin reads.

Event types with structured semantics have dedicated, **validated** verbs.
Validation is client-side and deliberate: the server accepts nonsense records
and every downstream consumer then misreads them.

| Verb | Event type | Required shape |
|------|-----------|----------------|
| `treatments temp-basal` | `Temp Basal` | `--duration` + exactly one of `--percent` (relative delta; `-50` = half basal) or `--absolute` (U/hr). `--duration 0` cancels. |
| `treatments temp-target` | `Temporary Target` | `--target-top` ≥ `--target-bottom`, `--duration`, optional `--reason`/`--units`. `--duration 0` alone emits the canonical cancel (targets 0). |
| `treatments profile-switch` | `Profile Switch` | `--profile`; optional `--duration` (omit = open-ended), `--percentage` (>0, 100 = unchanged), `--timeshift` hours. |
| `treatments combo-bolus` | `Combo Bolus` | `--insulin` is the TOTAL dose; `--split-now` + `--split-ext` must equal 100 (ext derived if omitted); an extended portion needs `--duration`. Emits `insulin` = now-portion and `enteredinsulin` = total, so IOB is not double-counted. |
| `treatments exercise` | `Exercise` | `--duration` > 0. |
| `treatments note` | `Note` | `--message`, optional `--duration`. |
| `treatments announcement` | `Announcement` | `--message`; sets `isAnnouncement=1` so the server broadcasts it. |
| `treatments care-event <TYPE>` | timestamp-only | `TYPE` must match the Care Portal string exactly (`Site Change`, `Sensor Start`, `Sensor Stop`, `Sensor Change`, `Insulin Change`, `Pump Battery Change`, `Suspend Pump`, `Resume Pump`, `OpenAPS Offline`, `D.A.D. Alert`) — these strings drive the CAGE/SAGE/IAGE counters. |

`treatments event-types` prints the accepted strings. All of the above honour
`--dry-run`, `--json`, `--created-at` and `--entered-by`.

## Override state and dose totals

- `treatments active [--hours N] [--event-type T]` — duration-bearing
  treatments still in effect *now*, with `remaining_minutes`, `ends_at` and
  the salient fields (`percent`/`absolute`/`targetTop`/`profile`/`reason`).
  Zero-duration records are cancels and never report active. Check this
  before stacking another override.
- `report tdd [--days N] [--from/--to] [--tz Z]` — per-day bolus insulin,
  bolus count, carbs, carb-event count, plus averages and an observed
  g-per-unit ratio. **Bolus only**: a `Temp Basal` is a rate, not a dose, so
  basal is excluded and the payload carries `includes_basal: false` instead of
  pretending to be a true TDD. Pass `--include-basal` (v2.4.0+) to replay the
  profile schedule against temp basals and suspends and get the real number.

## Rig health and consumable ages (v2.3.0+)

The `devicestatus` collection carries its payload inside a free-form
sub-document, and every uploader spells it differently. These commands parse
it once, locally, so an agent never hand-parses five vendor dialects:

| Command | Answers |
|---------|---------|
| `devicestatus pump [--count N]` | Pump battery (`percent` *and* `voltage`), reservoir units, `suspended`/`bolusing`, and `clock_skew_minutes` (pump clock vs upload time — drift silently corrupts every IOB/basal calculation). |
| `devicestatus uploader [--count N]` | Phone/rig battery. Handles `uploader.battery`, a bare numeric `uploader`, and the legacy top-level `uploaderBattery`. |
| `devicestatus loop [--count N] [--stale-minutes M]` | Last closed-loop cycle, normalised across the `loop` and `openaps` dialects: `enacted` vs merely suggested, temp basal rate/duration, IOB/COB, `failure_reason`, and how long ago it ran. |
| `report device-health [--count N] [--stale-minutes M]` | All three plus a per-device inventory of which uploader went quiet. |
| `report ages [--days N]` | CAGE / SAGE / IAGE / BAGE — hours since the last `Site Change`, `Sensor Start`/`Sensor Change`, `Insulin Change` and `Pump Battery Change`. |

`--count` is a *scan depth*, not a page size: a rig with several uploaders
interleaves records that carry no pump document, so the commands walk back
through the last N records to find the newest one that does.

Every payload carries a `level` (`ok` / `info` / `warn` / `urgent` /
`unknown`) and a `warnings` list, so an agent branches on one field instead of
five. `report device-health`'s top-level `level` is the worst of its sections.

Two deliberate choices:

- **Thresholds mirror Nightscout's own plugin defaults** (`PUMP_WARN_BATT_P=30`,
  `PUMP_URGENT_RESERVOIR=5`, CAGE 44/48/72 h, SAGE 144/164/166 h, IAGE
  44/48/72 h, BAGE 312/336/360 h) so the CLI agrees with the web UI's pills.
  They are display thresholds, not clinical advice, and each is overridable.
- **Missing data reports `found: false` / `level: "unknown"`, never `0`.** A
  consumable with no recorded change event is *unknown age*, not brand new;
  emitting 0 h would be a number an agent might act on. Future-dated records
  are ignored as clock errors rather than becoming negative ages.

The age counters are computed from Care Portal treatments the server already
returned, so they work with a read-only token and even when the server-side
cage/sage/iage/bage plugins are disabled. They are driven by exactly the
event-type strings `treatments care-event` writes.

## Basal delivery and true TDD (v2.4.0+)

Nightscout stores basal *intent* in two unrelated places and never reconciles
them: the scheduled rate lives in the **profile** (`basal` slots), and every
deviation from it lives in **treatments** (`Temp Basal`, `Suspend Pump` /
`Resume Pump`). Neither alone answers "how much basal was delivered?", which
is why `report tdd` is bolus-only by default. These commands join the two by
integrating the rate over time.

| Command | Answers |
|---------|---------|
| `profile basal-total [--name NAME]` | Scheduled U/day from the profile, with a per-slot breakdown (start/end, rate, hours, units). This is intent with no overrides applied. |
| `report basal [--days N] [--from/--to] [--tz Z] [--profile NAME]` | Per-day **scheduled vs delivered** basal, plus minutes spent under a temp basal, suspended, or with no defined rate. |
| `report tdd --include-basal [--profile NAME]` | True TDD: bolus + reconstructed basal, with per-day `basal_percent`/`bolus_percent`. The untouched bolus-only payload stays alongside under `bolus_only`. |

Replay rules, all of which are the ways a hand-rolled script gets this wrong:

- **`Temp Basal` percent is a relative delta** (`-50` = half basal), matching
  what `treatments temp-basal` writes; `absolute` is U/hr outright. A bare
  `rate` field is accepted when neither is present.
- **A temp runs until its duration expires *or* a later record supersedes
  it.** Nightscout has no "temp ended" record, and a zero-duration record is
  a *cancel*. Replaying without that truncation double-counts stacked temps.
- **`Suspend Pump` delivers nothing** until the matching `Resume Pump` (or
  its own `duration`). A suspend with neither runs to the end of the window
  and says so in `warnings`.
- **The window clips, it does not extend.** Treatments are fetched with a
  12 h look-back so a temp that started earlier and is still running counts;
  one running past the window end contributes only the part inside it.
- **Schedule times are read in the profile's own `timezone`**, which is often
  not the reporting timezone.
- **A `Profile Switch` inside the window is *not* applied** — the whole window
  replays against one profile. The payload warns when it finds one; use
  `--profile NAME` to pick which schedule to replay.

Two familiar guarantees:

- **Unknown is never zero.** A schedule that does not start at `00:00` leaves
  that span undefined: it is reported as `unknown_minutes` and excluded, not
  delivered at 0 U/hr. A percent temp over an undefined slot is unknown too.
  With no resolvable profile, `--include-basal` degrades to `includes_basal:
  false` rather than claiming 0 U of basal.
- **Partial days are labelled** (`partial: true`) and excluded from averages;
  day length comes from the bucket timezone, so a DST day is 23 or 25 hours
  and is not mistaken for a clipped one.

Basal here is *reconstructed intent*, not pump-confirmed delivery — the
Nightscout API stores commands, not confirmations. The payload names its
source in `basal_source`.

## Closed-loop automation history (v2.6.0+)

`devicestatus loop` reads one cycle — the latest. A closed-loop rig posts a
devicestatus record **per cycle** (every 1–5 minutes), so the history is in
the collection; `report loop` aggregates it:

```bash
report loop [--days N] [--from ISO --to ISO] [--count N] [--stale-minutes M]
```

- **Cadence** — median/mean/max minutes between consecutive cycles. Widening
  max gaps or a creeping median are the early signs of a failing rig.
- **Enactments** — cycles that set a temp basal (`enacted`) vs
  suggestion-only, plus the `received` ack fraction and `failure` histogram
  (`failureReason`, or the OpenAPS `suggested.reason` when the cycle did not
  enact). Only `< 50%` enacted over ≥ 4 cycles raises the level.
- **Decision context** — IOB/COB/recommended-bolus `present/mean/median/max`
  at cycle time. Cycles missing a field contribute nothing (`present: 0`),
  never a zero.
- **`commanded_basal`** — the loop's own commanded temps (rate × duration of
  enacted cycles), in U and minutes. This is intent, not delivery; `report
  basal` is the schedule-replay cross-check.
- **Staleness** — the last cycle's age drives the `level` (default warn at
  30 min, urgent at 60 min, `--stale-minutes` scales both), so a loop that
  stopped reporting reads `urgent` even with a perfect history behind it.

Both vendor dialects are normalised: `loop` (Loop/iPhone — nested
`iob.iob`, `enacted.received`) and `openaps` (OpenAPS/AAPS — flat
`IOB`/`COB`, `suggested`/`enacted`). A window with no loop documents returns
`found: false`, `level: "unknown"` — the rig's state is unknown, and a
window that *should* have cycles but has none is a finding in itself.
`--count` is a fetch/scan depth over devicestatus records (default 10000),
not a cycle count; a truncated fetch warns.

## Data trustworthiness (v2.5.0+)

Nightscout's `entries` collection carries four record types. Every analytic in
this harness before v2.5.0 filtered to `type == "sgv"` and discarded the rest,
and none of them measured the *stream* — a window that is half empty still
produces a confident, precise, wrong TIR, because the missing hours are
weightless rather than counted as unknown.

| Command | Answers |
|---------|---------|
| `report data-quality [--days N] [--from/--to] [--interval M] [--exclude-warmup] [--tz Z]` | CGM capture completeness: actual vs expected readings overall and per calendar day, gap list, duplicate timestamps, out-of-order delivery, sensor-noise histogram. |
| `entries gaps [--days N] [--interval M] [--min-gap M]` | Just the dropouts — start, end, duration, readings lost. Newest first. |
| `report accuracy [--days N] [--window-minutes M] [--min-pairs N]` | Meter vs sensor: MARD, median ARD, bias, MAD, ISO-style %15/15, %20/20, %40/40 agreement, Clarke error-grid zones A–E, and a hypo/target/hyper breakdown. |
| `entries calibrations [--days N]` | Parsed `cal` records: slope / intercept / scale, interval since the previous calibration, and a per-field sanity check. |
| `entries raw [--count N] [--cal-days N]` | Nightscout's `rawbg` — the uncalibrated value beside the calibrated `sgv`, plus the divergence between them. |

Rules that matter:

- **The window you asked for is the window scored.** `capture_report` defaults
  its window to first→last reading only when no explicit range is given; the
  CLI always passes the resolved `--days`/`--from`/`--to` range. Otherwise an
  uploader that died three days ago scores 100%, because the window shrinks
  with the data.
- **`report accuracy` is the only report here with an external reference.**
  Everything else grades the CGM using the CGM. It pairs `mbg` entries *and*
  `BG Check` treatments against the nearest sgv inside `--window-minutes`
  (default 15). `BG Check` rows with `glucoseType: Sensor` are excluded by
  default — scoring the CGM against a number that came off the CGM measures
  nothing. Readings uploaded as both an `mbg` entry and a `BG Check` are
  de-duplicated on (second, value) so they count once.
- **Clarke zone D and E are called out separately.** They are not "worse B"s:
  a D is a real hypo the sensor said was fine, an E would drive treatment in
  the wrong direction. Either one forces `level: urgent` regardless of MARD.
- **A verdict needs data.** Under `--min-pairs` (default 5) matched pairs the
  numbers are still returned but `found: false` / `level: unknown`. A MARD off
  two finger-sticks is noise.
- **Gaps are annotated, never hidden.** `--exclude-warmup` removes the ~2 h of
  expected silence after each `Sensor Start`/`Sensor Change` from the
  *denominator* (composing with the same events `sensors sessions` reads), but
  the gap still appears in the list with `explained: true`. Suppressing it
  would let a genuinely dead uploader disappear behind a sensor change.
- **Per-session glucose segments (v2.10.0+).** `sensors data` slices the CGM
  entries in the window by sensor session (the same `Sensor Start` /
  `Sensor Change` windows `sensors sessions` detects) and reports each
  segment's reading count, first/last reading, covered span, min/max/mean
  (mg/dL), the standard CGM bands (< 54 / 54-69 / 70-180 / 181-250 / > 250)
  and the in-range percentage. Readings older than the first detected marker
  land in segment `0` (`session_start: null`); the newest session is
  `ongoing: true` and keeps `session_end: null`. Empty sessions are listed
  with `readings: 0` and `null` statistics — an empty sensor day is shown,
  not dropped — and `--min-readings N` (default 1) hides the thin ones.
  Segment stats weight each reading equally and never notice a hole; pair
  them with `report data-quality` before quoting anything.
- **Unknown is never zero.** No `cal` records → `found: false`, not a clean
  bill of health; Libre and most Loop uploaders never emit them. An entry with
  no `unfiltered` field → `raw_mgdl: null`. Nightscout's own `rawbg` returns
  `0` in that case, which is indistinguishable from a real reading, so this
  harness deliberately diverges.
- **Calibration bounds are heuristics, not spec.** The slope/intercept/scale
  bands (`CAL_SLOPE_MIN` etc. in `core/calibration.py`) describe Dexcom G4/G5
  records as observed in the wild; every bound is a keyword argument.

The intended workflow is to run `report data-quality` *first* and treat its
`capture_pct` / `level` as a qualifier on every glucose statistic that follows.

## One-day snapshot (v2.11.0+)

`report day [--date YYYY-MM-DD] [--tz Z] [--units U] [--include-basal
[--profile NAME]]` composes the five commands an agent would otherwise chain
for a single calendar day:

- **glucose** — count, mean/stdev/CV/GMI, min/max with the first and last
  reading timestamps of the day.
- **bands** — the consensus TIR/TBR/TAR split (70–180 mg/dL or 3.9–10.0
  mmol/L by `--units`) plus the level-2 extremes `below_54_count` /
  `above_250_count`. With no usable readings these are `null`, never 0.
- **hypo_events** — distinct ≥15-min dips below the low threshold (same
  rules as `report hypos`).
- **insulin** — bolus units/count and carbs/carb-event count for the day,
  bolus-only exactly like `report tdd` (`includes_basal: false`);
  `--include-basal` adds a `basal` block with the day's scheduled vs
  delivered units (same reconstruction as `report basal`).
- **treatments** — `treatment_count`, `events_by_type` breakdown and
  `care_events` (site/sensor/insulin/pump changes with timestamps).

Honesty rails: a date with neither readings nor treatments is
`found: false` (glucose/bands/insulin are `null`); an unfinished day is
`day_in_progress: true`; readings without treatments (or the reverse) emit a
warning. `--date` defaults to *today* in the `--tz` zone; an invalid date is
rejected client-side.

## Logbook (v2.12.0+)

`report logbook [--days N] [--from YYYY-MM-DD --to YYYY-MM-DD] [--tz Z]
[--units U] [--low MGDL] [--high MGDL] [--limit N]` is the web UI's
**Reports ▸ Logbook** as a CLI command: for an inclusive date range
(day boundary = `--tz`) it fuses the CGM band breakdown with the ordered
treatment log, day by day — `report day` for *one* date, this for the
window.

Per day the JSON returns the same blocks as `report day` (glucose, bands
with `below_54_count`/`above_250_count`, `hypo_events`, bolus-only
`insulin`, `events_by_type`, `care_events`) **plus `events`** — one compact
row per treatment in the day, chronological, with fields the server sent:
`time` (HH:MM in the tz), `event_type`, `insulin`, `carbs_g`, `bg_mgdl`,
`duration_minutes`, `rate`, `percent`, `note`. Keys the server did not send
are **omitted, never zeroed** — a bolus without `carbs` has no `carbs_g`.

- The window block adds the band split computed over the whole range and
  the insulin/carb totals + averages (`includes_basal: false` — Temp
  Basals are rates, not doses; pass `report basal` separately for delivery).
- `--days N` (default 3) sizes the window ending at `--to` or today in the
  `--tz` zone; an explicit `--from` overrides the sizing. `to` before
  `from` and non-`YYYY-MM-DD` dates fail client-side.
- `--low/--high` override the 70/180 threshold pair (mg/dL) for the band
  split *and* the hypo detection.
- `--limit` caps the event table printed in human mode only; `--json`
  output is never cut.
- A date with no data is `found: false` with an empty `events` list; an
  unfinished day is `day_in_progress: true`; readings-without-treatments
  (and vice versa) emit per-day warnings and the same window-level pair.

## Distribution (v2.13.0+)

`report distribution [--days N] [--from ISO --to ISO] [--units U]
[--low MGDL] [--high MGDL] [--bin-width MGDL]` answers "what is the SHAPE
of my glucose over the whole window?" — the global picture `report tir`
(three band percentages) and `report agp` (percentiles per hour of day)
each only half-give.

JSON: `found`, `count`, `units`, `low/high_threshold` (display units),
mean/stdev/min/max `*_mgdl` (+ `*_mmol` under mmol display), `cv_pct`,
`gmi_pct`, `percentile_mgdl` (`p1`…`p99`, linear-interpolated over all
valid sgv readings), `iqr_mgdl` (p75–p25), `bins[]` (fixed-edge
histogram: `from_mgdl`/`to_mgdl`, mmol twins under mmol display, `label`,
`count`, `pct`), `outliers` (readings below the 0 floor), and `ranges` —
the band split under the same `--low/--high` thresholds, byte-identical
to `report tir` over the same window.

- Histogram edges are fixed: 0–400 mg/dL in `--bin-width` (default 40)
  steps; readings at or above the ceiling go into the open-ended top bin
  (`to_mgdl: null`), so two windows/sensors are directly comparable.
- Zero valid readings is `found: false` with empty `bins`/`percentiles`
  — never an all-zero distribution; a single reading is its own
  every-percentile.
- Thresholds are interpreted in display units and default to the
  consensus 70–180 mg/dL / 3.9–10.0 mmol/L pair, exactly like `report
  tir`.
- Human mode prints the percentile row, the populated histogram bins with
  a count/pct/#-bar, and the band split; `--json` is never summarized.

## Intraday grid (v2.14.0+)

`report intraday [--days N] [--from ISO --to ISO] [--tz Z] [--units U]
[--low X] [--high X]` is the web UI's **Intradays / day-to-day** view:
"every day around 15:00 I blow through 250" is invisible to `report agp`
(it collapses days into one hourly profile) and to `report daily` (it
collapses hours into day totals). `report intraday` keeps both dimensions
at once — **one row per day, one cell per hour that has readings**.

JSON: `found`, `total_readings`, `units`, `low/high_threshold` (display
units), and `days[]` — each with `date`, `count`,
`mean/min/max_mgdl` (+ `*_mmol` under mmol display),
`tir_pct`/`below_pct`/`above_pct`, and `cells[]` (one per *observed* hour:
`hour`, `count`, `mean_mgdl` (+ `mean_mmol`), `tir_pct`,
`in_range_count`/`below_count`/`above_count`).

- `--tz` moves BOTH the day boundary and the hour bucket — a 23:30 UTC
  reading belongs to the day and hour it is at the *clinic's* clock, not
  UTC's. Default: the local system timezone, like `report agp`/`daily`.
- Cell thresholds and day band splits use the consensus 70–180 mg/dL pair
  (override with `--low/--high`, interpreted in display units), the same
  definitions as `report tir`.
- Day rows are byte-identical to `report daily` rows given the same window
  and timezone — no drifted definitions, checked by the E2E workflow test.
- Honesty rails: no valid readings → `found: false` with an empty `days`
  list, never a zero grid; cells only cover observed hours — a missing
  hour is genuinely missing data, never a fabricated 0.

## Sensor-change undo (v2.15.0+)

`sensors revoke-last-change [--yes] [--max-age-hours H] [--max-pair-gap N]
[--entered-by-prefix P]` undoes the most recent **ha-bridge Sensor Stop +
Sensor Start treatment pair** — the recovery move when a bridge automation
double-fires and posts a bogus pair. Nightscout keeps no deletion history,
so the ability had previously lived only in the standalone
`scripts/revoke_last_sensor_change.py`; it is now a first-class command
with the same safety rails:

- only records whose `enteredBy` starts with the `entered_by_prefix`
  (default `ha-bridge`) are candidates — **manually-entered sensor events
  are never eligible**;
- the Stop and the Start must be within `--max-pair-gap` minutes of each
  other (default 30), else they are not a pair (`found: false`,
  `status: "unpaired"`);
- the pair must be younger than `--max-age-hours` (default 24), else
  `status: "too_stale"` — old records carry context that is easy to
  misidentify, so revoking them is refused and the command points at
  `treatments delete <id>` instead;
- the scan window is twice `max_age_hours`, and the JSON plan carries
  `window_from`/`window_to`/`scanned` so the caller sees exactly what was
  searched;
- global `--dry-run` prints the request description and (as with every
  mutating command) sends nothing; scripted use needs `--yes` (without a
  TTY and without `--yes` it aborts, like every destructive verb).

JSON result: a plan (`found`, `status`, `reason`, `stop`/`start`
summaries, `pair_gap_minutes`, `pair_age_hours`) when nothing was revoked,
or `found: true` with `revoked[]` and `failed[]` — a partially deleted pair
is reported per record, never silent.

Core functions in `core/sensors.py`: `find_last_habridge_pair` (pure
decision logic), `plan_revoke_last_change` (read-only fetch + decision),
`execute_revoke` (the deletes), `revoke_last_sensor_change` (wrapper).

## Bulk backfill import (v2.16.0+)

`entries import --file F` and `treatments import --file F` backfill many
records in one command. Nightscout's v1 API accepts a JSON **array** on
`POST /entries.json` and `POST /treatments.json` — the form every uploader
and migration tool uses — but the harness could previously only post one
record per invocation, so backfilling a rig-to-rig migration or a
care-event backlog meant one CLI call per record.

- **Formats**: `--format auto` (default) detects a JSON array, NDJSON
  (one object per line) or CSV (header required; numeric fields arrive as
  strings and are coerced). `-` reads stdin.
- **Preview is the default**: rows are parsed, validated and shown —
  `dry_run: true`, `rows_preview`, how many `chunks` would be sent — and
  nothing is posted. `--apply` commits; global `--dry-run` stays
  network-safe on top of `--apply`.
- **Chunked upload**: rows post as JSON arrays, `--chunk-size` (default
  100, max 2000). Per-chunk results are always reported (`ok`, `error`):
  a failed chunk is visible and later chunks still run, so the caller
  sees how far the backfill got.
- **Row validation refuses anything that would be stored broken** (errors
  carry the row index): no date (a backfill row without one would be
  filed at *import* time), unknown `direction`, non-positive glucose,
  treatments without `eventType` (stored but read by no plugin) or
  without a timestamp, `glucoseType` outside `Finger`/`Sensor`/`Manual`,
  non-scalar extra fields. Entry types: only `sgv` and `mbg` — `cal` and
  `etr` are refused (a broken `cal` record silently shifts every raw-BG
  reading). Unrecognized treatment event types are sent but warned about,
  same as `treatments add`.
- **All-or-nothing by default**: one invalid row refuses the file; the
  JSON payload lists every invalid row. `--skip-invalid` uploads the
  valid rows and reports the skipped ones with their row-level error.
- **Append-only, no de-duplication**: the server does not detect
  duplicates, so re-importing the same file duplicates the records — run
  once, and check with `entries count` / `treatments list --find`.
- Timestamps accept epoch-ms, epoch-s (< 1e11), numeric strings and ISO
  8601 (`Z` or naive, naive taken as UTC); rows may override `device` /
  `enteredBy`, with `--device` / `--entered-by` as the per-command
  defaults. Mutating commands auto-save the session.

Core functions in `core/import_data.py`: `parse_records` (file
parsing), `coerce_entry_row` / `coerce_treatment_row` (per-row
validation + wire-shape normalisation), `import_entries` /
`import_treatments` (chunked array posts), `parse_date_to_ms` (the
timestamp coercion).

## Profile store export & import (v2.17.0+)

A profile record is the one thing on a rig that cannot be re-typed from
memory: a wrapper naming `defaultProfile` plus a `store` map of named
profiles, each holding `basal` / `carbratio` / `sens` / target slot lists.
v2.16.0 moved the history; this pair moves the settings:

- **`profile export --file F`** — read-only dump of *every* profile record
  into one JSON envelope (`kind`, `version`, `exported_at`, `count`,
  `records`). `--file -` prints to stdout. An empty server refuses: a
  backup of nothing is a footgun.
- **`profile import --file F`** — accepts the export envelope verbatim, a
  bare JSON array, a single record object, or NDJSON (`--format auto`).
  CSV is refused with a pointer at `profile export` — profile rows are
  full records, not flat rows, so a CSV round-trip would lie.
- **Preview is the default**: records are parsed and validated,
  `dry_run: true` + `rows_preview` (default name, named profiles,
  `startDate`) + the chunk count are emitted, nothing is sent. `--apply`
  commits; global `--dry-run` stays network-safe on top of `--apply`.
- **Validation refuses anything the server would store but no plugin could
  use** (errors carry the record index): missing `defaultProfile`, a
  `defaultProfile` that is not a `store` key, empty/non-object `store`, a
  named profile with no usable `basal` schedule (non-empty slot list, each
  slot a numeric `value`/`rate` ≥ 0 anchored at `time` or
  `timeAsSeconds`), and unexpected object-valued top-level fields (the
  wrong payload shape). `_id` is stripped on import; a missing `startDate`
  is stamped with import time; `--entered-by` stamps records without one.
- **Chunked array posts** to `POST /profile.json` (`--chunk-size`, default
  100, max 2000); per-chunk results are always reported (`ok`, `error`).
- **Append-only, no de-duplication**: re-importing the same file
  duplicate-stamps profile history (newest `startDate` wins) — run it
  once. Verify afterwards with `profile list` / `profile get-named` /
  `profile basal-total`.

Core functions in `core/profile.py`: `export_records`, 
`coerce_profile_record` (per-record validation), `import_records`
(chunked array posts), `_check_basal_slots` (the basal-schedule rule).

## Window comparison (v2.18.0+)

`report compare [--days N] [--baseline-from/--baseline-to --current-from/--current-to] [--low L --high H] [--tz Z] [--units U]`
— every therapy question is comparative ("did the profile switch lower my
TIR?", "is the new sensor reading high?") and the single-window reports
(`report summary`, `report tir`) cannot answer one by themselves. This
command fetches the SAME metrics for a **baseline** window and a **current**
window and emits their deltas in one payload:

- **Default windows**: the current window is the last `--days` days (today
  in the `--tz` zone back to `days-1`), the baseline is the `--days` immediately
  before it. Explicit `--baseline-from/--baseline-to --current-from/--current-to`
  override the split (all four or none — a half-specified pair refuses, so two
  windows of different shape can never be silently mismatched).
- **Deltas are `current - baseline`** for readings count, mean (absolute +
  relative %), stdev, min, max, GMI%, CV% and the TIR/TBR/TAR split in
  percentage points, plus bolus insulin (`insulin_units`) and carbs
  (`carbs_g`) when treatment records are fetched for both windows.
- **One band, two windows**: the 70/180 mg/dL consensus pair (or
  `--low/--high`) is resolved ONCE and applied to both windows — the deltas
  are always apples-to-apples.
- **Honesty rails**: a window with no valid readings is `found: false` on
  its side and every `deltas.` field it feeds is `null`, never a misleading
  0; mbg entries are excluded so `count` and `total_readings` agree;
  `Temp Basal` counts as a rate, not a dose (`includes_basal: false`, same
  rule as `report tdd`); the windows are echoed in the payload so the
  caller sees exactly what was compared.
- **Unit consistency** as everywhere since v2.11.1: server `sgv` is read as
  mg/dL and mmol display adds `*_mmol` twins (mean) to the window summary
  and the deltas.

Core function in `core/report.py`: `compare_windows` (composes `summary`,
`time_in_range` and `treatment_totals` so definitions cannot drift between
the two windows).

## History export (v2.19.0+)

v2.16.0 could backfill history onto a rig and v2.17.0 could move the
profile settings, but getting the CGM / treatment *history* back out meant
repeated hand-capped `entries list` calls. Two commands complete the
backup / migration story:

- **`entries export --file F`** / **`treatments export --file F`** — pull a
  window into one file; `--file -` prints to stdout. Formats: `json` (the
  transferable envelope: `kind`, `version`, `exported_at`, `count`,
  `pages`, `truncated`, `filters`, `records`), `ndjson` and `csv` (the
  line/table shapes the bulk importers accept — the json envelope is ALSO
  accepted verbatim by `entries import` / `treatments import`, so
  export → import round-trips without an unwrap step).
- **Filters echo** into the summary and the envelope so an archive can be
  audited: `--type` (sgv/mbg/cal/etr), `--from`/`--to`, `--event-type`
  (treatments), repeatable `--find KEY=VALUE`. Records come back
  **oldest-first** regardless of the server's newest-first wire order.
- **The fetch walks backwards with a date cursor** (`find[<field>][$lt]`),
  de-duplicates by `_id` and stops on a short page — a single `count`
  request only ever reaches the newest slice of history. `--page-size`
  (default 500, max 1000) sizes the walk; `--max-records` (default 20000)
  caps it.
- **Truncation is never silent**: a capped run carries `truncated: true`
  in the payload and warns on stderr; when the cap lands exactly on a page
  boundary a one-record probe checks whether anything actually remains
  before claiming truncation. An unbounded entries export (no
  `--from`/`--to`) computes and echoes an `undated_floor` ISO bound —
  entries queries without a date filter only reach the most recent four
  days server-side, so the floor (from `--max-records`, 5-minute cadence,
  2x headroom) keeps the export honest about the window it really covered.
- **CSV round-trips**: empty cells read as absent on re-import (sparse
  sgv/mbg and carbs/insulin columns), and treatment container values that
  cannot survive a CSV cell are dropped and *named* in a
  `dropped_nonscalar_columns` cell — nothing disappears silently.
- **Read-only**: nothing on the server is touched; like `profile export`
  there is no preview step — the file IS the output. An empty window
  refuses (`nothing to export`) rather than writing an empty backup.
- An empty-window export is a hard error on purpose: a backup of nothing
  is a footgun. Check `--from`/`--to` against `entries count` /
  `treatments list` first.

Core functions in `core/export_data.py`: `fetch_all` (the paged backwards
walk with `_id` de-duplication, short-page stop and cap-probe), 
`_entry_ts`/`_tx_ts` (mixed epoch-ms / ISO timestamps), `export_entries`,
`export_treatments` (envelope assembly + filter echo + undated floor),
`to_ndjson`, `to_csv` (round-trip column models). `core/import_data.py`
gains export-envelope unwrapping in `parse_records` and empty-cell-as-absent
handling (`_present`) in the row coercion for the round-trip.

## Per-meal outcomes (v2.20.0+)

Nightscout stores carb-bearing treatments and 5-minute CGM readings but
ships no report that joins them — "what did my meals actually do?" meant
eyeballing `report logbook` event rows next to `report intraday`. The
harness could say how much insulin went in (`report tdd`) and what glucose
did overall (`report summary`), but not per-eating-event outcomes. Two
halves, one command: `report meals`.

- **`report meals [--days N] [--from/--to] [--tz Z]`** — clusters
  carb-bearing treatments into eating events and joins each with the CGM
  stream over `--window-hours` (default 3 h, 0.25–24) after the first carb.
  Per meal: `carbs_g`, `insulin_units`, `bolus_count`, `event_types`, then
  a `glucose` block: `start_mgdl` (mean of readings straddling the first
  carb), `peak_mgdl` + `peak_minutes`, `trough_mgdl`, `end_mgdl`,
  `delta_end_mgdl`, and the band split (`tir_pct`/`tbr_pct`/`tar_pct`)
  over the in-window readings. Window totals (`meal_count`,
  `meals_with_glucose`, `meals_in_progress`, `total_carbs_g`,
  `total_insulin_units`, `avg_*`) summarize the range.
- **Clustering is chained, not pairwise**: carb records within
  `--max-cluster-minutes` (default 30) of the *previous* carb record join
  the same meal, so meal → snack → top-up stays one event. The split
  "carb record + separate bolus record" pattern collapses; insulin is
  summed over every bolus-type record in the cluster span, including a
  pre-bolus (up to 15 min before the first carb) and a post-meal
  correction inside the cluster gap. `Temp Basal` and the other rate
  records are NEVER summed (`includes_basal: false`, same rule as
  `report tdd`). `--min-carbs` (default 5 g) keeps carb corrections from
  triggering phantom meals.
- **Honesty rules carried over from the other reports**:
  - No CGM reading inside a meal's outcome window → `glucose.found: false`
    and NO glucose numbers — a meal during a sensor outage is unknown, not
    a clean 100% TIR.
  - A meal whose outcome window has not fully elapsed is
    `meal_in_progress: true`; its `end_mgdl` is the latest reading seen and
    `end_basis` says so — never a quiet zero.
  - Ending BG prefers the mean of the final 15 minutes; when the CGM
    dropped out before the window closed it falls back to the last reading
    and names the substitute in `end_basis`.
  - Under half the expected 5-minute readings in a window → a `sparse CGM
    capture` warning in `warnings`; the band split is a small-n estimate
    then, and `report data-quality` is the tool to confirm it.
  - Undated carb records are counted in `warnings`, never silently dropped;
    carbs with no bolus record inside the span leave `insulin_units: null`
    (an `insulin_found: false` note) rather than inventing 0 U.
- Knobs: `--low/--high` band thresholds, `--units` mmol display (adds
  `*_mmol` twins), `--limit` caps the human table (JSON is never cut).
  Run `report data-quality` FIRST when capture looks thin — the meal
  outcomes weight the readings they were handed equally, exactly like
  every other glucose report.

Core functions in `core/meals.py`: `cluster_meals` (carb-chain grouping
with honest skip warnings), `meal_outcome` (per-meal glucose outcome),
`build_meals` (payload assembly, totals, options echo, mmol twins). Pure
computation — the CLI fetches the CGM + treatment lists and passes them in,
so every rule is unit-testable without a server.

## Pair-based variability (v2.21.0+)

MAGE, CV and the LBGI/HBGI risk indices all score the *readings*. CONGA
and MODD score the *temporal structure*: how repeatable the CGM trace is
hour-to-hour and day-to-day. One command computes both from the sgv
stream: `report variability`.

- **`report variability [--days N] [--hours H] [--tolerance-minutes M]
  [--units U]`** — `--hours` is the CONGA horizon (default 2, range 1–12);
  `--tolerance-minutes` (default 5) is the clock-time slack when matching
  a partner reading.
- **CONGA-n** (Continuous Overlapping Net Glycemic Action): every reading
  pairs with the reading closest to exactly n hours earlier (ties pick the
  later of two equidistant candidates; partners may be reused — that is
  the "continuous overlapping"). `conga.mean_mgdl` / `conga.sd_mgdl` are
  the mean and population SD of the **signed** differences. High
  CONGA-SD = the same clock hour looks different from n hours ago.
- **MODD** (Mean Of Daily Differences): `modd.mean_mgdl` is the mean of
  the **absolute** differences against the reading ~24 h earlier. High
  MODD = consecutive days disagree at the same time of day. MODD's
  horizon is fixed at 24 h; only CONGA takes `--hours`.
- **Honesty rails**: under 3 pairs a metric block is `found: false` with
  `mean_mgdl: null` and a `warnings` entry — a 2-pair SD is noise, never
  quoted. An empty window warns `no valid sgv readings`. The pair count
  is always echoed next to each metric: the first `--hours` of the
  fetched window cannot find a partner inside it, so pairs under-count
  slightly and the count lets the agent weigh the metric. `readings` is
  the number of valid sgv values; `first_reading`/`last_reading` echo the
  span actually paired over. `--days` below 2 is refused — MODD needs a
  previous day.
- mmol output (`--units mmol` or session units) adds `mean_mmol` /
  `sd_mmol` twins; server entries are always read as mg/dL regardless of
  the display scale.

Core functions in `core/variability.py`: `_typed_readings` + `_pair_differences`
(bisect-based nearest-partner pairing), `_pair_metric` (CONGA/MODD blocks with
the MIN_PAIRS rail), `build_variability` (payload assembly + warnings). Pure
computation — the CLI fetches the sgv entries and passes them in, so every
rule is unit-testable without a server.

## Bolus behavior (v2.22.0+)

`report tdd` gives per-day insulin totals and `report meals` says what a
meal did to glucose — but the bolus **doses themselves** were invisible:
how big they are, how they spread over the day, how much volume is meal
boluses vs carb-free corrections, how many are dual-wave. `report boluses`
aggregates the treatment list locally into that dosing-behavior view.

- **`report boluses [--days N] [--from YYYY-MM-DD --to YYYY-MM-DD]
  [--tz Z] [--top K]`** — fetches the treatment list for the window and
  echoes dose-set statistics, classification, distribution and extremes.
- **Dose set** — only bolus-type records with a positive `insulin` count,
  the same vocabulary `report tdd` uses (a `Temp Basal` is a rate, never
  a dose). For combo/dual-wave records the care portal stores the
  immediate part in `insulin` and the *whole* delivered amount in
  `enteredinsulin` — the whole amount wins, so a 50/50 6 U dual-wave is
  one 6 U dose here, not 3 U.
- **Payload** — `bolus_count`, `total_units`, `mean_units`,
  `median_units`, `min_units`, `max_units`, `std_units` (population SD;
  `null` under 2 doses), `days_with_bolus`, `first_bolus`/`last_bolus`;
  `with_carbs` (count, total units, total carbs, `mean_g_per_unit`),
  `corrections` (carb-free doses, `count_pct`); `by_type` (per eventType:
  count, total, mean — sorted by total); `by_time` (the four
  night/morning/afternoon/evening buckets at the `--tz` zone, with zeros
  meaning *no boluses in that slot of this window*, not missing data);
  `largest` (top `--top` doses with time, units, carbs, event type) and
  `extended` (dual-wave count/total/max duration, `found: false` when no
  record carries the evidence).
- **Honesty rails** — an empty window is `found: false` with a
  `bolus behavior is unknown, not zero` warning; undated bolus records
  are skipped *and counted* in `warnings` (a dose without a time cannot
  sit in a window or an hour bucket). No glucose and no mmol scale here:
  the numbers are insulin Units and carb grams, so there is no
  `--units` knob.
- Pairs naturally with `report tdd --include-basal` (totals incl. basal)
  and `report meals` (what those boluses did to glucose).

Core functions in `core/boluses.py`: `_extended_dose` (whole-dose
resolution + dual-wave detection), `collect_boluses` (dose set + warnings),
`build_boluses` (payload assembly). Pure computation — the CLI fetches the
treatments and passes them in, so every rule is unit-testable without a
server.

## Auth resolution order (highest precedence first)

1. CLI flags `--url`, `--api-secret`, `--token`
2. Env vars `NIGHTSCOUT_URL`, `NIGHTSCOUT_API_SECRET`, `NIGHTSCOUT_TOKEN`
3. Saved session config under `~/.cli-anything/nightscout/config.json`

`API_SECRET` is the **plaintext** secret. The CLI hashes it (SHA-1, lowercase
hex) before sending it to v1 endpoints, mirroring what the Nightscout web
client does.

Additional env-only knobs that affect transport (no CLI flag):
`NIGHTSCOUT_TIMEOUT` (per-request seconds), `NIGHTSCOUT_RETRIES` (default 2;
retries on 502/503/504 + ConnectionError/Timeout with base-4 backoff),
`NIGHTSCOUT_VERIFY_SSL` (`0` disables — use only with self-signed certs),
`NIGHTSCOUT_CA_BUNDLE` (custom CA bundle path), `NIGHTSCOUT_UNITS`
(`mg/dl` or `mmol`).

## Output

All commands support `--json`. Without `--json`, output is human-readable
(tables, status lines, brief summaries).

## Real-software dependency

E2E tests require a running Nightscout server. The harness ships
`docker-compose.test.yml` which starts a single-node MongoDB + Nightscout for
testing. Tests honor `NIGHTSCOUT_URL` + `NIGHTSCOUT_API_SECRET` env vars.

When running the agent against a production Nightscout site, **always** use a
read-only access token unless mutations are specifically required.
