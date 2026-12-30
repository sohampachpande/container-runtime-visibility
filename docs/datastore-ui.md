# Local query dashboard

The optional `datastore-ui` container runs Streamlit 1.50.0 and embedded DuckDB
1.4.1. DuckDB is a library in this container, not a service running inside
Vector. The original host-side importer remains usable for separate captures.

```text
Vector container
  → vector-data volume: /var/lib/vector/staging/*.jsonl
      → read-only mount in datastore-ui: /source/staging/*.jsonl
          → Import latest: immutable complete-line snapshots
              → Parquet batches → events.duckdb → charts / events / SQL
                 all stored on the UI's own datastore-data volume
```

Vector owns its staging files and checkpoints. The UI reads runtime staging and agent-traces
subdirectories; its mount of the existing volume is read-only. It has no Docker
socket, host PID namespace, or Tetragon privileges. The UI is the only process
that owns this native database. A shared process lock serializes imports and
queries, including requests from multiple browser sessions. Do not run another
importer process against this database while the UI is running.

This follows [DuckDB's single-process read/write model](https://duckdb.org/docs/stable/connect/concurrency).
Sharing JSONL inputs between containers is suitable here; sharing a mutable
DuckDB file between independent writers/readers would need different ownership.

## Start on Docker Desktop

Run from the repository root. The `ui` profile keeps the extra service optional;
ordinary Compose startup starts the telemetry services; add `compose.demo.yaml` for Juice Shop.

```sh
docker compose -p runtime-visibility-desktop \
  -f compose.yaml -f compose.desktop.yaml -f compose.demo.yaml up --detach tetragon juice-shop
docker compose -p runtime-visibility-desktop \
  -f compose.yaml -f compose.desktop.yaml -f compose.demo.yaml --profile ui config --quiet
docker compose -p runtime-visibility-desktop \
  -f compose.yaml -f compose.desktop.yaml -f compose.demo.yaml --profile ui \
  up --detach --build discovery vector datastore-ui
```

Open [the dashboard](http://127.0.0.1:8501) and choose **Import latest**.
It reads the existing staging files; Vector does not need to stop. To generate
new controlled activity first, run:

```sh
docker compose -p runtime-visibility-desktop \
  -f compose.yaml -f compose.desktop.yaml -f compose.demo.yaml exec -T juice-shop \
  /nodejs/bin/node < scripts/probe-security-events.js
```

The application stays bound to loopback. It has no application authentication
and is intended for a trusted local developer. Do not expose it publicly.
Process arguments, file paths, and original events can contain sensitive data.

## Explore and query

- **Import latest** adds runtime records and OTLP spans, deduplicating by
  event ID or trace/span IDs respectively. Repeated inputs do not duplicate native table rows.
- **Container** defaults to all existing Docker instances in the stack's Compose
  project. Set `MONITORED_COMPOSE_SERVICE` to narrow the list and Explore views
  to one service. Exited containers still in Docker remain selectable.
  Removed instances stay in discovery history for attribution and can be
  investigated with SQL. Without a project setting, **All containers** and
  **Unattributed evidence** expose broader or unmatched evidence. Explore has
  **eBPF Runtime Events** and **APM** tabs. The top-level **Lab** uses SQL
  to select its scope across imported runs; Explore filters do not apply. The
  category filter affects only **eBPF Runtime Events**.
  Time windows are relative to the latest imported event or span for that
  container, so old captures stay useful. Discovery health refreshes every
  10 seconds; choose Import latest to refresh evidence. Times are UTC.
- **APM** lists up to 100 traces and 200 spans per selected trace, with
  duration, tool/model request counts, errors, waterfall, and original JSON.
  Simulated model requests are labeled. Span attribution requires an unambiguous
  Docker identity; container co-location does not prove span-to-kernel causality.
  See [the agent demo](agent-demo.md#container-investigation-dashboard).
- **Lab** provides editable SQL over `correlated_events` across eligible
  traces. Each row carries its trace, container, and host; filter these in SQL.
  Rows require one root span and an unambiguous workload identity and represent
  candidate evidence during that run, not proof of causation. Choose a shipped template for file-only tools making TCP attempts,
  fake-secret permission checks, all correlated events, or process links and
  ancestry, including the SQL that derives the process links. Each template keeps
  its own draft while the browser session is active. The table and row count
  reflect the submitted query. Save a named query with its current result snapshot
  in the datastore volume. Saved queries can be loaded into the editor. Older
  snapshots retain their original trace ID.
  Snapshots contain at most 500 rows and remain separate from telemetry retention.
- Category counts, an event timeline, and top TCP destinations summarize the
  selection. The timeline shows at most 500 time/category groups; the table
  shows the latest 200 matching file/network/other events. The process table
  combines execution and exit into lifecycle rows keyed by host/execution ID.
  Select a row for the full original records. No exit observed does not mean
  the process is still running; missing exit status remains null. See
  [lifecycle semantics and workload refresh](process-noise.md).
- **SQL** runs one read-only `SELECT`, with up to 500 returned rows and a
  five-second execution timeout. SQL has its own filters; Explore filters do
  not apply. File/network access and automatic extension loading are disabled
  for query connections. Database mutations and multiple statements are rejected.

The flattened `security_events` view exposes common fields and verified details:
`event_time`, `category`, `event_type`, `host_name`, `process_exec_id`,
`container_id_prefix`, `executable`, `arguments`, `file_path`, `permission_mask`,
`permission_result`, `destination_ip`, `destination_port`, `socket_state`,
`event_id`, and `normalized_event`. Query-time metadata adds `discovered_container_id`,
`container_name`, `compose_project`, `compose_service`, `workload_key`, and
`attribution` (`matched`, `unmatched`, or `ambiguous`). Metadata refreshes never
rewrite original events. See [discovery limits](process-noise.md).

```sql
SELECT destination_ip, destination_port, count(*) AS attempts
FROM security_events
WHERE category = 'network'
GROUP BY destination_ip, destination_port
ORDER BY attempts DESC;
```

File records are permission-hook observations, potentially repeated or for
directories; a return value of zero does not prove a completed read. TCP records
are outbound attempts, not established sessions or transferred bytes. The
Node.js/probe-path collection boundaries still apply. For older version-1
captures, known execution/exit transport types appear under `process`; other
missing categories remain `other`. Original stored records are unchanged.

## Snapshot boundaries and tradeoffs

Vector appends one event per newline. Each import opens a staging file, records
its initial byte size, copies complete newline-terminated records within that
boundary, and publishes an immutable snapshot on the UI volume. A trailing
partial record waits for the next import. New appends after the boundary also
wait. Ordinary truncation/replacement detected during capture fails the import;
the source files must retain Vector's append-only behavior.

The existing importer then validates this completed snapshot, atomically
publishes Parquet, and transactionally inserts records with a batch ledger.
OTLP spans are inserted directly into native tables with their original JSON,
using a separate snapshot ledger; they do not pass through runtime Parquet.
Malformed complete rows fail instead of being silently skipped. Imports are
transactional per file, not across every file in one button click; earlier
completed batches remain if a later file fails. Retry is duplicate-safe.

This explicit snapshot step replaces the stop/flush/copy boundary for the UI
workflow. It does not make arbitrary active files safe for the batch CLI.
The original [host-side ingestion instructions](datastore-ingestion.md) still
require completed captures.

The small implementation copies the complete prefix again after a file grows.
Unchanged snapshots reuse their content-digest filename, but growing inputs
produce overlapping snapshots and Parquet batches. This costs CPU and disk;
use manual imports for this lab, not frequent unattended polling. It does not
provide live tailing, automatic expiry, a disk quota, or power-loss durability
guarantees. Incremental immutable batch publication is the next step if manual
snapshots become costly.

The service has a provisional 512 MiB container limit; query connections use
one DuckDB thread and a 128 MB engine limit. Existing conversion uses its own
256 MB engine limit. These limits are not total process-memory guarantees.
The optional service is for Desktop; remeasure available RAM before enabling
it on the small GCP VM. No cloud resource size is changed.

## Stop and preserve data

```sh
docker compose -p runtime-visibility-desktop \
  -f compose.yaml -f compose.desktop.yaml -f compose.demo.yaml --profile ui stop datastore-ui
```

Stopping or recreating the container preserves `datastore-data`. Do not use
`down -v` if you want to retain the database, snapshots, Parquet, and existing
telemetry volumes. Offline retention is available after stopping the UI; see [retention and disk budget](datastore-ingestion.md#offline-retention-and-disk-budget). Staging uses a separate [manual seven-day TTL](datastore-ingestion.md#seven-day-staging-ttl), which pauses Vector and the UI during preview/apply.

## Verification

On Docker Desktop ARM64, 2026-10-28:

- The optional Compose profile builds and starts without changing the running
  collector, Vector, or Juice Shop services. The UI health check passes.
- All 18 tests pass in the built image: existing importer tests, immutable
  prefix snapshots, partial-tail deferral, growth/retry/reopen behavior, all
  category fields, read-only/file-access restrictions, row caps, a real query
  timeout with a successful following query, and Streamlit import/SQL actions.
- A fresh security probe reached the UI via the shared volume: 8 file checks
  and 1 TCP attempt appeared alongside process records. Data survived UI
  container recreation. The UTC timeline, category filter, and event table
  were inspected in the browser.
- One memory sample was about 125 MiB for the UI, within its 512 MiB limit.
  Vector, Tetragon, and Juice Shop remained within their existing limits.

Run the complete suite with the built image and a read-only repository mount:

```sh
docker run --rm --memory 512m --cap-drop ALL \
  --security-opt no-new-privileges:true \
  --mount type=bind,source="$PWD",target=/workspace,readonly \
  --workdir /workspace --env PYTHONPATH=/workspace \
  --env PYTHONDONTWRITEBYTECODE=1 \
  runtime-visibility-desktop-datastore-ui \
  python -m unittest discover -s tests -v
```

These checks do not establish sustained ingestion capacity, full-disk behavior,
power-loss recovery, multi-host access, or a deployment suitable for public use.


On 2026-12-06, an isolated rebuilt image passed the 34-test Linux suite with the
bounded full-filesystem case enabled. Its UI health endpoint passed against a
persistent test database containing exact live probe records. The image includes
`scripts/retain_events.py` for offline maintenance; stop UI/importers before
mounting its datastore into a one-off maintenance container. These checks do not
claim new visual UI acceptance. See [the live storage evidence](datastore-ingestion.md#live-storage-acceptance--2026-12-06).
