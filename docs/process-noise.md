# Workload discovery and process telemetry

## Current Docker path

M6 replaces manually refreshed container IDs with native Docker Engine inventory
and lifecycle events. Start the `discovery` service with the stack. All container
execution/exit events with an exported ID prefix of at least 12 characters reach
normalized console output, staging, and counters, even when metadata is missing.
Host lifecycle records without such identity remain in raw Tetragon logs. File,
network, and other event routing is unchanged.

```text
Tetragon raw events → Vector normalization → container lifecycle staging
Docker Engine inventory + events → discovery → atomic metadata snapshot
                                  ↓ read-only mount
                         UI / DuckDB query-time attribution
```

Retaining all container lifecycle evidence intentionally increases volume compared
with the old single-container filter. This includes collector, discovery, UI,
health-check, and runtime helper processes when they have a container identity.
Keep low-cardinality metrics and measure storage growth; use UI project/service
selection to focus investigations rather than discarding unknown instances.

## Native metadata and identities

Discovery uses the Docker SDK's Engine API: an inventory on startup and every
30 seconds, plus container lifecycle events between inventories. It exports only
container ID, name, state, daemon/host identity, existing Compose project/service
labels, last observation, and deletion time. Environment variables, arbitrary
labels, mounts, and credentials are not exported. This is metadata discovery,
not application instrumentation or per-container registration.

- Instance: Docker daemon identity plus full container ID.
- Logical workload: daemon identity plus native Compose project/service labels.
- Process: existing host plus Tetragon execution identity; never PID alone.
- Standalone containers: discovered by instance; logical workload stays unknown.

The UI joins by exact collector host name and unambiguous container-ID prefix.
A collision stays `ambiguous`; no match stays `unmatched`. Inspect All workloads
or Unattributed rather than assuming an empty selected-service view means no
activity. Replacing containers and replicas share a logical service without
refreshing an environment file or recreating Vector/UI. Set
`MONITORED_COMPOSE_PROJECT` to change the default investigation scope from this
stack's project. Set `MONITORED_COMPOSE_SERVICE` to narrow it to one service.
These are UI filters, not discovery registration.

## Lifecycle, health, and limits

Discovery publishes `/metadata/docker.json` atomically on a dedicated named
volume. The UI reads it without Docker access and refreshes metadata/status every
10 seconds while open. Imports remain manual. Attribution is a mutable query-time
view; original normalized events, Parquet, event IDs, and raw Tetragon records are
unchanged. Late metadata can resolve previously unmatched events.

Deleted-instance metadata is retained for seven days after deletion is observed.
It survives discovery restarts on the metadata volume. Older historical events
may become unattributed after metadata expires. Inventory retains existing
stopped containers. Changing the Docker daemon behind a metadata volume is
rejected; use a separate volume. Collector hostname must equal Docker's node name
(the verified Desktop value is `docker-desktop`); mismatches stay unmatched.

A disconnected watch or failed API call is unhealthy. Inventory older than
65 seconds is stale even if the process died before publishing a disconnection.
Cached mappings remain usable but the UI warns that current coverage is uncertain.
Graceful shutdown explicitly marks the watch disconnected. Docker retains limited
event history: reconciliation recovers surviving instances, but a container
created and destroyed entirely during a long outage may have no metadata.
Its available container events are still staged and visible as unmatched.
Discovery does not guarantee kernel-event delivery or all executable coverage.

Only discovery mounts the Docker socket. The service makes metadata read calls,
but the socket itself grants powerful daemon access; mounting it read-only would
not make API requests read-only. Keep it away from Vector/UI. A constrained API
proxy is future deployment hardening, not an implemented authorization boundary.
The service has a 128 MiB limit; watch input queues are bounded. Resource pressure
can block event processing and eventually exceed Docker's replay window.

## Known assumption: manually maintained container identity

Historical behavior before M6: `scripts/select-workload.py` wrote one current ID
into an environment file; replacement silently excluded new lifecycle events.
That script remains for legacy deployments, but is unnecessary and unused by the
current Compose stack. Existing old records are retained. Kubernetes-native
list/watch and controller/service-account context remain deferred pending a
local Kubernetes environment; Docker discovery does not fulfill that gate.

## Dashboard lifecycle semantics

Process rows are grouped by host plus execution ID; execution/exit become one
row with executable, parent, arguments, start/end times, duration, and exit status.
Reused PIDs and hosts do not merge. Missing execution IDs use distinct event IDs.
No exit observed does not prove that the process is still running. Exit-only rows
remain identifiable, and missing status is null. Lifecycle filtering uses the
last observed record; counters count original records, so exec and exit count
twice while appearing as one row. Read `security_events` for native metadata and
attribution; the original `process_lifecycles` view retains its existing schema.

## Historical validation before M6

The following records the prior single-container deployment and its storage
regressions; it is not current discovery acceptance.


The pinned Vector configuration and 16 transform tests pass. The container test
suite passes all 26 tests, including lifecycle pairing, PID reuse, cross-host and
missing identities, exit-only records, duration/status semantics, workload UI
defaults, and the existing ingestion/query tests. Live validation confirmed
selected-workload execution/exit retention, raw-only host events, unchanged
file/network delivery, and the grouped UI. The dashboard imported another
21,858 records, bringing the database to 50,418 records, and displayed the fresh
probe executions paired with their exits. See the current milestone evidence.

The first wide grouping query exhausted the 128 MB query budget on the existing
7,969-record capture. The final query groups typed identities/event IDs first,
then limits the dashboard to 200 identities before loading JSON details. Both
selected- and all-workload tables pass against a private copy of that capture
under the same limit, and a synthetic 8,000-identity/long-argument regression
test passes. Container and engine limits were not raised. SQL queries remain
subject to the normal memory/time limits; narrow large investigations by
workload/time and project the fields needed.

Live UI import also exposed existing wide-row validation/insertion OOMs on
55.9 MiB and 66 MiB historical batches. Narrow row-position deduplication avoids
sorting wide payloads before native insertion. Those real 18,443- and
21,786-record batches pass in isolation at the existing 256 MB limit.
The user selected bounded validation instead of a larger memory budget.
Validation now checks row counts and compares complete typed-row SHA-256
fingerprints in ranges of at most 512 rows, including positions and duplicate
occurrences. The synthetic 16,000-row/long-argument regression and retry pass;
tests also reject metadata changes beyond the first range, reordered rows, and
extra/missing rows. No history was discarded and no memory limits were raised.
Row width and the remaining conversion/import operations can still exhaust the
budget; see [ingestion limits](datastore-ingestion.md#verification-and-limits).

## Docker discovery acceptance — 2026-12-13

On Docker Desktop ARM64 (`7.0.14-linuxkit`), isolated project
`runtime-visibility-m6-live` used fresh raw/staging/datastore/metadata volumes.
The repeatable probe is:

```sh
python3 scripts/verify-discovery.py --desktop
```

Start the full lab including the UI first. The probe creates a uniquely named
throwaway Compose workload, scales it to two replicas, and replaces only those
test containers. It temporarily stops discovery/UI, restores them in `finally`,
and removes its own probe workload/network. It never deletes telemetry volumes.
Do not run a separate importer or start maintenance during this test.
`--project`, repeated `-f`, and `--evidence-dir` support isolated overrides.

Verified results:

- Two replicas and their two replacements were discovered without ID refresh,
  custom labels, or application registration. All four shared one logical service
  key. Deleted-instance history survived discovery restart.
- A standalone short-lived container (100 ms application delay, plus runtime
  startup) was observed through create/start/die/destroy and retained as deleted.
- Five unique process markers produced both execution and exit observations,
  including one generated with discovery stopped. All ten records were matched
  to the expected native service in reopened DuckDB. File/TCP probes still
  produced their expected categories. Import retry inserted zero records.
- The stopped discovery service reported unhealthy, cached attribution survived,
  and discovery reconnected after restart without recreating Vector or workloads.
  Unit/UI tests also cover stale inventory, missing metadata, late attribution,
  ambiguous prefixes, cross-host mismatch, and preserving original events.
- All 40 Python/UI tests passed, including the existing real bounded-disk-full
  case. All 16 pinned Vector tests passed. Updated process acceptance retained
  both Juice Shop and the container-identified Desktop helper with exact original
  records; metric labels remained exactly host/event type.
- Final replica creation-to-observation took about 0.48 seconds in one local
  sample; it includes container startup and is not a latency guarantee. One
  resource sample was discovery 26.1 MiB/128 MiB, Vector 64.8 MiB/128 MiB,
  Tetragon 199.6 MiB/256 MiB, UI 33.4 MiB/512 MiB. No limits were raised.
  The last sampled capture had 557 process, 16 file, and 2 network records;
  infrastructure is included. This is not a before/after throughput benchmark.

Evidence remains outside Git in
`/var/folders/ql/3_k62qj12s5djqktwwbs6py80000gn/T/runtime-visibility-m6-live-93aohreq/final/`.
Kubernetes was explicitly deferred by the user; no local context was configured.
Docker daemon/network outages and production-scale metadata volume were not
stress-tested; the live outage check stops/restarts discovery itself.

The isolated acceptance stack was stopped after validation; telemetry/metadata
volumes were preserved, and the disposable probe workloads/networks were removed.
Existing Desktop telemetry volumes were untouched.
