# Changelog

All notable changes to `cli-anything-nightscout` are documented here.

The project versions follow semver (MAJOR.MINOR.PATCH).

## [2.22.2] — 2026-12-29

**Test-suite fix patch release. No CLI behaviour or command changes.**

- **Fixed the `report meals` E2E tests that broke the main branch's
  security-scan build (2026-12-28 run).** The shared E2E stand-in server is
  seeded once per test module, and `TestReportCompareE2E` writes its
  baseline Meal Bolus (60 g) on the fixed date 2026-07-01 while
  `TestMealsE2E` seeds its meal on the rolling date `today − 180 days`.
  Whenever a suite run lands on 2026-12-28 (and once a year around it) the
  two windows overlap, the meal report correctly finds two eating events in
  that day and `test_report_meals_clusters_and_outcomes` /
  `test_report_meals_workflow_with_data_quality` failed with
  `meal_count == 2`. The meals fixture now walks back day by day to a date
  with no carb-bearing treatment already stored before seeding, so the
  seeded split meal is always the only one in its window. No assertion was
  weakened, skipped or removed — the tests still assert the same clustering
  and outcome behaviour.
- **Version strings synced to 2.22.2** in `nightscout_cli.py` (`VERSION`),
  the export-envelope tests and the profile-export test.

## [2.22.1] — 2026-12-24

- **Code-quality / security hygiene (no user-facing behaviour change).**
  - Every `raise` inside an `except` block in `cli_anything/` now chains
    with `raise ... from exc` (ruff B904), so tracebacks keep the original
    `ValueError` / `JSONDecodeError` as `__cause__`; error messages shown
    to users are unchanged.
  - Removed two debug `print()` calls in `tests/test_full_e2e.py`
    (`report day`, `report logbook`) that logged insulin dose values to
    stdout; the assertions around them are untouched.
  - Synced the two `SKILL.md` agent docs (`skills/` and the packaged
    `cli_anything/nightscout/skills/` copy): the packaged copy was ahead —
    it had the v2.17.0 `profile export`/`profile import` row and the
    v2.18.0 `report compare` row (both verified against the code and
    `NIGHTSCOUT.md`) — so the repo-root copy was brought up to match and
    both are now byte-identical. A new test
    (`tests/test_skill_docs_sync.py`) asserts they stay identical.

## [2.22.0] — 2026-12-20

- **New command: `report boluses` — the bolus dose-set behavior report.**
  The harness could already answer *how much* insulin went in per day
  (`report tdd`) and *what a meal did to glucose* (`report meals`), but the
  bolus **doses themselves** were invisible: how big they are, how they
  spread across the day, how much of the volume is meal boluses versus
  carb-free corrections, and how many are dual-wave. `report boluses`
  aggregates the treatment list locally into that dosing-behavior view,
  in the same house style as `meals` / `variability`:
  - **Dose set** — only bolus-type records with a positive `insulin`
    enter the dose set, the exact vocabulary `report tdd` uses (a
    `Temp Basal` is a rate, never a dose — the two reports can never
    disagree about what a dose is). For combo/dual-wave records the
    care portal stores the immediate part in `insulin` and the whole
    delivered amount in `enteredinsulin`; the whole amount wins, so a
    50/50 6 U dual-wave is one 6 U dose, not 3 U.
  - **Payload** — stats (`bolus_count`, `total_units`, `mean/median/min/
    max/std_units`, `days_with_bolus`, `first_bolus`/`last_bolus`);
    classification (`with_carbs` count/units/grams/`mean_g_per_unit` vs
    `corrections` + `count_pct`); `by_type` per eventType sorted by
    dose volume; `by_time` across the night/morning/afternoon/evening
    buckets at the `--tz` zone; `largest` (top `--top`, default 5) and
    `extended` for dual-wave doses (count/total/`max_minutes`,
    `found: false` when no record carries the evidence).
  - **Honesty rails** (same as meals/variability): an empty window is
    `found: false` with a "bolus behavior is unknown, not zero" warning,
    never zero doses; undated bolus records are skipped *and counted* in
    `warnings` — a dose without a time cannot sit in a window or an hour
    bucket. No glucose and no mmol scale involved, so there is no
    `--units` knob: the numbers are insulin Units and carb grams.
- Core additions in `core/boluses.py`: `_extended_dose` (whole-dose
  resolution + dual-wave detection), `collect_boluses` (dose set +
  skipped-undated warnings), `build_boluses` (payload assembly, options
  echo, warnings). Pure computation — the CLI fetches the treatments and
  passes them in, so every rule is unit-testable without a server.
- Version literals updated to 2.22.0 (CLI `VERSION` and the
  export-envelope version assertions in the tests).
- Tests: **21 unit tests** (`TestBolusesCore`: dose-set statistics,
  bolus-type vocabulary vs temp-basal rates, zero/garbage insulin,
  undated-record warnings, empty-window honesty, non-dict rows,
  epoch-ms/datetime date parsing, meal-vs-correction split and g/U,
  by-type totals, tz-aware time buckets, largest-N with carb echo, whole
  dual-wave dose via `enteredinsulin`, no-extended-block, range
  validation, window echo; `TestBolusesCommand`: JSON shape, human
  rendering, empty-window `found: false`, `--days`/`--top` validation,
  `--from`/`--to` window forwarding, fetch limit) and **4 E2E tests**
  (`TestBolusesE2E`: seeded meal/correction/combo treatments with a
  shared-server tolerance, human output, the SOP pairing
  `report tdd` → `report boluses`, and `--days 0` validation). Docs:
  package README "Bolus behavior" section + `report` table row,
  NIGHTSCOUT.md SOP "Bolus behavior (v2.22.0+)" section + report row.

## [2.21.0] — 2026-12-11

- **New command: `report variability` — the pair-based glycemic variability
  metrics CONGA and MODD.** The harness already scores the *readings*
  (`summary` CV, `report mage`, `report risk` LBGI/HBGI) but had no metric
  that scores the *temporal structure*: how repeatable the trace is
  hour-to-hour and day-to-day. `report variability` adds both standard
  pair metrics, computed locally from the sgv stream exactly like the
  other reports:
  - **CONGA-n** (Continuous Overlapping Net Glycemic Action) — each
    reading pairs with the reading closest to n hours earlier (default
    `--hours 2`, range 1–12; `--tolerance-minutes` slack, default 5;
    ties pick the later of two equidistant candidates; partner reuse is
    the "continuous overlapping" in the name). Returns the mean and SD
    of the **signed** differences. High CONGA-SD = the same clock hour
    looks different from n hours ago.
  - **MODD** (Mean Of Daily Differences) — the mean of the **absolute**
    differences against the reading ~24 h earlier. High MODD =
    consecutive days disagree at the same time of day. Never a signed
    mean; never confused with CONGA.
  - **Honesty rails** (same house style as mage/meals): under 3 pairs a
    metric is `found: false` with `mean_mgdl: null` and a warning — a
    2-pair SD is noise, never quoted as a number. An empty window warns
    `no valid sgv readings` instead of reporting zero variability. The
    pair count is always echoed next to each metric because the first
    `--hours` of the fetched window cannot find a partner inside it.
    `--days` below 2 is refused (MODD needs a previous day).
  - Full knob set: `--days`, `--hours`, `--tolerance-minutes`, `--units`
    (mmol output adds `mean_mmol`/`sd_mmol` twins; server entries are
    always read as mg/dL — the display scale never ×18s the input),
    `--json` human/agent output split like every other report.
- Core additions in `core/variability.py`: `_pair_differences`
  (bisect-based nearest-partner pairing), `_pair_metric`
  (CONGA/MODD blocks with the MIN_PAIRS rail), `build_variability`
  (payload assembly, options echo, warnings). Pure computation — the CLI
  fetches the sgv entries and passes them in, so every rule is
  unit-testable without a server.
- Version literals pinned to 2.21.0 (CLI `VERSION`, export-envelope
  version assertions in tests).
- Tests: **22 unit tests** (`TestVariabilityCore`: exact-pair mean/SD
  math, signed-vs-absolute difference semantics, CONGA horizon
  selection, tolerance in/out, nearest-partner determinism, epoch-ms vs
  dateString parsing, empty/invalid-entry honesty, mmol twins,
  range validation, pair-count warnings; `TestVariabilityCommand`: JSON
  shape, human rendering, empty-window `found: false`, `--days`/`--hours`
  validation, mmol flag) and **4 E2E tests** (`TestVariabilityE2E`: two
  seeded days of 5-min CGM with CONGA/MODD pair counts, human output,
  the SOP-recommended `report data-quality` → variability workflow, and
  short-window behaviour). Docs: README `report` table row +
  "Pair-based variability" section, NIGHTSCOUT.md SOP section,
  SKILL.md report row + recipe row.

## [2.20.0] — 2026-12-03

- **New command: `report meals` — the per-meal post-prandial outcome report.**
  The harness could already answer *how much* insulin went in (`report tdd`)
  and *what glucose did overall* (`report summary` / `report tir`), but the
  one question a meal actually asks — "this 45 g dinner: what did it do?" —
  meant eyeballing `report logbook` event rows next to `report intraday`.
  Nightscout stores carb-bearing treatments and 5-minute CGM readings; it
  ships no report that joins them. `report meals` joins them:
  - **Clustering** — carb-bearing treatments within `--max-cluster-minutes`
    (default 30, *chained*, so meal → snack → top-up stays one event) are a
    single eating event: the split carb-record + separate-bolus-record
    pattern collapses together. Bolus insulin is summed over every
    bolus-type record inside the cluster span, including a pre-bolus (up to
    15 min before the first carb) and a post-meal correction inside the
    cluster gap. A `Temp Basal` is a *rate*, never a dose — the same rule
    `report tdd` enforces — and is never counted (`includes_basal: false`
    in the totals).
  - **Outcome per meal** over `--window-hours` (default 3 h, 0.25–24) after
    the first carb: starting BG (mean of the ± lookback readings straddling
    the first carb — one-sided windows miss the pre-meal anchor), peak +
    minutes-to-peak, trough, ending BG (mean of the final 15 min, or the
    honest substitute with an `end_basis` note), end-vs-start delta, and the
    TIR/TBR/TAR band split over the in-window readings.
  - **Honesty rails**: a meal with no CGM reading in its outcome window has
    `glucose.found: false` and NO glucose numbers — a meal during a sensor
    outage is unknown, not a clean 100% TIR. A meal whose window has not
    fully elapsed is `meal_in_progress: true` and its "end" is the latest
    reading seen, labelled as such. Sparse capture (under half the expected
    5-minute readings) warns instead of quoting small-n percentages
    confidently; undated carb records are counted and surfaced in
    `warnings`, never silently dropped; carbs with no bolus record leave
    `insulin_units: null` (with a warning) rather than inventing 0 U.
  - **Window totals** average only the meals that actually have outcomes
    and say how many did not (`meals_with_glucose`, `meals_in_progress`).
  - All the usual report knobs: `--days`/`--from`/`--to`/`--tz`,
    `--low/--high` band thresholds, `--units` (mmol output adds `*_mmol`
    twins at the standard divisor), `--min-carbs` (records below 5 g are
    not meals by default), `--limit` for the human table (JSON is never
    cut). Run `report data-quality` first when capture looks thin.
- Core additions in `core/meals.py`: `cluster_meals` (carb-chain grouping +
  honest skip/absence warnings), `meal_outcome` (per-meal glucose outcome),
  `build_meals` (payload assembly with totals, options echo and mmol
  twins). Pure computation — the CLI fetches and passes the CGM +
  treatment lists in, so every rule is unit-testable without a server.
- Version literals bumped to 2.20.0 (CLI `VERSION`, export-envelope
  version pins in tests).
- Tests: **24 unit tests** (`TestMealsCore`: split-record joining, temp-basal
  exclusion, chain vs new-meal gap, min-carbs filter, undated records,
  carbs-without-bolus honesty, per-meal outcome numbers, no-CGM
  `found: false`, in-progress end basis, sparse-capture warning,
  payload shape, mmol twins; `TestMealsCommand`: JSON shape + fetcher
  window bounds, human table, empty-window `found: false`, option
  validation, mmol flag) plus **4 E2E tests** (`TestMealsE2E`: cluster +
  outcome over seeded split-record meal, human table, the data-quality →
  meals workflow, empty window).

## [2.19.0] — 2026-11-22

- **New commands: `entries export` and `treatments export`** — the two
  halves the backup/migration story was missing. v2.16.0 added bulk
  *import* (`entries import` / `treatments import`) and v2.17.0 added the
  profile `export`/`import` pair, but a rig's CGM and treatment **history**
  had no way out except repeated hand-capped `entries list` calls. One
  command now pulls a whole window into a file the importers accept
  verbatim (`--file F`, or `-` for stdout; `--format json|ndjson|csv`):
  - **Paged backwards walk, not a capped single request.** Nightscout's v1
    list endpoints return the newest records first, so one `count` request
    only ever reaches the newest slice. The fetcher advances a
    `find[<field>][$lt]` date cursor page by page (`--page-size`, default
    500, max 1000), de-duplicates by `_id` so page boundaries that overlap
    cannot double the export, stops on a short page, and returns records
    **oldest-first** regardless of wire order.
  - **JSON envelope** (same style as `profile export`: `kind`, `version`,
    `exported_at`, `count`, `pages`, `truncated`, `filters`, `records`) is
    accepted verbatim by `entries import` / `treatments import` — export →
    import round-trips onto another rig with no unwrap step. `ndjson` /
    `csv` are the line/table shapes the importers already take.
  - **Honest truncation.** `--max-records` (default 20000) caps a run;
    hitting the cap sets `truncated: true` in the payload and warns on
    stderr. When the cap lands exactly on a page boundary a one-record
    probe checks whether anything actually remains first, so a cap that
    happens to fit the store exactly is not a false alarm. An unbounded
    entries export (no `--from`/`--to`) computes and echoes an
    `undated_floor` — entries queries without a date bound only reach the
    most recent four days server-side, so the floor (derived from
    `--max-records` at 5-minute cadence, 2x headroom) keeps the export
    honest about the window it really covered.
  - **Filter echo** (`--type`, `--from`/`--to`, `--event-type`, repeatable
    `--find KEY=VALUE`) rides along in the summary and the envelope, so a
    migrated archive can be audited. Sparse CSV treatment rows round-trip:
    empty cells read as absent on re-import, and container values that
    cannot survive a CSV cell are dropped and *named* in a
    `dropped_nonscalar_columns` cell — nothing disappears silently.
  - **Read-only**, like `profile export`: no preview step (the file IS the
    output), no `--apply`, network-safe under `--dry-run` by
    construction. An empty window refuses with `nothing to export` — a
    backup of nothing is a footgun.
- Core additions in `core/export_data.py`: `fetch_all` (paged backwards
  walk with `_id` de-duplication, short-page stop, boundary probe),
  `export_entries` / `export_treatments` (envelope assembly, filter echo,
  undated floor), `to_ndjson` / `to_csv` (round-trip serializers).
  `core/import_data.py` gains export-envelope unwrapping in `parse_records`
  and empty-cell-as-absent handling (`_present`) in row coercion so CSV
  round-trips validate.
- Tests: **21 unit tests** (`TestExportData`: cursor walk and
  oldest-first ordering, ignored-cursor de-duplication, mid-page and
  boundary cap semantics with the probe, short-page stop, argument
  validation, envelope shape + undated floor presence/absence, event-type
  filtering, ndjson/csv round-trips through the importers, envelope
  unwrapping incl. profile-envelope pass-through) and **9 E2E tests**
  (`TestHistoryExportE2E` against the stand-in: envelope + summary with a
  real multi-page walk, json/csv/ndjson re-import round-trips, loud
  truncation, empty-window refusal, event-type filtering, human output,
  and the export → import `--apply` → re-export migration workflow).
- Docs: SOP (`NIGHTSCOUT.md`) gains a "History export (v2.19.0+)" section
  and the `entries`/`treatments` command rows gain `export`; README gains a
  "History export (v2.19.0+)" usage section; TEST.md records the pass.

## [2.18.0] — 2026-11-14

- **New command: `report compare`** — the two-window therapy-decision report
  the single-window reports could not answer. `report summary`, `report tir`
  and `report daily` each describe ONE window; "did the profile switch lower
  my TIR?", "is the new sensor reading high?", "did the diet experiment calm
  the evenings?" are *comparative* questions, and until now an agent had to
  run two commands and diff the JSON by hand — inviting threshold and window
  mismatches. `report compare` fetches a **baseline** window and a **current**
  window with the SAME metrics and emits their deltas in one payload (also
  on stdout in human mode as a metric table):
  - **Metrics per window**: mean, stdev, min, max, CV%, GMI and the
    TIR/TBR/TAR band split, plus bolus insulin (`insulin_units`) and carb
    totals from treatment records. **`deltas` is `current − baseline`** for
    every field — percentage points for the band split, absolute + relative %
    for the mean — plus insulin/carb deltas when treatments were fetched.
  - **Windows**: default split is `--days N` (N=7) ending today *today in the
    `--tz` zone* with the N days before it as baseline; explicit
    `--baseline-from/--baseline-to --current-from/--current-to` compare any
    two windows (all four flags or none — a half-specified pair refuses so
    two differently-shaped windows can never be silently mismatched). The
    windows are echoed in the payload under `windows` so the caller sees
    exactly what was compared.
  - **One band, two windows**: the 70/180 mg/dL consensus pair (or
    `--low/--high`) is resolved ONCE and applied to both windows — the
    deltas are always apples-to-apples.
  - **Honesty rails**: a window with no valid readings is `found: false` on
    its side and every `deltas.` field it feeds is `null`, never a misleading
    0; mbg entries are excluded so `count` and `total_readings` agree; a
    `Temp Basal` counts as a rate, not a dose (`includes_basal: false`, the
    same rule as `report tdd`); a fetch that hits the sgv cap warns on
    stderr that the deltas may compare truncated data.
  - **Unit consistency** as everywhere since v2.11.1: server `sgv` is always
    read as mg/dL and mmol display adds `*_mmol` twins to the window
    summaries and the deltas.
- Core addition in `core/report.py`: `compare_windows` — composes the
  existing `summary`, `time_in_range` and `treatment_totals` primitives so
  the two windows can never be computed with drifting definitions; ships
  with sgv-only filtering (count == total_readings) and `_delta` null-on-missing
  semantics.
- Tests: **12 unit tests** (`TestCompareWindows`: delta arithmetic incl.
  relative mean-% change, percentage-point band deltas, `found: false` /
  null-delta honesty for empty windows, shared thresholds, mmol twins,
  treatment totals with Temp-Basal exclusion, label carry-through) and
  **5 E2E tests** (`TestReportCompareE2E` against the stand-in: deterministic
  two-window seeding with asserted deltas and echoed windows, human table
  output, empty-baseline honesty, half-specified explicit window refusal,
  and a default `--days 1` split workflow).
- Docs: SOP (`NIGHTSCOUT.md`) gains a "Window comparison (v2.18.0+)" section
  and the `report` command-group row; package README gains a usage section;
  agent skill docs (`SKILL.md`) gain a "Did the change help?" row. Fixed the
  stale `nightscout_cli.VERSION` literal (still 2.17.0 while the package
  ships 2.18.0) and the two test literals that pinned the old export
  envelope version.

## [2.17.0] — 2026-11-07

- **New commands: `profile export` + `profile import`** — the basal-profile
  leg of the rig-migration story the v2.16.0 bulk backfill completed for
  history. A profile record is the one thing on a Nightscout rig that cannot
  be re-typed from memory: a wrapper naming a `defaultProfile` plus a
  `store` map of named profiles, each holding `basal` / `carbratio` / `sens`
  / target slot lists. Until now the harness could only fetch parts of it
  (`profile active`, `profile get-named`) or write a full record by hand
  through `profile create --body-json` — there was no way to back the store
  up or move it to another rig in one step. What the commands do:
  - **`profile export --file F`** (read-only) dumps *every* profile record
    into one JSON envelope (`kind`, `version`, `exported_at`, `count`,
    `records`), accepted verbatim by `profile import` — the round-trip is
    the migration path. `--file -` prints the envelope to stdout; an empty
    server refuses with a clear error (a backup of nothing is a footgun).
  - **`profile import --file F`** (bulk mutation, append-only) accepts the
    export envelope, a bare JSON array, a single record object, or NDJSON
    (`--format auto` detects the shape; CSV is refused with a pointer at
    `profile export` — profile rows are full records, not flat rows).
  - **Preview is the default**: records are parsed and validated,
    `dry_run: true` + `rows_preview` (default name, named profiles,
    `startDate`) + the chunk count are emitted, and nothing is sent.
    `--apply` commits; global `--dry-run` stays network-safe on top of
    `--apply`, exactly like the v2.16.0 imports.
  - **Per-record validation refuses anything that would be stored as a
    profile no plugin can use** (errors carry the record index): missing
    `defaultProfile` (the record would name no active profile), a
    `defaultProfile` that is not a `store` key, an empty/non-object
    `store`, a named profile without a *usable* `basal` schedule (non-empty
    list of slots, each with a numeric `value`/`rate` ≥ 0 and a
    `time`/`timeAsSeconds` anchor — the server stores a basal-less profile
    happily and every basal/IOB consumer then reads zero), and unexpected
    object-valued top-level fields (almost certainly the wrong payload
    pointed at the import). `_id` is stripped on import (append-only;
    carrying a source-rig id invites clobbering), a missing `startDate` is
    stamped with import time, unknown scalar extras pass through, and
    `--entered-by` stamps records that do not carry one.
  - **Chunked array posts** to `POST /profile.json` with `--chunk-size`
    (default 100); per-chunk results are always reported (`ok`, `error`).
  - **Append-only, no de-duplication**: re-importing the same file
    duplicate-stamps profile history (the newest record by `startDate`
    wins in Profile Switch resolution) — run it once, and the command docs
    say so.
  - **No stand-in changes needed**: the E2E tests reuse the existing
    `POST /api/v1/profile.json` array surface, so they pass against both
    the in-process stand-in and a live server.
- Core additions in `core/profile.py`: `export_records` (envelope dump),
  `coerce_profile_record` (per-record validation + wire-shape
  normalisation), `import_records` (chunked array posts), plus the
  `_check_basal_slots` schedule rule.
- Tests: **30 unit tests** (`TestProfileExport`, `TestCoerceProfileRecord`,
  `TestProfileImportUploads`, `TestProfileImportCommands` — CliRunner wiring
  incl. preview-posts-nothing, envelope round-trip, skip-invalid, global
  `--dry-run` network safety) and **5 E2E tests** (`TestProfileTransferE2E`:
  export of the seeded profile, preview posts nothing vs `profile list`
  before/after, export→import→`profile list` round-trip, refusal of a
  basal-less record, and an import → `profile get-named` /
  `profile setting-at` / `profile basal-total` read-back workflow).
- Docs: SOP (`NIGHTSCOUT.md`) gains a "Profile store export & import
  (v2.17.0+)" section and an updated `profile` command-group row; package
  README gains a usage section; agent skill docs (`SKILL.md`) gain a
  migration row. Fixed the stale `nightscout_cli.VERSION` literal (still
  2.16.0 while the package shipped 2.17.0).

## [2.16.0] — 2026-10-29

- **New commands: `entries import` + `treatments import`** — bulk backfill
  through the array upload form the Nightscout v1 API already supports
  (`POST /entries.json` / `POST /treatments.json` with a JSON **array** —
  exactly what every uploader and migration tool uses). Until now the
  harness could only post one record per invocation (`entries add` demands
  a `--sgv` flag; `treatments add` posts a single event), so backfilling a
  rig-to-rig migration or a care-event backlog meant one CLI call per
  record. What the commands do:
  - **Formats**: `--format auto` (default) detects a JSON array, NDJSON
    (one object per line) or CSV (header required, numeric strings
    coerced); `-` reads stdin; `--device` / `--entered-by` stamp rows that
    do not carry one.
  - **Preview is the default**: rows are parsed and validated,
    `dry_run: true` + `rows_preview` + the chunk count are emitted, and
    nothing is sent. `--apply` commits; global `--dry-run` stays
    network-safe on top of `--apply`.
  - **Chunked array posts**: `--chunk-size` (default 100, max 2000) rows
    per request; per-chunk results are always reported (`ok`, `error`) —
    a failed chunk is visible and later chunks still run, so a backfill
    never fails silently halfway through.
  - **Per-row validation refuses anything that would be stored broken**
    (errors carry the row index): no date (a backfill row without one
    would be filed at *import* time), unknown `direction`, non-positive
    glucose, `cal`/`etr` entry types (a malformed `cal` record shifts
    every raw-BG reading), treatments without `eventType` (stored but read
    by no plugin) or without a timestamp, `glucoseType` outside
    `Finger`/`Sensor`/`Manual`, non-scalar extra fields. Timestamps accept
    epoch-ms, epoch-s, numeric strings and ISO 8601 (naive taken as UTC).
    Unrecognized treatment event types are sent but warned, like
    `treatments add`.
  - **All-or-nothing by default**: one invalid row refuses the whole file
    and the JSON payload lists every bad row; `--skip-invalid` uploads the
    valid rows and reports the skipped ones with their errors.
  - **Append-only**: the server does not de-duplicate, so re-importing the
    same file duplicates the records — the command docs say to check with
    `entries count` / `treatments list --find` afterwards, and the E2E
    workflow verifies an imported `Site Change` through `report ages`.
- Core additions in `core/import_data.py`: `parse_records` (JSON/NDJSON/CSV
  parsing with auto-detection), `coerce_entry_row` / `coerce_treatment_row`
  (per-row validation + wire-shape normalisation), `import_entries` /
  `import_treatments` (chunked array posts), `parse_date_to_ms` (the
  timestamp coercion rule).
- Tests: 57 unit tests (`TestParseRecords`, `TestParseDateToMs`,
  `TestCoerceEntryRow`, `TestCoerceTreatmentRow`, `TestImportUploads`,
  `TestBulkImportCommands`) and 6 E2E tests (`TestBulkImportE2E`,
  including a preview-posts-nothing check, a refuse-then-`--skip-invalid`
  lifecycle, a global `--dry-run` network-safety check, and a
  import → `treatments list` → `report ages` workflow).
- Docs: SOP (`NIGHTSCOUT.md`) gains a "Bulk backfill import (v2.16.0+)"
  section and the `entries`/`treatments` table rows; package README gains a
  usage section; agent skill docs (`SKILL.md`) gain a backfill row.
- Fixed the stale module version literal (`nightscout_cli.VERSION` said
  2.15.0 while the package ships 2.16.0).

## [2.15.0] — 2026-10-22

- **New command: `sensors revoke-last-change`** — the undo move for a
  double-fired bridge automation: deletes the most recent
  `Sensor Stop` + `Sensor Start` treatment pair from `enteredBy` values
  starting with `--entered-by-prefix` (default `ha-bridge`). Nightscout
  keeps no deletion history, so a bogus pair can only be removed while
  its provenance is still identifiable — until now the only tool was the
  standalone `scripts/revoke_last_sensor_change.py`, which agents cannot
  reach through the harness. The safety rails are identical:
  - only `enteredBy`-prefixed events are candidates — **manually-entered
    sensor events are never eligible**;
  - Stop and Start must be within `--max-pair-gap` minutes (default 30),
    else they are not a pair (`found: false`, `status: "unpaired"`);
  - the pair must be younger than `--max-age-hours` (default 24), else
    `status: "too_stale"` and the command points at manual deletion;
  - the JSON plan carries the scan window (`window_from`/`window_to`,
    `scanned`) so the caller sees exactly what was searched;
  - global `--dry-run` is network-safe (emits the request description,
    sends nothing) and scripted use requires `--yes` — without a TTY and
    without `--yes` it aborts, like every destructive verb in the harness.
- Core additions in `core/sensors.py`: `find_last_habridge_pair` (pure
  pair decision logic over already-fetched treatments),
  `plan_revoke_last_change` (read-only fetch + decision),
  `execute_revoke` (the deletes, with per-record `revoked[]`/`failed[]`
  reporting — a partially-deleted pair is visible, never silent), and
  `revoke_last_sensor_change` (dry-run-aware wrapper).
- Tests: 21 unit tests (`TestFindLastHabridgePair`,
  `TestPlanAndExecuteRevoke`, `TestSensorsRevokeLastChangeCommand`) and
  7 E2E tests (`TestSensorsRevokeLastChangeE2E`, including a dry-run
  no-delete check, a refusal on no-matching-events, an abort without
  `--yes`, and a seed → revoke → revoke-again lifecycle).
- Docs: SOP (`NIGHTSCOUT.md`) gains a "Sensor-change undo (v2.15.0+)"
  section and the `sensors` table rows are updated; package README gains
  usage examples.
- Fixed the stale module version literal (`nightscout_cli.VERSION` said
  2.14.0 while the package ships 2.15.0).

## [2.14.0] — 2026-10-15

- **New command: `report intraday`** — the web UI's **Intradays / day-to-day**
  view as a CLI command. `report agp` collapses every day of the window into
  ONE hourly profile and `report daily` collapses every day into ONE row of
  totals, so the day dimension and the hour dimension never appear at the
  same time: "every day around 15:00 I blow through 250" is invisible to
  both. `report intraday` keeps them apart — **one row per day, one cell
  per hour that has readings**, each cell carrying `count`, `mean_mgdl`
  (+ `mean_mmol`) and the band split (`tir_pct`, `in_range_count`,
  `below_count`, `above_count`), each day row a self-contained day summary
  (`mean/min/max_mgdl`, `tir_pct`/`below_pct`/`above_pct`) so the grid can
  stand alone.
  - Composed of the existing primitives so definitions cannot drift: the
    day rows are byte-identical to `report daily` given the same window and
    timezone (the E2E workflow test checks date/count/mean/min/max/TIR
    agreement), the band split uses the same 70/180 mg/dL consensus pair as
    `report tir`, and it reuses the same entries fetch as AGP.
  - Honesty rails carried over from `report distribution`: a window with no
    valid readings is `found: false` with an empty `days` list, never a
    zero grid; cells only cover *observed* hours — a missing hour is
    genuinely missing data, never a fabricated 0; non-sgv, undated and
    `sgv: null` entries are filtered the same way the other reports filter.
  - `--days N` (default 7) sizes the window ending now; explicit
    `--from/--to` overrides it. `--tz` moves BOTH the day boundary and the
    hour bucket (default: local tz) — a 23:30 UTC reading is the same
    day/hour it belongs to, not UTC's. `--low/--high` override the 70/180
    pair for the cell and day band splits. Unit consistency as elsewhere
    since v2.11.1: server `sgv` is always read as mg/dL, and mmol display
    adds `*_mmol` twins (day mean/min/max and cell means) alongside.
- Fixed the stale module version literal (`nightscout_cli.VERSION` said
  2.13.0 while the package ships 2.14.0).

## [2.13.0] — 2026-10-08

- **New command: `report distribution`** — the window-wide glucose
  distribution: percentiles plus a fixed-edge histogram. `report tir`
  collapses a window into three band percentages and `report agp` splits
  the percentiles by hour of day, but neither answers "what is the SHAPE
  of my glucose over the whole window?" — `report distribution` gives the
  global p1–p99 (linear-interpolated over every valid sgv reading), the
  p75–p25 IQR, and a histogram over fixed mg/dL edges (`--bin-width`,
  default 40, floor 0, ceiling 400 with an open-ended top bin) so two
  windows, weeks or sensors are directly comparable bytewise.
  - Composed of the existing primitives so definitions cannot drift:
    mean/stdev/CV/GMI come from the same code as `report summary`, and
    the band split rides along under `ranges` — byte-identical to
    `report tir` given the same `--low/--high` thresholds over the same
    window (`report distribution --from/--to` + `report tir --from/--to`
    must agree, and the E2E workflow test checks exactly that).
  - Honesty rails: a window with no valid readings is `found: false` with
    empty `bins`/`percentiles`, never an all-zero distribution; a single
    reading is its own every-percentile, never a fabricated 0.
  - `--days N` (default 14) sizes the window ending now; explicit
    `--from/--to` overrides it. `--low/--high` override the 70/180 mg/dL
    consensus pair. Unit consistency as elsewhere since v2.11.1: `units`
    is display only — server `sgv` is always read as mg/dL, and mmol
    display adds `*_mmol` twins (percentiles, IQR, bin edges) alongside.
- Fixed the stale module version literal (`nightscout_cli.VERSION` said
  2.12.0 while the package ships 2.13.0).

## [2.12.0] — 2026-10-01

- **New command: `report logbook`** — the web UI's **Reports ▸ Logbook**
  as a CLI command. `report day` answers "what happened on <date>?" for a
  single date; `report logbook` answers "show me the last N days day by
  day, with every bolus, temp and note" in one call. For an inclusive date
  range (day boundary = `--tz`) it returns one block per day — glucose
  summary, the consensus band split with the level-2 extremes (<54 / >250
  mg/dL), distinct hypo events, bolus-only insulin/carbs — **plus
  `events`**: the day's ordered treatment log, one compact row per
  treatment (`time`, `event_type`, `insulin`, `carbs_g`, `bg_mgdl`,
  `duration_minutes`, `rate`, `note`). A window block adds the band split
  computed over the whole range and the insulin/carb totals and averages,
  so the per-day rows still answer the "so what?".
  - Honesty rails carried over from `report day`: a dataless day is
    `found: false` with an empty `events` list, never a zero day; an
    unfinished day is `day_in_progress: true`; CGM data without treatments
    (and vice versa) warns at both the day and the window level; event
    fields the server did not send are omitted, never zeroed.
  - `--days N` (default 3) sizes the window ending at `--to` or today in
    the `--tz` zone; an explicit `--from/--to` overrides it. `--low/--high`
    override the 70/180 mg/dL threshold pair for both the band split and
    the hypo detection; `--limit` caps the event table printed in human
    mode only — `--json` output is never cut.
  - Unit consistency: `units` is a display choice only — server `sgv` is
    always treated as mg/dL (the v2.11.1 mmol lesson applied here too);
    mmol display adds `*_mmol` fields alongside.
- Fixed a stale module version literal (`nightscout_cli.VERSION` said
  2.11.0 while the package shipped 2.12.0).

## [2.11.1] — 2026-09-25

Four fixes found running a 90-day clinic report against a Medtronic 780G /
CareLink Nightscout. Every one of them produced a confident wrong answer
rather than an error.

- **`report tir|summary|gmi|daily` in mmol mode read mg/dL as mmol/L.**
  Nightscout stores `sgv` in mg/dL even on a mmol-display server, and these
  four (unlike `mage`, `agp`, `by-weekday`) didn't pass `input_units="mg/dl"`,
  so with `NIGHTSCOUT_UNITS=mmol` a 7.6 mmol/L mean became 137.6 mmol/L,
  every reading was "above range", and GMI came out at 62%.
- **`entries latest --count N` (and every `--count` report) stopped at 4
  days.** Nightscout applies a default 4-day window to undated entries
  queries, so `count=25920` (90 days) silently returned ~1115 readings.
  Counts above 1000 now send an explicit date floor (2x headroom for gaps);
  small counts stay undated so `--count 1` still finds the last reading
  after a long outage.
- **`report tdd` / `report day` ignored CareLink's `Meal` doses.** The HA
  Carelink uploader records each meal dose as `eventType: "Meal"` with
  `insulin` set; it was not in the bolus set, dropping ~70% of a 780G's
  bolus insulin (2.6 U/day reported vs 8.8 U/day real).
- **Care Portal dry runs showed `created_at` and `enteredBy`.** They were
  sent but not previewed, so a dry run could not catch a mistyped backfill
  timestamp; an omitted one now previews as `(now, at send time)`.

## [2.11.0] — 2026-09-23

- **New command: `report day`** — the one-day clinical snapshot. Answering
  "what happened on <date>?" previously required chaining five commands
  (`report summary`, `report tir`, `report hypos`, `report tdd`,
  `treatments list`); `report day [--date YYYY-MM-DD] [--tz Z] [--units U]
  [--include-basal [--profile NAME]]` composes them into a single call for
  one calendar day (day boundary from `--tz`): glucose summary
  (count/mean/stdev/CV/GMI/min/max + first and last reading), the consensus
  band split plus the level-2 extremes (`below_54_count`, `above_250_count`),
  distinct ≥15-min hypo events, bolus-only insulin + carb totals, the day's
  `events_by_type` treatment mix, and the care-portal events
  (site/sensor/insulin/pump changes) with timestamps. `--include-basal` adds
  the reconstructed scheduled-vs-delivered basal block for the day.
- New core module `core/day_report.py` (`day_window()` +
  `day_report()`) composing the existing, independently tested analytics
  blocks; honesty rails carried over from the rest of the harness: a date
  with no data is `found: false` (never a zero-everything day), an unfinished
  day is `day_in_progress: true` with a partial-day warning, readings without
  treatments (or the reverse) warn instead of implying zeros, and with no
  usable readings the level-2 extreme counts are `null`, not 0.
- Tests: 23 unit tests in `test_core.py` (`TestDayWindow` + `TestDayReport`
  core math + `TestReportDayCommand` CliRunner wiring) and 5 E2E tests in
  `test_full_e2e.py::TestRefineCLISubprocess` (empty-date `found: false`,
  composed bolus totals, human output, invalid-date rejection,
  `--include-basal`). Docs: package README, NIGHTSCOUT.md, TEST.md, both
  SKILL.md files.
- `cli-anything-nightscout --version` now reports `2.11.0`.

## [2.10.1] — 2026-09-16

- **Fix: CodeQL Analyze failing on main.** The `codeql.yml` workflow now sets
  `CODEQL_ACTION_OVERLAY_ANALYSIS: "false"`. Improved incremental (overlay)
  analysis kept failing mid-run with disk-space exhaustion on the hosted runner
  ("This job attempted to run with improved incremental analysis but it did not
  complete successfully"), which failed the whole `CodeQL Analyze` job. Disabling
  the overlay feature makes CodeQL run the supported classic analysis mode that
  fits the runner's disk budget. No code or tests were affected — this release
  only syncs the packaged CLI version (`cli-anything-nightscout --version` now
  reports `2.10.1`) and repairs the security-analysis pipeline.

## [2.10.0] — 2026-09-10

- **New command: `sensors data`** — per-sensor-session glucose segments.
  Slices the CGM entries in a window by sensor session (the windows between
  `Sensor Start` / `Sensor Change` treatments that `sensors sessions`
  detects) and reports each segment's reading count, first/last reading,
  covered span, min/max/mean (mg/dL), the standard CGM distribution bands
  (< 54 / 54-69 / 70-180 / 181-250 / > 250) and the in-range percentage.
  Readings older than the first detected marker land in segment `0`
  (`session_start: null`); the newest session is `ongoing: true`. Options:
  `--days N` (default 30), `--from/--to` ISO overrides, `--min-readings N`
  (default 1, hides thin segments), `--json`. Empty sessions are listed with
  `readings: 0` and `null` statistics rather than dropped.
- New core function `sensors.session_segments()` built on the previously
  CLI-unexposed `sensors.split_entries_by_session()`; band thresholds
  overridable via the `bands` parameter.
- Tests: 14 unit tests in `test_core.py` (`TestSessionSegments` core math +
  `TestSensorsDataCommand` CliRunner wiring) + 3 E2E tests in
  `test_full_e2e.py::TestRefineCLISubprocess` (JSON shape, human output,
  `--min-readings` filtering). Docs: README, NIGHTSCOUT.md, TEST.md, both
  SKILL.md files.

## [2.9.0] — 2026-09-06

- Updated `cli_anything/nightscout/core/devicestatus.py`, `cli_anything/nightscout/core/entries.py`, `cli_anything/nightscout/core/treatments.py`, `cli_anything/nightscout/nightscout_cli.py`, `tests/test_core.py`, `tests/test_full_e2e.py`. (6 files changed, 442 insertions(+), 6 deletions(-))

## [2.8.0] — 2026-09-06

- Updated `tests/test.md`. (2 files changed, 59 insertions(+))

## [2.7.0] — 2026-09-06

- Updated `tests/test.md`. (2 files changed, 57 insertions(+))

## [Unreleased]

### Tests — human-rendering refine pass (2026-09-06)

No behavior change; coverage pass only. 41 new tests in
`tests/test_cli_human_rendering.py` exercise the non-JSON rendering branches
of the report/profile/sensors/config commands (AGP, hypos, MAGE, risk,
by-weekday, daily, GMI, excursions-by-hour, loop, schedule, sessions,
config/session) and the REPL command loop's error paths (parse errors,
ClickException, API errors, unexpected exceptions, EOF). Module coverage of
`nightscout_cli.py` rises 70 % → 83 %; total 87 % → 92 %. No tests were
weakened, skipped, or removed.

### Tests — command-surface refine pass (2026-09-06)

No behavior change; coverage pass only. 50 new tests in
`tests/test_cli_rendering_gaps.py` exercise the remaining non-JSON
rendering branches and safety rails of the command groups the earlier
refine passes did not reach: `status` (info/version/last-modified/
verifyauth/versions), `entries` (latest/list/get/add/slice/times/
normalize, plus the delete / delete-by-type confirmation, dry-run and
error-collection paths), `treatments` (latest/list, delete rails),
`profile` (current/list/active, `basal-total` unknown-name error),
`devicestatus` (latest/list/add/delete rails), `food` list, `activity`
(latest/list/get), `notifications` (ack dry-run/post, admin
visible/hidden), `report excursions` human table (mg/dL and mmol),
`watch entries/treatments` CLI wiring, and `report loop` human
corners (devices/flavours, no-data). Module coverage of
`nightscout_cli.py` rises 83 % → 91 %; total 91.8 % → 94.6 %. No tests
were weakened, skipped, or removed.

## [2.6.0] — 2026-09-04

Closed-loop automation refine. A Loop/OpenAPS/AndroidAPS rig posts a
devicestatus record **per cycle** — hundreds a day — but the harness only
read the latest one (`devicestatus loop`) or folded it into a health
snapshot (`report device-health`). The historical questions an agent needs
before trusting an automated rig — is the cadence regular, what fraction of
cycles enacted, what keeps failing, what IOB/COB did it decide on, how much
basal did it command — were unanswerable.

### Added — `core/loop_report.py`

- `loop_cycles(records, start=, end=)` — normalises every devicestatus
  record carrying a `loop` or `openaps` document into one cycle shape
  (timestamp, flavour, enacted/received, temp rate/duration, IOB, COB,
  recommended bolus, failure reason), oldest first, clipped to an optional
  window on the cycle timestamp.
- `loop_report(records, ...)` — the aggregate: cycle count, dialect and
  device breakdown, cadence (median/mean/max minutes between cycles),
  enacted count/pct with the `received` ack fraction, suggestion-only
  count, failure histogram (sorted, with pct), IOB/COB/recommended-bolus
  `present/mean/median/max` at decision time, and `commanded_basal` — the
  loop's own commanded temps (rate × duration of enacted cycles), in U and
  minutes.
- Honesty rules as everywhere else in the rig-health code: a window with no
  loop documents is `found: false` / `level: "unknown"`, never a healthy
  loop; cycles missing a field contribute nothing (`present: 0`), never a
  zero; staleness (default warn 30 / urgent 60 min) and < 50 % enactment
  over ≥ 4 cycles raise the `level` and emit warnings.

### Added — CLI

- `report loop [--days N] [--from ISO] [--to ISO] [--count N]
  [--stale-minutes M]` — the aggregation as a report, `--json` and human
  output. `--count` is a fetch/scan depth over devicestatus records
  (default 10000, truncation warns), not a cycle count; a truncated or
  empty fetch reads `found: false` rather than a clean bill of health.

### Changed

- `core/devicestatus.list_devicestatus` accepts `date_lte` (posted as
  `find[created_at][$lte]`) so the loop window is filtered server-side;
  existing callers are unaffected.

### Tests

- `test_core.py` (`TestLoopReport`): 12 unit tests — dialect normalisation
  for both `loop` and `openaps` shapes, window clipping, cadence math,
  enactment/failure aggregation, IOB stats, missing-fields-never-zero,
  stale-last-cycle → `urgent`, low-enactment → `warn`, empty window →
  `found: false`.
- `test_full_e2e.py`: 3 E2E tests — posted cycles aggregated by `report
  loop` (`--json`, exact counts/units against the stand-in), an empty window
  reporting `found: false`, and the human output shape.

## [2.5.0] — 2026-08-28

Data-trustworthiness refine. Nightscout's `entries` collection carries four
record types; every analytic in this harness filtered to `type == "sgv"` and
threw the rest away (`_filter_sgv` in `report.py` and `excursions.py`). Two
consequences: the `cal` records that define the raw→mg/dL transfer function
were opaque, and the `mbg` finger-sticks that are the only external reference
for judging a sensor were never used. A third gap sat underneath both — nothing
measured the *stream*. TIR, GMI, AGP, MAGE and risk all weight the readings
they are handed equally, so a window that was 55% empty still produced a
confident, precise, wrong TIR.

### Added — `core/calibration.py`

- `parse_cal_records(entries, ...)` — parses `type: "cal"` entries into
  structured records (slope / intercept / scale, device, id), computes the
  interval since the previous calibration, and sanity-checks each field
  against configurable bands.
- `raw_bg(entry, cal)` — faithful port of Nightscout's `lib/plugins/rawbg.js`
  `calc()`, including the filtered/calibrated ratio branch that makes rawbg
  track the sensor during a compression low.
- `raw_bg_series(entries, cals=, units=)` — applies the calibration *in force
  at each reading* and reports `raw − sgv` divergence.
- `reference_bgs(entries, treatments, ...)` — collects finger-sticks from both
  places Nightscout keeps them (`mbg` entries and `BG Check` treatments),
  de-duplicated on (second, value).
- `meter_sensor_pairs(...)` — matches each reference to the nearest sgv inside
  a window, recording a signed `offset_minutes`.
- `clarke_zone(meter, sensor)` — Clarke Error Grid zone A–E.
- `accuracy_report(...)` — MARD, median ARD, bias, MAD, ISO-style %15/15,
  %20/20 and %40/40 agreement, Clarke zone counts, and a hypo/target/hyper
  breakdown.

### Added — `core/quality.py`

- `detect_gaps(entries, ...)` — stretches of silence between consecutive sgv
  readings, with the number of readings each cost.
- `capture_report(entries, ...)` — actual vs expected readings overall and per
  calendar day, gap summary, duplicate timestamps, out-of-order delivery, and
  a sensor-noise histogram, with a `level` and `warnings`.
- `warmup_windows(sessions, ...)` — sensor warm-up windows derived from
  `sensors.sensor_sessions()` output, for use as `exclude_windows`.

### Added — commands

- `entries calibrations [--days N] [--from/--to]` — parsed `cal` records,
  cadence and sanity check.
- `entries raw [--count N] [--cal-days N]` — raw BG beside `sgv`, plus
  divergence.
- `entries gaps [--days N] [--interval M] [--min-gap M]` — CGM dropouts,
  newest first.
- `report accuracy [--days N] [--window-minutes M] [--min-pairs N] [--include-sensor-meter]`
  — the meter-vs-sensor scorecard.
- `report data-quality [--days N] [--interval M] [--exclude-warmup] [--tz Z]`
  — capture completeness and stream hygiene.

### Design notes

- **The window you asked for is the window scored.** The CLI always passes the
  resolved `--days`/`--from`/`--to` range into `capture_report`. Defaulting the
  window to first→last reading (as the core function does when given no range)
  lets an uploader that died three days ago score 100%, because the window
  shrinks with the data.
- **`report accuracy` refuses to grade the CGM with the CGM.** `BG Check`
  treatments whose `glucoseType` is `Sensor` are excluded by default
  (`--include-sensor-meter` overrides). Below `--min-pairs` (default 5) matched
  pairs the numbers are returned but `found: false` / `level: unknown` — a MARD
  off two finger-sticks is noise, not a verdict.
- **Clarke D and E are not "worse B"s.** A zone-D pair is a real hypo the
  sensor said was fine; a zone-E pair would drive treatment in the wrong
  direction. Either forces `level: urgent` independently of MARD.
- **Gaps are annotated, never hidden.** `--exclude-warmup` composes with the
  `Sensor Start`/`Sensor Change` events `sensors sessions` already reads and
  removes the expected post-insertion silence from the *denominator* — but the
  gap still appears in the list with `explained: true`. Suppressing it outright
  would let a genuinely dead uploader disappear behind a sensor change.
- **Unknown is never zero — including where Nightscout says otherwise.**
  Nightscout's own `rawbg` returns `0` when the transform is not computable;
  `0` there is indistinguishable from a real reading, so `raw_bg` returns
  `None` instead. An empty `cal` window is `found: false`, not a clean bill of
  health (Libre and most Loop uploaders never emit `cal` records at all).
- **Partial days are labelled**, matching `report basal`: days clipped by the
  window edges carry `partial: true` and are excluded from
  `mean_full_day_capture_pct`.
- **Calibration bounds are documented heuristics.** The slope/intercept/scale
  bands describe Dexcom G4/G5 records as observed in Nightscout, not a spec;
  every bound is a keyword argument.

### Tests

- `tests/test_calibration.py` — 86 unit tests.
- `tests/test_quality.py` — 63 unit tests.
- `tests/test_data_quality_cli.py` — 58 CLI-level tests (wiring, JSON contract,
  human rendering, option plumbing).
- `tests/test_full_e2e.py` — 18 new E2E tests seeding `cal` / `mbg` records and
  a deliberately holey sgv stream through the real HTTP transport, including a
  workflow test that computes a TIR and then shows it was derived from 58.5% of
  the window.
- Suite: 1116 → 1341 tests, all passing. Coverage 80% → 87%.

## [2.4.0] — 2026-08-19

Basal refine. Every previous release could tell you what was *bolused* and
never what was *delivered*: `report tdd` carried `includes_basal: false`
because a `Temp Basal` record is a rate, not a dose, and summing its fields
would have produced a number that looks like insulin and is not. The
scheduled rate lived in the profile, the deviations lived in treatments, and
nothing joined the two — so basal:bolus split, the first thing anyone looks
at when a TDD moves, was uncomputable from this CLI.

### Added — `core/basal.py`

- `basal_schedule(store)` — normalises a profile body's basal slot list
  (`time`, `timeAsSeconds`, an old-style scalar rate, unsorted or duplicate
  slots) and totals the scheduled U/day with a per-slot breakdown.
- `basal_delivery(treatments, store, start=, end=, tz=)` — integrates that
  schedule over a window and replays the deviations on top of it:
  `Temp Basal` as percent (a *relative delta*, matching the write path) or
  absolute U/hr, later records superseding running ones, zero-duration
  records as cancels, and `Suspend Pump` / `Resume Pump` windows delivering
  nothing.
- `true_tdd(bolus_totals, basal_report)` — merges the bolus rollup with the
  reconstructed basal into a real TDD with a basal/bolus split.

### Added — commands

- `profile basal-total [--name NAME]` — scheduled basal U/day plus the
  per-slot breakdown (`00:00–06:00  0.800 U/hr  6.00h  4.800 U`).
- `report basal [--days N] [--from/--to] [--tz Z] [--profile NAME]` — per-day
  *scheduled vs delivered* basal with the minutes spent under a temp,
  suspended, or with no defined rate.
- `report tdd --include-basal [--profile NAME]` — true TDD. Emits
  `includes_basal: true`, per-day `basal_percent`/`bolus_percent`, and keeps
  the untouched bolus-only payload alongside it under `bolus_only`.

### Design notes

- **Unknown is never zero.** A schedule that does not start at `00:00` leaves
  that span undefined; it is reported as `unknown_minutes` and excluded from
  the total instead of being delivered at 0 U/hr. A percent temp basal over
  an undefined slot is likewise unknown, not a fabricated number. If no
  profile can be resolved, `--include-basal` degrades to the bolus-only total
  with `includes_basal: false` rather than reporting basal as 0 U.
- **Partial days are labelled.** The clipped first/last day of a window carry
  `partial: true` and are excluded from the averages, so nobody reads a
  6-hour slice as a light basal day.
- **DST is real.** Day length is computed from the bucket timezone, so a
  spring-forward day is 23 h (and delivers 23 U on a 1 U/hr profile) and is
  *not* mislabelled partial. The schedule's `HH:MM` slots are read in the
  profile's own `timezone` field, which is frequently not the reporting one.
- **Overrides are truncated, not stacked.** Nightscout has no "temp ended"
  record; a temp runs until its duration expires *or* a later temp/cancel
  supersedes it. Replaying without that truncation double-counts every
  stacked temp, which is the usual way hand-rolled scripts get this wrong.
- **A window boundary clips, it does not extend.** A temp basal that starts
  before the window and is still running is honoured (treatments are fetched
  with a 12 h look-back); one that runs past the window end contributes only
  the part inside it.
- **A `Profile Switch` inside the window is not applied** — the replay uses
  one profile throughout — so the payload warns when it finds one instead of
  returning a confidently wrong number. `--profile NAME` is the workaround.
- Basal is *reconstructed intent*, not pump-confirmed delivery. It is the
  best available answer from the Nightscout API, which stores commands rather
  than confirmations, and the payload names its source in `basal_source`.

### Changed

- `report tdd` without `--include-basal` is byte-for-byte unchanged
  (`includes_basal: false`); its human footer now points at the new flag.
- The stand-in Nightscout server in `test_full_e2e.py` now seeds a real basal
  schedule instead of an empty list.

## [2.3.0] — 2026-08-12

Rig-health refine. `devicestatus` was the one collection the CLI passed
through raw, and it is the one collection whose value lives entirely inside a
free-form sub-document that every uploader (Loop, OpenAPS, AAPS, xDrip+,
pump bridges) spells differently. An agent asking "is the pump about to run
dry?" or "has the loop stalled?" had to hand-parse five vendor dialects. The
Care Portal age counters Nightscout shows as pills — CAGE/SAGE/IAGE/BAGE —
had no CLI equivalent either, despite the CLI already writing the exact event
types that drive them.

### Added — parsed devicestatus views

- `devicestatus pump [--count N]` — battery as **both** `percent` and
  `voltage` (the worse of the two sets the level, so a healthy percentage
  cannot mask a dying cell), reservoir units, `status`/`suspended`/`bolusing`,
  and `clock_skew_minutes` (pump clock vs upload time — drift silently
  corrupts every downstream IOB and basal calculation and is invisible in the
  raw record).
- `devicestatus uploader [--count N]` — phone/rig battery, handling all three
  shapes in the wild: `uploader.battery`, a bare numeric `uploader`, and the
  legacy top-level `uploaderBattery`.
- `devicestatus loop [--count N] [--stale-minutes M]` — last closed-loop
  cycle with the `loop` and `openaps` dialects normalised into one shape:
  `enacted` vs merely suggested, temp basal rate/duration, IOB/COB (Loop
  nests these a level deeper than OpenAPS), `failure_reason`, and minutes
  since the last cycle.

On all three, `--count` is *scan depth*, not page size: a rig with several
uploaders interleaves records carrying no pump document, so the commands walk
back through the last N records to find the newest one that does.

### Added — composed reports

- `report device-health [--count N] [--stale-minutes M]` — pump + uploader +
  loop plus a per-device inventory showing which uploader went quiet. The
  top-level `level` is the worst of the sections so an agent branches on one
  field instead of five.
- `report ages [--days N] [--from ISO]` — CAGE / SAGE / IAGE / BAGE: hours
  since the last `Site Change`, `Sensor Start`/`Sensor Change`,
  `Insulin Change` and `Pump Battery Change`. Computed locally from Care
  Portal treatments, so it works with a read-only token and even when the
  server-side plugins are disabled.

### Design notes

- **Thresholds mirror Nightscout's own plugin defaults** (`PUMP_WARN_BATT_P`
  30 / urgent 20, cell voltage 1.35 / 1.30 V, reservoir 10 / 5 U, loop stale
  30 / 60 min, CAGE 44/48/72 h, SAGE 144/164/166 h, IAGE 44/48/72 h, BAGE
  312/336/360 h) so the CLI's verdict agrees with the web UI's pills. They are
  *display* thresholds, not clinical advice, and every one is an argument on
  the core function.
- **Missing data is `found: false` / `level: "unknown"`, never `0`.** A
  consumable with no recorded change event has an *unknown* age, not a fresh
  one; emitting `0h` would be a plausible number an agent might act on.
  Future-dated records are discarded as clock errors rather than becoming
  negative ages.
- All parsing is pure-Python over records the server already returned — no
  new endpoints, no mutations, nothing added to the write surface.

### Tests

- `tests/test_device_health.py` — 58 unit tests over the parsing and
  threshold logic, using literal records shaped like real uploader output.
- `tests/test_device_health_cli.py` — 26 CLI tests (JSON contract, human
  rendering, option plumbing, empty/non-list server responses).
- `tests/test_full_e2e.py` — 5 new round-trip tests: post a real-shaped
  devicestatus record and read it back parsed; post care events and confirm
  they drive the age counters.
- Suite: 946 → 1035 passing. Total coverage 84%; `core/device_health.py` 97%.

## [2.2.0] — 2026-08-10

Care Portal coverage refine. Before this release the CLI could only post the
"flat" treatment fields (carbs / insulin / glucose / notes), which meant the
event types that actually *carry state* — Temp Basal, Temporary Target,
Profile Switch, Combo Bolus — were simply not expressible. Agents could read
them back but never create, extend or cancel one.

### Added — structured Care Portal verbs

All validate client-side before any HTTP call, and all honour `--dry-run`,
`--json`, `--created-at`, `--entered-by`:

- `treatments temp-basal --duration N (--percent P | --absolute U)` — exactly
  one rate form is required; `--percent` is Nightscout's *relative* delta
  (`-50` = half the profile basal) and is floored at `-100`; `--duration 0`
  is the cancel idiom and implies `percent: 0`.
- `treatments temp-target --target-top X --target-bottom Y --duration N
  [--reason R] [--units mg/dl|mmol]` — refuses swapped bounds; `--duration 0`
  with no targets emits the canonical cancel record (`targetTop/Bottom = 0`).
- `treatments profile-switch --profile NAME [--duration N] [--percentage P]
  [--timeshift H]` — open-ended when `--duration` is omitted; `--percentage`
  must be > 0 (100 = unchanged).
- `treatments combo-bolus --insulin TOTAL --split-now P [--split-ext P]
  [--duration N] [--carbs G]` — splits must sum to 100 (ext derived when
  omitted), an extended portion requires a duration. Posts `insulin` = the
  immediate portion and `enteredinsulin` = the whole dose, matching what the
  IOB plugin expects, so the dose is not double-counted.
- `treatments exercise --duration N`, `treatments note --message M
  [--duration N]`, `treatments announcement --message M` (sets
  `isAnnouncement=1`, which is what makes the server broadcast it).
- `treatments care-event <TYPE>` — timestamp-only events (`Site Change`,
  `Sensor Start`, `Sensor Stop`, `Sensor Change`, `Insulin Change`,
  `Pump Battery Change`, `Suspend Pump`, `Resume Pump`, `OpenAPS Offline`,
  `D.A.D. Alert`). The string must match exactly: these drive the
  CAGE/SAGE/IAGE age counters, so a near-miss is a record nothing reads.
- `treatments event-types` — prints the accepted event-type strings.

### Added — override state + dose totals

- `treatments active [--hours N] [--event-type T]` — which duration-bearing
  treatments are still in effect right now, with `remaining_minutes`,
  `elapsed_minutes`, `ends_at` and the salient fields
  (`percent`/`absolute`/`targetTop`/`targetBottom`/`profile`/`reason`).
  Zero-duration records are cancels in Nightscout's model and never report as
  active. This is the "is something already running?" check an agent needs
  before stacking another override.
- `report tdd [--days N] [--from/--to] [--tz Z]` — per-day bolus insulin,
  bolus count, carbs, carb-event count, plus averages and an observed
  g-per-unit ratio. Deliberately **bolus only**: a `Temp Basal` record carries
  an `insulin` field but represents a *rate*, so summing it would inflate the
  total. The payload states `includes_basal: false` rather than presenting the
  number as a true TDD.

### Added — generic escape hatch on `treatments add`

- `--duration`, `--pre-bolus`, `--reason`, and repeatable
  `--field KEY=VALUE` (values coerced to int/float/bool/null) so any
  plugin-defined Care Portal field can be posted without a new verb.
- An event type outside the known Care Portal list is still sent, but now
  warns on stderr — `Meal bolus` (lowercase b) used to store a record that
  no plugin would ever read, silently.

### Internal

- New core builders in `core/treatments.py`
  (`add_temp_basal`, `add_temp_target`, `add_profile_switch`,
  `add_combo_bolus`, `add_announcement`, `add_note`, `add_exercise`,
  `add_care_event`) plus the `CARE_EVENT_TYPES` / `KNOWN_EVENT_TYPES`
  constants; new pure analytics in `core/report.py`
  (`treatment_totals`, `active_treatments`).
- 106 new tests (`tests/test_careportal_events.py` + 6 E2E workflows in
  `tests/test_full_e2e.py`, which exercise post → `treatments active` →
  `report tdd` against the in-process stand-in server). Suite: 946 passing,
  coverage 82%.

## [2.1.0] — 2026-05-29

Safety + medical-data correctness refine. The headline change: `--dry-run`
is now a true network-safety flag, not a session-cache flag — agents can
preview any mutation without it reaching a live diabetes dataset. Plus a
fix for the `entries delete sgv` footgun, an opt-in `--tz` for the time-of-
day reports, and `--yes` on every destructive verb for non-interactive use.

### Changed — safety

- **`--dry-run` is now network-safe.** Mutating commands (`entries add`,
  `treatments add/update/delete/bg-check`, `entries delete`, `profile
  create/update/delete`, `devicestatus add/delete`, `food add/update/delete`,
  `activity add/delete`, `v3 create/update/patch/delete`, `notifications ack`)
  print `{"dry_run": true, "would": "<verb> <path>", ...}` and do **not**
  send the HTTP request. Previously they only suppressed the local session
  save — a silent footgun on a live CGM stream. README/SKILL/NIGHTSCOUT docs
  updated to match.
- **`entries delete <spec>` requires a 24-hex ObjectId.** Earlier the spec
  could be a type prefix (`sgv` / `mbg` / `cal` / `etr`) and Nightscout's
  v1 DELETE would mass-delete every entry of that type. That form is now
  refused at the CLI layer; the explicit, gated `entries delete-by-type`
  is the supported path for bulk delete (requires `--before` or `--after`,
  lists matched IDs by default, needs `--apply --yes` to commit).
- **All destructive verbs gain `--yes`.** `entries delete`, `treatments
  delete`, `devicestatus delete`, `food delete`, `profile delete`, `activity
  delete`, `v3 delete` now accept `--yes` to bypass the interactive prompt.
  Without it the command prompts Y/N (and aborts on a closed stdin), so
  scripted use is explicit.
- `_load_body` (used by every `--body-json` / `--body-file` site, including
  `profile create/update`, `v3 create/update/patch`, `devicestatus add`)
  now rejects non-dict JSON. Posting a list / scalar / null to a document
  endpoint would silently corrupt the collection.

### Changed — Nightscout API contract

- v1 writes now include the `.json` suffix on every path
  (`/profile.json`, `/treatments.json`, `/devicestatus.json`,
  `/entries/<id>.json`, etc.) — strict Nightscout middleware (some
  reverse-proxy setups) returns 404 on the bare form. Reads were already
  correct. `entries delete <id>` switched to `/entries/<id>.json`.
- `treatments.update_treatment()` refuses to silently update the wrong
  record when a server returns a list response for an `_id` lookup. It now
  picks only when the list contains exactly one record with a matching
  `_id` (or exactly one element total); otherwise raises.
- `backend._handle_response()` distinguishes "204 No Content" success and
  "got 2xx with unparseable body" from a real document. Both now return a
  sentinel dict with `_status_code` (and `_no_content` for 204), so
  callers doing `.get('_id')` after a POST can tell whether the server
  actually persisted anything.
- `sensors._parse_iso()` now forces UTC on timezone-naive input. Older
  Care Portal versions sometimes write naive `created_at` strings, which
  used to crash `sensor_life_report()` with `TypeError: can't subtract
  offset-naive and offset-aware`.

### Added — reports

- **`report daily`, `report agp`, `report by-weekday`, `report
  excursions-by-hour` now accept `--tz`.** Default is the local system
  timezone (a 09:00 BST breakfast lands in the 09:00 AGP bucket, not
  08:00; the day boundary for `daily` is local midnight, not UTC).
  Pass `--tz UTC` to keep the old UTC bucketing or `--tz Europe/London`
  to be explicit. `report.daily/hourly_pattern/day_of_week` and
  `excursions.excursion_summary` accept `tz=` at the library level too.
- **Truncation warning** on the dated-range path of `report tir/summary/
  daily/agp/hypos`. When the hardcoded `count=10000`/`100000` is hit, a
  `⚠ result hit count limit …` warning goes to stderr so the result
  isn't silently mistaken for a complete window.

### Added — entries

- **`entries delete-by-type <type> --before <iso> [--after <iso>] --apply
  --yes`** — the gated form of mass-delete. Lists matching IDs by default
  (preview), commits only on `--apply` + `--yes`, refuses if neither
  `--before` nor `--after` is supplied (no way to delete the whole
  collection in one shot).

### Added — v3

- `v3 list` now exposes `--sort` and repeatable `--filter k$op=v`
  (the underlying core helper already supported both). Previously the CLI
  only surfaced `--limit`, which made paging large collections impossible
  without dropping into `v3 search`.

### Fixed — watch

- `watch entries` / `watch treatments` no longer silently swallow callback
  exceptions. The "don't kill the socket on a buggy callback" behaviour
  still holds, but the error now goes to stderr so REPL crashes are
  visible.

### Docs

- SKILL.md: removed the "values <30 are treated as mmol/L automatically"
  claim (that heuristic was killed in v1.1.0 for safety; the doc had
  drifted). Added the new safety surface, env-only knobs, truncation
  warning, and `--tz` defaults.
- NIGHTSCOUT.md, cli_anything/nightscout/README.md: same updates; pytest
  command path corrected to `tests/`.

### Tests

- `tests/test_refine_v06.py` — new regression test file. Covers every
  v2.1.0 behaviour change: `--dry-run` skipping the network, `entries
  delete` ObjectId gate, `entries delete-by-type` flow, `--yes` flag
  presence on every destructive verb, `_load_body` dict validation,
  `.json` suffix on writes, `sensors._parse_iso` naive-input handling,
  `v3 list --sort/--filter`, `update_treatment` multi-match refusal,
  `_handle_response` 204 sentinel, `_warn_truncation` stderr signal,
  watch-callback error surfacing, report `--tz` bucketing.
- Existing tests adjusted for the new paths and 204 sentinel; 357 passing
  before this release, more after.

## [Unreleased]

### Added — refine pass (2026-05-25)

- `core/properties.py` — wraps `/api/v2/properties[/names]` (the canonical
  derived-state endpoint used by every HA / agent integration). Also exposes
  `iob_cob_report()` for a flattened one-call snapshot.
- `core/notifications.py` — `ack()` for `/api/v1/notifications/ack` and
  `admin_notifies()` for `/api/v1/adminnotifies`.
- `core/v3.py` — added `v3_patch()`, `v3_history()`; `v3_search()` now
  accepts multi-field regex (`fields=[...]`), explicit `filter=` dict, and
  combines both.
- `core/treatments.py` — `update_treatment()` (merging v1 PUT).
- `core/food.py` — `add_food`, `update_food`, `delete_food`, `quickpicks`,
  `regular` (v1 surface; v3 read path unchanged).
- `core/profile.py` — `create_profile`, `update_profile`, `delete_profile`.
- `core/devicestatus.py` — `add_devicestatus`.
- `core/entries.py` — `current()`, `count_records()`, `times_query()`.
- `core/status.py` — `versions()` (plugin/package manifest).
- `core/sensors.py` — `sensor_life_report()` composing sessions + age math
  against a configurable threshold (default 168h, override `--threshold-hours`
  on the CLI for the bridge's 165h logic).
- CLI groups: `properties get`, `notifications ack`/`admin`; new commands on
  every group above. Added 11 commands; total surface now ~16 groups.
- Backend: `version="v2"` now uses v1-style `api-secret` auth so the
  properties endpoint authorises correctly without a separate code path.

### Tests

- `test_refine.py` — 50 new unit tests covering every new core function with
  mocked backend.
- `test_full_e2e.py::TestRefineCLISubprocess` — 13 new subprocess E2E tests
  exercising the installed CLI against the in-process stand-in server.
- Stand-in extended with PUT/PATCH handlers and routes for properties,
  versions, food CRUD, notifications, count, times, single-record GETs.
- 357 total tests pass (up from 294); no regressions.

## [2.0.0] — 2026-05-13

Major release — clinical features, generic v3 access, real-time streaming,
infra robustness. Built in a single session via 9 parallel agents, each in
its own scope. 192 new tests added (85 → 294 total).

### Added — clinical / analysis

- `core/excursions.py` — `postprandial_responses()` correlates each meal/bolus
  treatment with its 2h glucose response. Computes baseline, peak, delta,
  time-to-peak, and effective ICR (carbs/insulin). `excursion_summary()`
  aggregates by hour-of-day or weekday — surfaces patterns like
  "evening dinners spike more than lunch" automatically.
- `core/sensors.py` — `sensor_sessions()` detects CGM sensor changes from
  `Sensor Start` / `Sensor Change` treatments. `split_entries_by_session()`
  buckets entries by their session for per-sensor analysis.
- `core/report.mage()` — Mean Amplitude of Glycemic Excursions (Service 1970).
- `core/report.risk_indices()` — Kovatchev 2003 LBGI / HBGI with risk-band
  classification (minimal / low / moderate / high).
- `core/report.day_of_week()` — per-weekday TIR / mean / TBR / TAR breakdown.
- `core/profile.schedule_value_at()` / `setting_at()` / `schedule_snapshot()` —
  forward-fill lookup of profile schedules at a given time-of-day (basal,
  carbratio, sens, target_low, target_high).

### Added — ergonomic

- `core/entries.normalize_entries()` + `normalize_to=` kwarg on `latest`,
  `list_entries`, `slice_query`. Converts Nightscout's mg/dL storage to
  mmol/L at fetch time — removes the recurring need to pass
  `input_units='mg/dl'` to every report function.
- `core/treatments.VALID_GLUCOSE_TYPES` + validation in `add_treatment`.
  `glucose_type` must be one of `"Finger"`, `"Sensor"`, `"Manual"`
  (case-sensitive, matches Nightscout). Pairing requirement: providing
  `glucose_type` without `glucose` now raises `ValueError`.
- `core/treatments.add_bg_check()` — convenience wrapper for BG-Check
  treatments.

### Added — architectural

- `core/v3.py` — generic CRUD for any v3 collection (`v3_list`, `v3_get`,
  `v3_create`, `v3_update`, `v3_delete`, `v3_search`). Strict path-traversal
  defense on `collection` name (`^[a-z]+$`). Future v3 endpoints (labs,
  settings, etc.) need no per-collection module.
- `core/watch.py` — real-time `dataUpdate` subscription via socket.io.
  Lazy-imported (`python-socketio` is an optional extra: `pip install '.[watch]'`).
- `utils/nightscout_backend.py` — auto-strip trailing `/api/v1` or `/api/v3`
  from `normalize_url` (your config may have it baked in). Retry/backoff
  for transient errors (502/503/504, ConnectionError, Timeout) with
  exponential delay 0.5s → 2s → 8s. Configurable via `retries=` kwarg or
  `NIGHTSCOUT_RETRIES` env var. SSL errors short-circuit (helpful-hint
  path preserved).

### Added — CLI

New top-level groups: `sensors`, `v3`, `watch`. New commands under existing
groups:

- `report mage` / `report risk` / `report by-weekday`
- `report excursions` / `report excursions-by-hour`
- `profile schedule [--at HH:MM]`
- `treatments bg-check`
- `sensors sessions [--with-stats]`
- `v3 list <coll>` / `v3 get <coll> <id>` / `v3 delete <coll> <id>`
- `watch entries` / `watch treatments`

### Infrastructure

- Repository is now a git repository — versions before this commit are
  reconstructable from this CHANGELOG only.
- Tests relocated from `cli_anything/nightscout/tests/` to repo-root
  `tests/`. `pytest.ini` added pointing at `tests/`.
- `CHANGELOG.md` added.
- `extras_require = {"watch": [...], "dev": [...]}` in `setup.py`.
- `test_full_e2e.py::test_version` made version-agnostic (no longer pinned).

### Test summary

- v1.2.1 baseline: 85 tests
- v2.0.0: 294 tests (+209, of which 192 are new feature coverage)
- Zero regressions on baseline 85.

## [1.2.1] — 2026-05-13

### Added
- `NightscoutAPIError` raised on SSL verification failures now includes
  a copy-pasteable hint pointing at `NIGHTSCOUT_VERIFY_SSL=0` /
  `NIGHTSCOUT_CA_BUNDLE` (the bare requests `SSLError` is wasted-time
  noise for self-hosted instances with internal CAs).

## [1.2.0] — 2026-05-13

### Added
- `core/report.hourly_pattern()` — AGP-style report. Glucose percentiles
  (p10/p25/p50/p75/p90) + mean + TIR% by hour-of-day across the window.
  Surfaces dawn phenomenon, mealtime spikes, evening windows.
- `core/report.hypo_events()` — distinct hypoglycemic events (sustained
  runs below threshold). Per-event duration, min glucose, Level-1 /
  Level-2 classification per Battelino 2019.
- `input_units=` parameter on all report functions — decouples stored
  units (Nightscout uses mg/dL internally) from display units.
- CLI: `report agp`, `report hypos`.

## [1.1.0] — 2026-05-13

### Fixed
- **SAFETY**: removed the mmol-detection heuristic in `_mgdl` that
  silently multiplied small values by 18.018. A real level-2
  hypoglycemia reading at 28 mg/dL is a medical emergency — auto-
  converting it to 504 mg/dL hid it. The `units` argument is now
  authoritative; small values are never silently re-interpreted.
  Pinned with three regression tests.

### Added
- `core/activity.py` — closes the documented v3 `/activity` gap
  (listed in `NIGHTSCOUT.md` since v1.0 but not implemented).
  CRUD + CLI subcommands.
- `profile.current_store()` + `profile.current_named()` — return the
  inner active profile body (basal / carbratio / sens / targets)
  instead of the wrapper record that most callers don't want.
- CLI: `profile active`, `activity {latest,list,get,add,delete}`.
- mmol/L native output across reports (`mean_mmol` etc. alongside
  `mean_mgdl`), threshold defaults adapt to chosen units (70-180
  mg/dL or 3.9-10.0 mmol/L).
- `verify=` kwarg on `backend.request`. `NIGHTSCOUT_VERIFY_SSL=0`
  and `NIGHTSCOUT_CA_BUNDLE=/path/to/ca.pem` env vars supported.

## [1.0.0] — 2026-05-08

Initial release. Read/write CRUD against Nightscout v1 + v3 for entries,
treatments, profile, devicestatus, food, status. Local-computed
reports: TIR, summary, GMI, daily. Auto-save + `--dry-run` for
session-based mutations.
