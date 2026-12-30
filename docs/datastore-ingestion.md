# Local Parquet and DuckDB ingestion

The batch importer accepts the current Tetragon `schema_version: 1` envelope,
not raw Tetragon logs or mixed Docker diagnostics. Fresh process, file, and TCP
records passed through Vector, staging, Parquet, and reopened DuckDB on
2026-10-27. Manual offline retention and process-crash checks were added on 2026-12-06;
bounded live recovery/load checks are recorded below. Staging now uses the manual
seven-day TTL procedure below. See [the datastore decision](datastore.md).

These commands describe the host-side CLI workflow. The optional
[containerized dashboard](datastore-ui.md) instead reads Vector's shared volume
and creates completed snapshots when you choose **Import latest**; it owns a
separate database and does not require a host Python environment.

## What is implemented

1. Vector's `staging` file sink writes normalized process/file/network events to
   `/var/lib/vector/staging/events-%Y-%m-%d.jsonl` in its persistent data volume.
   Pinned-image validation and all 11 transform tests passed.
2. `scripts/ingest_events.py` validates one completed JSONL file and projects
   explicit column types. It snapshots projected rows into a private temporary
   directory so conversion does not repeatedly read the original file.
3. DuckDB writes Zstandard-compressed Parquet. The source file's SHA-256 names
   the batch. SHA-256 fingerprint comparison of complete typed rows in
   512-row validation batches, including row positions and duplicate multiplicity,
   validates the output before atomic publication
   without overwriting an existing batch. A retry validates the existing file.
4. The importer inserts events and a batch ledger record in one transaction.
   Event IDs hash canonical original Tetragon JSON, making key order irrelevant.
   Identical exported records deduplicate within and across batches; this is
   record deduplication, not a promise of one row per unique kernel operation.

Parquet retains the source row count, including repeated records. DuckDB's
`events` table contains unique record IDs. If the same raw record arrives with
different normalized context, the first imported representation is retained.
There is no automatic schema migration or update of already imported rows.

| Column | DuckDB type | Meaning |
|---|---|---|
| `event_id` | VARCHAR, primary key in `events` | SHA-256 of canonical original event JSON |
| `event_time` | TIMESTAMPTZ | Event timestamp converted to UTC |
| `schema_version` | BIGINT | Current supported envelope version: 1 |
| `event_type` | VARCHAR | Collector event type |
| `host_name` | VARCHAR | Exported host name |
| `process_exec_id` | VARCHAR, nullable | Available execution identity |
| `container_id_prefix` | VARCHAR, nullable | Available Docker ID prefix |
| `normalized_event` | JSON | Complete normalized object, including original `tetragon` |

The typed `TIMESTAMPTZ` column has microsecond precision; the original timestamp
string, including any nanoseconds, remains unchanged in `normalized_event`.
Order events with execution identity as well as time when sub-microsecond
ordering matters. TIMESTAMPTZ represents an instant; its display timezone is
controlled by the querying session.

For dashboard imports, captures larger than 8 MiB are split on complete line
boundaries into approximately 8 MiB batches. The importer checks normalized
envelopes before processing the chunks. Each chunk is published as a capture
and imported with its own ledger entry, so retries deduplicate completed work
and the existing retention process can match each capture to its Parquet file.
An individual line can exceed the target. Each chunk commits separately, so an
I/O, timestamp conversion, or database error can leave earlier chunks imported;
retrying resumes safely through deduplication. Temporary snapshot space is
required for the complete staging file.

Vector normalizes verified file/network fields; the importer preserves them in
`normalized_event`. Common investigation columns are typed separately. Saved
[SQL investigations](queries/security-events.sql) query category, execution
history, protected paths, and outbound endpoints without duplicating the schema
mapping inside the importer.

## 1. Create an isolated Python environment

Run from the repository root in one shell. These commands install only the
pinned DuckDB and timezone dependencies into a fresh temporary virtual environment; they do
not install host services or change Docker/cloud resources.

```sh
datastore_env=$(mktemp -d /tmp/runtime-visibility-python.XXXXXX)
python3 -m venv "$datastore_env"
"$datastore_env/bin/python" -m pip install -r requirements-datastore.txt
PYTHONDONTWRITEBYTECODE=1 "$datastore_env/bin/python" -m unittest discover -s tests -v
```

Python 3.9 and DuckDB 1.4.1 were used for the offline tests. The dependency
does not install a separate DuckDB database server. Keep these shell variables
available for the following commands.
`pytz` is needed when Python fetches a `TIMESTAMPTZ` value; it is not installed
automatically by DuckDB. See [DuckDB's conversion documentation](https://duckdb.org/docs/current/clients/python/conversion).

## 2. Validate and collect normalized output

First finish the policy-loading checks in [the security-event guide](security-events.md).
The commands below validate and test Vector, then update its service so the new
file sink is active. Startup may recreate services to apply pending configuration.
The existing acceptance script only proves execution/exit telemetry.
Native discovery no longer requires an ID-selection command. Container lifecycle
records are staged even before metadata arrives. Native host records without
container identity remain raw-only; the Desktop namespace helper has a container
identity and is retained. See [discovery and attribution](process-noise.md).

```sh
docker compose -p runtime-visibility-desktop \
  -f compose.yaml -f compose.desktop.yaml -f compose.demo.yaml run --rm --no-deps vector \
  validate --no-environment /etc/vector/vector.toml
docker compose -p runtime-visibility-desktop \
  -f compose.yaml -f compose.desktop.yaml run --rm --no-deps vector \
  test /etc/vector/vector.toml
docker compose -p runtime-visibility-desktop \
  -f compose.yaml -f compose.desktop.yaml -f compose.demo.yaml up --detach vector
docker compose -p runtime-visibility-desktop \
  -f compose.yaml -f compose.desktop.yaml -f compose.demo.yaml restart vector
python3 scripts/verify-pipeline.py --desktop
```

The explicit restart applies changed contents of the bind-mounted configuration;
`up` alone can leave an existing Vector process using its old configuration.
Then run [the controlled security probe](security-events.md#3-generate-controlled-activity-in-another-terminal)
to produce file and TCP records as well as process execution.

## 3. Complete and copy a batch

Gracefully stop Vector to close/flush its staging files, copy them into a fresh
local directory, then start Vector again. The copied files are the completed
inputs. Do not convert the live named-volume files while Vector appends to them.
The pause creates an ingestion gap. An isolated controlled-rotation test passed;
recovery is still bounded by retained source files, and collector-driven rotation
under sustained load remains unverified. No volumes are removed.

```sh
datastore_data=$(mktemp -d /tmp/runtime-visibility-data.XXXXXX)
printf 'Local data directory: %s\n' "$datastore_data"
docker compose -p runtime-visibility-desktop \
  -f compose.yaml -f compose.desktop.yaml -f compose.demo.yaml stop --timeout 30 vector
docker compose -p runtime-visibility-desktop \
  -f compose.yaml -f compose.desktop.yaml -f compose.demo.yaml cp \
  vector:/var/lib/vector/staging/. "$datastore_data/staging"
docker compose -p runtime-visibility-desktop \
  -f compose.yaml -f compose.desktop.yaml up --detach vector
```

Check that the copy succeeded and contains JSONL files. If copying fails,
restart Vector before investigating. Preserve the copied files as immutable
inputs. A date-based filename alone does not make an active file immutable.

## 4. Convert and import

The importer processes one completed file at a time. This loop imports each
copied daily file into the same database. Repeating it should report
`already_imported` with zero newly inserted rows. Keep the source copies.

```sh
for capture in "$datastore_data"/staging/*.jsonl; do
  "$datastore_env/bin/python" scripts/ingest_events.py "$capture" \
    --parquet-dir "$datastore_data/parquet" \
    --database "$datastore_data/events.duckdb" || break
done
```

Run imports serially. Do not open the mutable database in another process while
the importer owns it. If database import fails after Parquet publication, the
Parquet remains available for retry; malformed input does not publish a partial
batch. The command reports counts and paths rather than event contents.

After the importer closes, inspect counts through a read-only connection:

```sh
"$datastore_env/bin/python" - "$datastore_data/events.duckdb" <<'PY'
import sys
import duckdb
with duckdb.connect(sys.argv[1], read_only=True) as connection:
    print(connection.execute('''
        SELECT event_type, host_name, count(*) AS records
        FROM events GROUP BY event_type, host_name
        ORDER BY event_type, host_name
    ''').fetchall())
    print(connection.execute('''
        SELECT count(*) AS batches, sum(source_rows), sum(inserted_rows)
        FROM imported_batches
    ''').fetchall())
PY
```

Run the saved, bounded investigation queries after the import closes:

```sh
"$datastore_env/bin/python" - "$datastore_data/events.duckdb" <<'PY'
import pathlib
import sys
import duckdb
with duckdb.connect(sys.argv[1], read_only=True) as connection:
    statements = connection.extract_statements(
        pathlib.Path('docs/queries/security-events.sql').read_text())
    for number, statement in enumerate(statements, 1):
        print('Query', number)
        print(connection.execute(statement).fetchall())
PY
```

The queries use the capture's latest event as their time boundary and show up to
100 recent execution/file/network rows. Query results can contain process
arguments and paths; keep them local.

## Verification and limits

Offline storage tests cover timezone and nanosecond-source timestamp/JSON preservation, missing optional
context, same-batch retries, within/across-batch duplicates, malformed/empty
inputs, unsupported schema versions, post-publication recovery, transactional
rollback, and corrupt published files. Fixtures are synthetic and contain no
production captures. The timestamp test also fetches timezone-aware Python
results, covering the required `pytz` dependency.

Validation first checks total row counts, then compares full typed-row SHA-256
fingerprints in ranges of at most 512 source/Parquet row positions. The SQL
projection and Python results are both limited to that range; limiting only
`fetchmany()` would not bound the underlying SQL comparison. Each fingerprint
includes its row position, so changed metadata, duplicate counts, and reordered
rows are detected, including changes after the first range. Conversion explicitly
enables `preserve_insertion_order`, preserving the first occurrence used during
event-ID deduplication. See [DuckDB order preservation](https://duckdb.org/docs/stable/sql/dialect/order_preservation).

Insertion deduplicates narrow Parquet row positions before reading payloads.
The existing 256 MB engine limit passed real 18,443-record/55.9 MiB and
21,786-record/66 MiB batches in isolation. A synthetic 16,000-row capture with
long arguments previously exhausted whole-file validation; the bounded validator
now passes that regression and a same-file retry. All 26 Python/UI tests pass.
The rebuilt live dashboard revalidated every existing staging batch and reported
zero new records on retry, preserving the database's 50,418 records.
No engine/container memory limits were raised. The validation range bounds row
count, not bytes: exceptionally large individual events, Parquet decoding, and
other conversion/import stages still consume memory and can reach the limit.
Compared with a single whole-file query, the loop issues more range queries;
the tradeoff is query/read overhead for smaller comparison working sets.

**Live Docker Desktop evidence, 2026-10-27:**

- Pinned Vector validation and all 11 transform tests passed. The existing
  host/container execution and exit acceptance check passed with exactly
  `host` and `event_type` metric labels.
- Both policies loaded. A fresh probe's 11 records (2 process, 8 file, 1 TCP)
  retained their exact raw objects and normalized details across staging,
  Parquet, and reopened native DuckDB. Negative path/binary checks passed.
- One completed batch contained 591 records; all 591 were inserted. An
  identical retry reported `already_imported` and inserted zero rows.
- The JSONL was 1,515,119 bytes, Zstandard Parquet 66,933 bytes, and native DB
  3,944,448 bytes. Conversion/import took about 115 ms; a query for the probe
  execution ID took about 1 ms. These tiny, warm local checks are not a scale
  benchmark or evidence of daily growth.
- All four saved queries executed successfully. The database was closed and
  reopened read-only for validation.
- An isolated Vector container recovered unread records from a retained
  rotated file and a new active file after stop/restart with persistent
  checkpoints. It did not replay the checkpointed record. A separate 65-second
  idle interval retained the same counter value. No collector log was renamed
  or truncated for this test.
- Main-stack memory at one sample was about 97 MiB Tetragon, 44 MiB Vector,
  and 118 MiB Juice Shop, within their existing limits. No limits were raised.

The local evidence capture is outside Git in a temporary directory. It is test
data, not a durable deployment or scheduled ingestion service.

The importer detects ordinary input changes during reading, but cannot establish
that a writer is stopped; completed inputs are a caller requirement. Atomic
publication and transactions are not tested power-loss durability guarantees.
The importer does not watch directories, schedule imports, expire data, enforce
a disk quota, or provide an API. The separate offline retention command below
provides explicit cleanup for UI-owned artifacts and native rows. JSONL, Parquet, and native tables consume
separate space. Bounded local-lab retention and recovery acceptance is recorded
in [the live checks](#live-storage-acceptance--2026-12-06) and
[staging TTL acceptance](#ttl-acceptance--2026-12-06).
Keep all three representations outside Git and treat their process arguments
and host context as sensitive.

## Offline retention and disk budget

`scripts/retain_events.py` provides manual event-time retention for a UI-owned
store directory containing `events.duckdb`, `captures/`, and `parquet/`.
Stop the UI and all importers before using it; the tool is not coordinated with
live UI sessions. Start with a preview against a copied datastore. For example,
with a seven-day window evaluated on 2026-12-06 at 00:00 UTC:

```sh
python3 scripts/retain_events.py /path/to/copied-datastore \
  --before 2026-11-29T00:00:00Z --budget-bytes 1073741824
```

The one-GiB budget is an example supplied by the operator, not a measured
capacity recommendation. The output reports current bytes, expired rows and
artifact names, and whether the directory exceeds that budget. Exit status 2
means over budget; it does not trigger additional deletion. Review the preview
before adding `--apply`, which permanently removes expired data.

Apply deletes native rows with event time strictly before the cutoff, records
a monotonic retention cutoff transactionally, then removes only ledger-known
Parquet batches whose entire contents predate it and their matching UI capture
snapshots. Mixed-age artifacts remain until all their rows expire. The batch
ledger remains as replay history, and subsequent imports filter out events
older than the recorded cutoff even in newly hashed or overlapping batches.
Original Parquet contents remain unchanged when a batch is mixed-age.
The `retention_state` table is added only on explicit apply; existing stores need
no migration for ordinary imports. After applying retention, use this importer
version (or newer) for that database: older importers do not honor the cutoff
and could resurrect expired events from a newly hashed overlapping batch. The
cutoff cannot move backwards, and there is no restore operation in this tool.

File deletion follows the transaction: interruption can leave extra artifacts,
but retry cleans them up. A checkpoint is attempted after cleanup. Native file
size need not shrink immediately after row deletion; reclaimed blocks can be
reused internally. A budget report is not a hard disk quota. Neither the ledger
nor mixed-age copies have a fixed size bound. The command does not delete active
Vector staging, raw collector logs, or arbitrary host capture files. Those
representations need separately coordinated retention; do not remove files from
a running writer merely because their filename is old. No automatic expiry or
scheduler is introduced.

## Additional operational acceptance — 2026-12-06

On macOS ARM64 with temporary Python 3.12 and pinned DuckDB 1.4.1, synthetic
operational tests (all 33 Python/UI tests passed) verify retention preview/apply, mixed-age artifacts, replay
suppression, retry after artifact unlink failure, and source preservation/retry
when publication or database opening raises injected `ENOSPC`. A subprocess is
actually killed with `SIGKILL` immediately before or after the import commit;
reopen/retry recovers the full batch once with one ledger entry. These are
process-crash checks, not host power-loss or filesystem-full guarantees.

Run the tests with the project requirements installed:

```sh
python3 -m unittest discover -s tests -v
python3 scripts/verify-storage.py --batches 5 --rows 2000
```

The second command creates and removes only its own temporary synthetic files;
it measures sequential completed batches, not live sustained ingestion. One run
imported 10,000 unique records across five batches and reopened the database
with the expected count. Every batch retry inserted zero rows. Source JSONL
totaled 23,418,890 bytes, Parquet 429,081 bytes, and native DuckDB 9,973,760 bytes.
Initial import took 7.31 seconds, subsequent 2,000-row batches 0.188–0.206 seconds,
and retries 0.112–0.124 seconds. A reopened count query took 0.114 ms. Peak process
RSS was about 234 MiB. The initial run overlapped operational tests and includes
cold initialization; these figures are a bounded observation, not throughput,
latency, or production-capacity guarantees.

Docker Desktop's daemon was unavailable during the initial offline attempt.
The subsequent live checks below supersede that environment limitation; the
offline checks alone do not complete Milestone 5.


## Live storage acceptance — 2026-12-06

A separate `runtime-visibility-m5-live` Compose project used fresh collector,
Vector checkpoint/staging, and datastore volumes. The existing Desktop volumes
were not mounted or changed. Pinned Tetragon 1.7.0 and Vector 0.60.0 ran on
Docker Desktop ARM64 / `7.0.14-linuxkit`. Only the test collector's rotation
configuration changed to 1 MiB and 10 retained backups; normal repository
collector settings remain unchanged.

- Both file/network policies reported enabled in monitor-only mode. The existing
  process acceptance logic passed with a temporary project override and cached
  Tetragon `nsenter` helper image: workload execution/exit matched raw records,
  host probes stayed raw-only, and counter labels were exactly host/event type.
- All 16 pinned Vector transform tests passed. The rebuilt Python 3.12 Linux
  image passed all 34 Python/UI tests, including actual bounded-filesystem
  exhaustion, in 13.47 seconds under the existing 512 MiB container budget.
- A running-Vector burst of 50 child executions yielded 102 exact lifecycle
  records. With Vector gracefully stopped, 150 children yielded 302 raw
  lifecycle records across a collector-generated rotation; restarting Vector
  recovered all 302 exactly with zero staged duplicates.
- After Vector `SIGKILL`, another 150-child burst yielded 302 records across
  another collector rotation. Tetragon was then restarted and Vector started
  with retained checkpoints. All 302 records recovered exactly with zero staged
  duplicates. No collector log was manually renamed or truncated.
- A fresh security probe yielded 11 records: 2 lifecycle, 8 permission checks,
  and 1 TCP attempt. All matched their original raw objects in staging. All
  706 burst/recovery lifecycle records plus the 11 security records were also
  verified in Parquet and reopened native DuckDB with exact original payloads.
  Reimport inserted zero rows. The initial UI snapshot import took 0.470 seconds;
  the 731-row database occupied 6,041,600 bytes, Parquet 93,409 bytes, and snapshots
  6,765,060 bytes at that point. These are bounded local measurements.
- A separate 60-second paced run generated 300 child executions and 602 raw
  lifecycle records. All 602 reached staging exactly, with no duplicates; total
  check duration including drain was 62.65 seconds. Five collector-generated
  backups were present by the end of acceptance. All 1,308 lifecycle records
  from the bursts/outages/soak plus the 11 security records were verified in both
  Parquet and reopened DuckDB. The final database had 1,335 records; a retry
  inserted zero. Overlapping snapshots occupied 17,684,008 bytes, Parquet
  242,715 bytes, and native DuckDB 11,284,480 bytes. This illustrates snapshot
  duplication cost; it does not establish a daily disk budget.
- Actual `ENOSPC` was produced inside a disposable 16 MiB tmpfs, not by filling
  the host disk. Import failed while the filesystem was full; the completed
  source and an existing sentinel table survived. After removing only the test
  filler, retry inserted one row and the next retry inserted zero duplicates.
- The isolated UI health endpoint returned `ok` against the persistent test
  store. One post-check memory sample was Tetragon 90.7 MiB, Vector 87.2 MiB,
  Juice Shop 101.3 MiB, and UI 34 MiB, within unchanged container limits. No OOM
  flags or automatic restarts were observed. This is a health check, not new
  visual UI acceptance.

The actual-full-filesystem test is opt-in because it requires a safely bounded
mount. After building the local test image, its complete suite was run with:

```sh
docker run --rm --memory 512m --cap-drop ALL \
  --security-opt no-new-privileges:true --tmpfs /bounded:rw,size=16m \
  --env BOUNDED_TEST_FILESYSTEM=/bounded \
  --mount type=bind,source="$PWD",target=/workspace,readonly \
  --workdir /workspace --env PYTHONPATH=/workspace \
  runtime-visibility-m5-live-ui python -m unittest discover -s tests -v
```

The test independently rejects filesystems larger than 16 MiB and writes only
inside its own temporary directory. Without that environment variable, the
normal suite skips the real-exhaustion case and still runs injected failure
and process-crash checks. The image now includes the offline retention CLI;
use it only with the UI/importers stopped, and preview before explicit apply.

**Acceptance boundary:** staging uses explicit manual TTL maintenance below;
there is no automatic cleanup or hard disk quota. Bounded rotation/outage/crash
checks do not prove host-power-loss durability, recovery beyond source retention,
or long-duration production capacity.


All isolated acceptance containers were stopped after these checks; their
volumes were preserved. Local harnesses and evidence remain outside Git at
`/private/tmp/runtime-visibility-m5-live.3Dvbhq/`. The 60-second paced run is a
bounded soak, not proof of sustained production capacity. Existing Desktop
telemetry volumes were left untouched.

## Seven-day staging TTL

The lab uses a manual seven-day inactivity TTL instead of continuous staging
coordination. Staging is a temporary ingestion buffer: a matching file inactive
for more than seven days may expire even if it was never imported. Import data
you want to retain before that deadline. This TTL does not remove already imported
DuckDB rows, snapshots, or Parquet; use the separate offline datastore retention
command for those.

From the repository root, preview first:

```sh
python3 scripts/retain_staging.py --desktop
```

The command finds Vector's named data volume through Compose, verifies a local
`python:3.12-slim` helper image is available, gracefully stops Vector and the UI
if running, previews candidates, and restores only the previously running services.
It never stops Tetragon. If the helper image is absent, make it available before
maintenance, or pass `--image` with an existing Python image. No pull occurs during
maintenance. Use `--project NAME` and repeated `-f FILE` options for a custom stack;
omit `--desktop` for the native Linux Compose setup.

After reviewing the preview, explicit apply permanently removes expired files:

```sh
python3 scripts/retain_staging.py --desktop --apply
```

Only regular `events-YYYY-MM-DD.jsonl` files directly inside Vector's runtime
staging and separate `agent-traces` directories qualify. The helper reports each
stream separately and skips the trace directory when absent. Run maintenance
between agent runs; OTLP clients have bounded retries rather than durable queues. Expiry uses filesystem modification time, not the date in the
filename or event timestamps; late writes keep an old-named file recent. Files
exactly seven days old are retained. Symlinks, directories, unrelated files, raw
collector logs, and Vector checkpoints are untouched.

Run only when no other importer or maintenance process is using staging. The
wrapper coordinates this project's Vector/UI containers; it cannot stop arbitrary
host readers or a second deployment sharing the volume. Do not invoke its internal
offline helper against a running writer. Do not start services concurrently with
maintenance. On ordinary failure it attempts to restore the previously running
services; if the host or wrapper is killed, inspect and restart them manually.

Processing pauses during preview/apply, while Tetragon continues writing retained
raw logs. Keep maintenance short: recovery depends on source retention. Cleanup is
manual, not scheduled, and seven days is an age limit, not a disk-size bound.
Check fresh pipeline events after maintenance. Deliberately expiring unimported
staging is accepted data loss under this lab's retention policy.

### TTL acceptance — 2026-12-06

On the isolated `runtime-visibility-m5-live` project, preview listed one 232-byte
fixture inactive for eight days without deleting it. Apply deleted only that
fixture. A recent matching staging file and a checkpoint sentinel retained their
SHA-256 fingerprints. All six actual Vector checkpoint fingerprints survived;
positions advanced normally and never decreased. Both commands restored Vector
and the UI to running state. The fixture deletion used only isolated test data.

A fresh post-cleanup probe produced 11 original records (2 process, 8 file checks,
1 TCP attempt), all matching staging, Parquet, and reopened DuckDB; reimport
inserted zero rows. The Linux suite passed all 36 tests in 15.82 seconds with
the bounded 16 MiB filesystem-full case enabled. Two TTL tests cover preview,
strict age boundary, late-written old filenames, unrelated files/checkpoints,
symlinks/directories, repeat apply, and restarting services after helper failure.

All isolated containers were stopped afterward; their volumes and local evidence
remain at `/private/tmp/runtime-visibility-m5-live.3Dvbhq/`, including
`ttl-preview.json`, `ttl-apply.json`, `ttl-verification.json`,
`ttl-container-tests.log`, and `ttl-store-summary.json`. Existing real telemetry
volumes were untouched. This closes M5 for the agreed manual local-lab retention
contract; no automatic scheduler, quota, or production delivery guarantee is added.
