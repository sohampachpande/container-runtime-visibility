# Milestones

## Product goal and roadmap

Build a security investigation tool that combines eBPF runtime signals with
Langfuse traces or instrumented agent-application traces. An investigator should
be able to follow an agent run and its tool calls alongside observed process,
file-permission, and outbound TCP activity, inspect the supporting evidence,
and understand unexpected behavior and visibility gaps in one place.

Application traces describe reported application activity; kernel observations
provide independent runtime evidence. Correlation must show its basis and
uncertainty rather than treating temporal proximity as proof of causation.
The tool observes, investigates, and produces findings; enforcement is out of
scope. Raw prompts, tool payloads, file contents, and credentials are excluded
by default.

Milestones 1–4 retain their historical evidence below. Milestone 5 is complete
for the bounded local-lab scope and manual TTL agreed below; milestones 6–10
are tracked below: M6 Docker discovery is implemented; Kubernetes validation
was deferred by the user on 2026-12-13. M7 is complete for the deterministic
Docker demo. M7.5 broadens monitoring coverage and remains open alongside initial
M8 SQL investigations. Complete one agreed
step at a time. Docker Desktop remains the primary environment;
Docker-native discovery comes first, followed by local Kubernetes discovery
validation; production Kubernetes packaging and shared database serving are deferred.

## Milestone 1: Docker OOM debugging demo — complete

The demo Python service runs in a container with a 64 MiB memory limit. A 1 GiB allocation request causes the Linux kernel to kill the process.

**Verified evidence**

- Application logs show allocation progress until termination.
- Docker reports OOMKilled=true and exit code 137.
- Docker reports an applied memory limit of 64 MiB.

See [the debugging workflow](../archive/oom/debugging-workflow.md).

## Milestone 2: Linux test environments

The project was cloned to a Raspberry Pi 5, where Docker Compose reproduced and
diagnosed the memory-constrained OOM kill. See [the Raspberry Pi setup](../archive/oom/linux-host-setup.md).

**Raspberry Pi status**

1. Docker Compose starts the demo service.
2. The health endpoint responds successfully.
3. The 1 GiB allocation request reproduces the OOM kill.
4. The cgroup v2 memory controller is enabled with cgroup_enable=memory.
5. The running Raspberry Pi kernel does not expose BTF:
   `CONFIG_DEBUG_INFO_BTF` is unset and `/sys/kernel/btf/vmlinux` is absent.

The Pi remains useful for the Docker OOM demo but is not the current Tetragon
test host.

**GCP collector test host — verified**

1. Terraform provisions an Ubuntu 24.04 `e2-micro` VM in `us-west1-b`.
2. The running kernel exposes `/sys/kernel/btf/vmlinux` and enables
   `CONFIG_DEBUG_INFO_BTF=y` and `CONFIG_DEBUG_INFO_BTF_MODULES=y`.
3. The host uses cgroup v2 with the memory controller enabled.
4. IAP SSH and passwordless sudo work.

See [the Terraform lab setup](../archive/terraform/README.md).

**Preflight result**

The BTF, cgroup, process-exec tracepoint, and OOM tracepoint checks pass. The
installed GCP kernel tools do not include a usable `bpftool` binary, so its
feature probe is unavailable on this Ubuntu image. This is not a blocker for
Milestone 3: Tetragon startup is the functional check that its CO-RE programs
can load on this host.

## Milestone 3: eBPF event pipeline and process execution

Deploy Tetragon as the host-level collector described in [the eBPF collector design](ebpf-collector.md). Its first event source is process execution.

**Success criteria**

1. Tetragon starts successfully on the GCP Linux host.
2. A process execution produces one Tetragon JSON event with host PID, process name, and cgroup identity.
3. The event is written to the collector's JSON output stream.

**Implementation status — partially verified on 2026-10-25**

The [Tetragon guide](tetragon.md) and
[`config/tetragon/tetragon.conf.d/`](../config/tetragon/tetragon.conf.d/)
provide pinned package installation, local JSON export with log rotation, and
a live host-process probe.

1. Installed Tetragon and tetra `v1.7.0` from the upstream amd64 package after
   verifying its SHA-256 checksum. Bundled `bpftool v7.3.0` is usable at
   `/usr/local/lib/tetragon/bpftool`; the Ubuntu wrapper remains unusable.
2. The `__base__` BPF sensor loaded on kernel `7.0.0-1014-gcp`. The service is
   enabled on boot and running with zero automatic restarts. A deliberate
   restart applied the loopback health endpoint configuration.
3. After that restart, measured service memory was about 57 MiB, with a 132 MiB
   peak; host available memory was about 449 MiB. These are point-in-time
   observations, not a capacity guarantee for the demo and Vector together.
4. A fresh `/usr/bin/sleep 60` execution at `2026-10-25T17:48:56Z` produced a
   `process_exec` JSON record with PID `4268` and flags `execve clone`. The PID
   and executable matched the live process under `/proc`. The earlier startup
   probe was flagged `procFS` and was excluded as proof of new execution.
5. The JSON export is root-readable at `/var/log/tetragon/tetragon.log`. The
   matching raw probe record is retained only on the VM at
   `/var/log/tetragon/m3-probe.json`. gRPC uses a Unix socket and the health
   endpoint listens on `127.0.0.1:6789`.

**Remaining gap**

The captured execution record has no cgroup field. Its host cgroup membership
was independently checked through `/proc/4268/cgroup` while the process was
alive, but a `/proc` lookup alone does not satisfy criterion 2. Choose an
enrichment approach from the actual schema before completing this milestone.
The Vector pipeline is tracked under Milestone 4. The Docker probe below verifies native container
identity, but still does not export a raw cgroup field.

**Docker attribution probe — verified on 2026-10-25**

1. Built the Python Dockerfile (now `archive/oom/test-app/Dockerfile`, originally
   `demo-app/Dockerfile`) as `runtime-visibility-demo-app:m3`
   and started `demo-app-m3` with a 64 MiB limit and port 8080 bound to loopback.
   Docker Compose is unavailable on this VM, so the test used Docker directly.
   The health endpoint returned `ok`; no OOM request was made.
2. The application startup event at `2026-10-25T17:58:59Z` identified host PID
   `4707`, `/usr/local/bin/python`, arguments `app.py`, and `in_init_tree: true`.
3. A `docker exec` probe at `2026-10-25T17:59:28Z` identified host PID `4851`,
   `/bin/sleep`, arguments `120`, and `in_init_tree: false`.
4. Both events included `process.docker: c1813a7ce3b4031489d42bb553af5ad`, a
   prefix matching Docker's full container ID. Docker confirmed the host PIDs;
   `/proc/<pid>/cgroup` confirmed both processes belonged to that container's
   `docker-<full-container-id>.scope` cgroup.
5. Native container identity therefore works without custom enrichment. Neither
   event contains a raw cgroup ID/path or a human-readable container name.
   The matching raw records remain only on the VM at
   `/var/log/tetragon/m3-container-probe.json`.

**Juice Shop workload switch — verified on 2026-10-25**

1. The default `compose.yaml` now selects `bkimminich/juice-shop:v20.3.0`,
   loopback port 3000, and a 384 MiB memory limit. The Python exercise remains
   available separately through `archive/oom/compose.yaml` with its 64 MiB limit.
2. On the VM, stopped `demo-app-m3` and started `juice-shop-m3` using equivalent
   Docker CLI settings because Compose is not installed. HTTP `/` responded
   successfully, `OOMKilled=false`, and measured container memory was about
   136 MiB. Host available memory was about 245 MiB; no VM resize was made.
3. The raw Tetragon log contains a startup event at `2026-10-25T18:23:53Z` for
   host PID `5638`, `/nodejs/bin/node`, arguments `/juice-shop/build/app.js`,
   effective UID `65532`, and `in_init_tree: true`. Its `docker` prefix
   `2118c7fcf4cda7e96eb5baba0ebad80` matched Docker's container ID; the live
   `/proc/5638/cgroup` path independently confirmed membership.
4. Tetragon remained active with zero automatic restarts. The raw cgroup
   export gap remains; no custom tracing policies or Vector pipeline were
   added by this workload switch.

## Milestone 4: Vector event pipeline

Route Tetragon events through Vector and derive low-cardinality event-rate metrics.

**Success criteria**

1. Vector receives structured events from Tetragon.
2. Vector outputs normalized events and an event-rate metric.
3. Metric labels exclude high-cardinality fields such as PID and raw file paths.

**Implementation status — initial pipeline verified on 2026-10-25**

[`config/vector/`](../config/vector/) contains the file source,
execution/exit normalization, bounded console output, an event counter, and
inline transform tests. [The Vector guide](vector.md) describes deployment and
live acceptance checks.

1. Deployed `timberio/vector:0.60.0-alpine` as `vector-m4`, with a 128 MiB
   limit, one worker, a read-only Tetragon log-directory mount, persistent read
   checkpoints, and loopback port 9598. No new APT packages were needed.
2. Vector configuration validation and all four transform tests passed.
   The tests cover process execution, exit status preservation, malformed JSON
   rejection, and metric-label isolation.
3. Fresh host execution and exit records for PID `7362` (`/usr/bin/sleep`),
   plus a Juice Shop Node.js execution for PID `7383`, were matched between
   Tetragon's raw file and Vector's normalized output. The complete `tetragon`
   object equaled the original event in each case. Container identity matched
   Docker's ID prefix and the live host cgroup.
4. The execution counter increased by 9 and the exit counter by 10 during the
   probe window, which included host background activity and verification
   commands. Labels were exactly `event_type` and `host`, excluding PIDs,
   paths, arguments, and container IDs.
5. Measured Vector container memory was about 13 MiB within its 128 MiB limit;
   Juice Shop used about 112 MiB and the host had about 248 MiB available.
   Both containers were healthy, and Tetragon had zero automatic restarts.

The exported metric is `runtime_events_total`, a counter suitable for deriving
event rates. A Prometheus scrape and `rate(runtime_events_total[1m])` query have
not yet been validated; no standalone per-second rate series is emitted.
Read-checkpoint recovery and log-rotation behavior also need operational
testing before relying on delivery guarantees. Raw cgroup enrichment remains
deferred from Milestone 3.

**Root Compose packaging — verified on 2026-10-25**

The root `compose.yaml` declares the three separate Tetragon, Vector, and
Juice Shop containers, replacing the standalone Vector Compose definition.
It retains the host log directory and external `vector-m4-data` checkpoints,
and adds privileged host access for the pinned Tetragon image. The
[Compose guide](../archive/docs/compose.md) documents the finalized setup and commands.
Installed Ubuntu's `docker-compose-v2` version
`2.40.3+ds1-0ubuntu1~24.04.1`, validated the root file, and passed all four
Vector tests through Compose. The three pinned containers are running, and
Tetragon's base sensor loaded successfully with exactly one collector process.

The repeatable `scripts/verify-pipeline.py` check matched fresh host execution
and exit events for PID `11020` and a Juice Shop execution for PID `11040`,
including exact raw-event preservation, host name, Docker identity prefix,
and live cgroup membership. Counter increments were verified with only
`host` and `event_type` labels. A subsequent root `docker compose up --detach`
was repeatable without recreating services.

The services had no OOM kills or automatic restarts, and Juice Shop HTTP
readiness passed. Measured memory was about 65 MiB for Tetragon, 23 MiB for
Vector, and 108 MiB for Juice Shop, leaving about 275 MiB available on the VM.
The existing external checkpoint volume was retained. Full restart/checkpoint
recovery, rotation behavior, and a Prometheus rate query remain unverified.

**Docker Desktop local test — verified on 2026-10-25**

`compose.desktop.yaml` adapts the root stack to the local ARM64 Docker Desktop
VM (`7.0.14-linuxkit`, cgroup v2, readable BTF, about 4 GiB RAM). The privileged
collector loaded its base sensor. The override shares raw events through a
named volume and isolates Desktop checkpoints from the GCP volume.

All four Vector tests passed. The repository acceptance check with `--desktop`
matched Linux VM execution/exit PID `1246` and Juice Shop execution PID `1260`
through raw and normalized events. It verified node `docker-desktop`, the
LinuxKit kernel, live container cgroup membership, and counter increments with
exactly the `host` and `event_type` labels. The VM probe uses a temporary
namespace-entering helper and retains that helper's container cgroup; no macOS
process was used as the observed host probe.

Juice Shop HTTP readiness passed; all containers were running with no OOM
kills or automatic restarts. Measured memory was about 75 MiB for Tetragon,
41 MiB for Vector, and 102 MiB for Juice Shop. See
[the local Desktop guide](docker-desktop.md) for reproducible commands.

## Milestone 5: Security event coverage and searchable storage

**Current status — complete for the agreed local-lab scope, 2026-12-06.**
The user accepted manual seven-day staging TTL instead of continuous retention
coordination. Preview/apply pauses Vector and the UI, expires only staging files
inactive for more than seven days, and restores previously running services.
Unimported expired staging can be lost by design. Datastore retention is separate.
The dated evidence below records the earlier gaps and their resolution; this is
not automatic expiry, a hard disk quota, production-capacity acceptance, or
whole-host power-loss durability.

Collect process execution, sensitive-file access, and network connections through
one shared Vector pipeline, then retain the events in a queryable datastore.
OOM collection is removed from this milestone; the original OOM exercise remains
available separately.
The [datastore decision](datastore.md) selects local JSONL staging, Parquet batch
conversion, and ingestion into native DuckDB tables. ClickHouse is the preferred
next step if continuous ingestion or shared query serving is needed.

**Core path verified on Docker Desktop, 2026-10-27; milestone in progress**

1. Tetragon enabled both observation-only policies. A fresh Node.js probe
   produced execution/exit, file-permission, and TCP-attempt records sharing an
   execution ID and matching Juice Shop's Docker identity. Protected/control
   paths and a non-Node negative probe behaved as configured.
2. Vector's common envelope maps the two policy/hook combinations into file
   and network categories, preserves original JSON, and retains optional null
   context. Pinned-image validation and 11 transform tests passed; the existing
   process acceptance check passed with bounded metric labels.
3. All 11 fresh probe records (2 process, 8 file, 1 network) survived staging,
   Parquet conversion, and native DuckDB with exact original-object equality.
   The completed batch imported 591 records; retry inserted zero duplicates.
   Reopened read-only queries and all four saved SQL investigations passed.
4. Ten offline ingestion tests cover types, raw preservation, optional fields,
   duplicates, malformed inputs, post-publication retry, and transactional
   rollback. The Python dependency list includes `pytz` for timezone-aware
   query results.
5. An isolated pinned Vector test recovered unread records from a retained
   rotated backup and new active file after restart without replaying the
   checkpointed record. Counters retained their value after 65 idle seconds.
6. Measured memory was about 97 MiB Tetragon, 44 MiB Vector, and 118 MiB Juice
   Shop, within existing limits. The 591-record batch took about 115 ms to
   convert/import; one execution-ID query took about 1 ms. These are small
   local measurements, not sustained throughput or capacity evidence.

The milestone remains open for retention/disk-budget cleanup and sustained-load/
crash-recovery acceptance. Collector-driven rotation and full-disk behavior
remain unverified; no automatic ingestion scheduler or expiry exists. The file
scope is the Node.js protected probe prefix, and networking covers Node.js TCP
attempts. IPv6, refused connections, broader executable coverage, and raw cgroup
export remain unverified. See [the raw-event guide](security-events.md) and
[storage evidence and limits](datastore-ingestion.md#verification-and-limits).

**Success criteria**

1. Process execution events identify the current Juice Shop demo workload.
2. Sensitive-file observations include the accessing process, target path,
   operation semantics, and available workload identity.
3. Network observations initially cover outbound TCP connection attempts and
   include process, destination IP/port, and available workload identity;
   distinguish attempts from successful connections.
4. Vector handles all three categories through shared normalization while
   preserving the original event and event-specific payload.
5. The output includes cgroup identity and container identity when available,
   with missing metadata explicitly documented.
6. Fresh events from all three categories pass through local JSONL staging,
   Parquet conversion, and native DuckDB tables, queryable by time, workload,
   and category. Verify persistence, bounded outage recovery, duplicate-safe
   import, rollback, retention, and local resource use.

**Future security coverage**

Additional coverage is chosen after the three categories are validated.
Candidates include inbound connections, UDP activity, and privilege-related
events. Process exit remains part of the existing process lifecycle pipeline.
UI, alert rules, and a custom API follow the initial DuckDB SQL query checks.

An optional [local query dashboard](datastore-ui.md) was added alongside
Milestone 5 on 2026-10-28 at the user's request. It runs DuckDB and Streamlit in
its own container, reads Vector staging read-only, and imports complete-line
snapshots on demand into a separate persistent volume. It supplies category/
workload/time filters, charts, event inspection, and a bounded read-only SQL
editor. The original host batch workflow remains available. This does not
complete Milestone 5's outstanding retention and operational acceptance work.

On 2026-11-01, [process-noise reduction](process-noise.md) added selected-workload
filtering before normalized console/staging/metrics, a Juice Shop dashboard
default, and lifecycle rows grouped by host/execution identity. Raw collector
scope and file/network policy routing remain unchanged; historical data is
preserved. Pinned Vector validation and 16 transform tests pass; all 26 Python/UI
tests pass, including lifecycle pairing and the existing storage guarantees. The updated
live acceptance check passed selected-workload execution/exit retention and
raw-only host probes. Controlled file/TCP probes and execution from a temporary
alternate executable path inside Juice Shop reached staging with exact raw
preservation. No collection-wide executable exclusion was introduced.
The suite includes lifecycle query and wide-batch import regressions.
Both selected/all-workload tables pass on the existing 7,969-row capture at the
original 128 MB query limit. Full-row fingerprint validation and narrow
row-position insertion pass the real 18,443- and 21,786-record batches at the
original 256 MB import limit. After the user selected bounded validation,
512-row comparison ranges also pass the synthetic 16,000-row wide capture and
retry. Tests reject corruption after the first range, row reordering, and
extra/missing records. No memory limits were raised; this bounds validation row
counts rather than guaranteeing every event width or conversion workload fits.
The rebuilt live dashboard revalidated existing staging/Parquet batches and
reported zero new records on retry, retaining all 50,418 database records.

**Additional offline acceptance — 2026-12-06; milestone still in progress**

Manual, preview-first retention now expires native rows and wholly expired
UI-owned capture/Parquet batches after the UI/importer is stopped. A transactional
retention cutoff prevents replay from resurrecting expired rows; active Vector
staging remains untouched. All 33 Python/UI tests pass on macOS ARM64/Python
3.12 with pinned DuckDB 1.4.1, including actual importer SIGKILL before/after
commit, duplicate-safe recovery, interrupted artifact cleanup, and injected
ENOSPC publication/database-open failures. A five-batch synthetic probe imported
10,000 rows and retried each batch without duplicates; measurements and commands
are in [the operational evidence](datastore-ingestion.md#additional-operational-acceptance--2026-12-06).
Docker Desktop's daemon was unavailable. Live collector rotation under load,
complete-pipeline crash recovery, actual full-filesystem behavior, and coordinated
staging retention remain open. The offline checks do not complete Milestone 5.

**Live acceptance follow-up — 2026-12-06; staging retention still open**

An isolated project with fresh volumes loaded both policies and passed the
process acceptance logic and all 16 Vector tests. The rebuilt Linux image passed
all 34 Python/UI tests, including actual ENOSPC on a 16 MiB disposable filesystem
and safe retry. Collector-generated 1 MiB rotation and retained checkpoints
recovered 302 exact records after a graceful Vector outage, then 302 after Vector
SIGKILL and collector restart; both had zero staged duplicates. A 60-second paced
probe recovered another 602 records exactly. All 1,308 lifecycle probe records
and 11 fresh process/file/TCP records matched in Parquet and reopened DuckDB;
retry inserted zero rows. UI health passed. Test containers were stopped and
volumes/evidence preserved; existing telemetry volumes were untouched. See
[the live evidence and limits](datastore-ingestion.md#live-storage-acceptance--2026-12-06).
Coordinated active staging retention remains unimplemented. These bounded checks
do not prove host-power-loss durability or arbitrary outage recovery.

**Staging TTL acceptance — 2026-12-06**

The isolated Docker wrapper preview deleted nothing; apply removed only the
232-byte eight-day-old fixture, retaining the recent file and checkpoint sentinel.
All six actual checkpoint fingerprints survived with nondecreasing positions.
Both operations restored previously running Vector/UI containers. A fresh probe's
11 records (2 process, 8 file checks, 1 TCP attempt) matched through staging,
Parquet, and reopened DuckDB; retry inserted zero rows. All 36 Linux Python/UI
tests passed, including the bounded real disk-full check. Test containers were
stopped afterward and real telemetry volumes remained untouched. See the
[TTL procedure and evidence](datastore-ingestion.md#seven-day-staging-ttl).

## Milestone 6: Native workload discovery and runtime attribution

**Current status — Docker path implemented; Kubernetes deferred, 2026-12-13.**
The user chose to finish Docker discovery first and defer local Kubernetes
validation. The criteria below retain the broader M6 target; Docker completion
does not establish Kubernetes list/watch, owner-chain, service-account, or
multi-node coverage.

Docker inventory and event watching run separately from Vector/UI. Metadata
arriving late can enrich retained container evidence at query time; original
records remain unchanged. This replaces the manual instance-ID filter and
intentionally retains infrastructure container lifecycle activity too. The UI
selects stable native Compose project/service metadata, including old instances
and replicas; ambiguous/unmatched evidence remains accessible. See
[the implementation and limits](process-noise.md).


Discover existing and newly created workloads through platform-native APIs,
without application instrumentation, per-workload registration, or custom labels.
Implement Docker Engine discovery against the existing lab first, then validate
Kubernetes discovery on a local cluster. See [the current manual-selection
failure mode](process-noise.md#known-assumption-manually-maintained-container-identity).

**Success criteria**

1. Docker discovery combines an initial inventory, lifecycle events, and periodic
   reconciliation. Handle reconnects, replacements, and multiple instances;
   limited event history must not be treated as a durable discovery log.
2. Kubernetes discovery uses standard client list/watch behavior for Pods and
   relevant owning controllers, including reconnection and relisting. Inspect
   and reuse pinned Tetragon metadata enrichment where sufficient before adding
   a separate watcher.
3. Retain platform/host identity, instance identity (Docker ID or Pod UID and
   runtime container ID), and process execution identity. Group workloads using
   existing Compose labels or Kubernetes owner references where available.
   Standalone containers/Pods remain discoverable without an invented logical
   application identity. Retain historical mappings for delayed events.
4. Record Kubernetes service accounts as security context, not unique workload
   identity. Discovery uses narrowly scoped metadata access; Vector and the UI
   do not receive Docker socket access by default.
5. New workloads require no manual ID refresh or service recreation. Test
   startup discovery, replacement, replicas, short-lived instances, and API
   outages. Surface stale/failed discovery and ambiguous or unmatched evidence;
   document measured discovery gaps rather than silently discarding evidence.
6. Discovery is distinct from collection coverage: require one functioning
   Tetragon collector per observed Linux node and validate policies against
   intended interpreters and tool subprocesses. Verify attribution and coverage
   with fresh probes, including an unrelated workload, and measure resource use.

**Docker acceptance — 2026-12-13**

Native API discovery passed isolated startup/replica/replacement/short-lived
container checks. Two replicas and two replacements shared one logical service;
five execution/exit marker pairs, including a pair generated during discovery
outage, were attributed in reopened DuckDB without ID refresh. Stopped discovery
reported unhealthy; restart recovered metadata. Original evidence remained
unchanged and repeat import inserted zero rows. All 40 Python/UI tests and all
16 Vector tests passed; process acceptance passed with bounded metric labels.
Resource samples and repeatable commands are in
[the Docker evidence](process-noise.md#docker-discovery-acceptance--2026-12-13).
File/network executable scope remains unchanged. Kubernetes validation, agent
runtime-specific coverage, and broader deployment hardening remain deferred.

## Milestone 7: Instrumented agent and eBPF investigation demo

**Complete for the deterministic Docker demo.** The investigation UI shows
an inferred root execution, observed descendants, and unresolved candidates.
Live model validation moves to M7.5.

The user selected Pydantic AI with native OpenTelemetry instrumentation and
explicitly dropped TLS probing. The demo reads a fixture, fetches local docs, and
runs a fixed analysis subprocess. It pushes spans to Vector over OTLP/HTTP;
trace batches use a separate JSONL path. Langfuse is an optional future backend,
not a prerequisite for this collection step. See [the agent demo](agent-demo.md).

A deterministic TestModel run exercises the real tools without a model API call.
The dedicated agent Python executable and descendants match the observation-only
file/TCP policies. The UI imports both streams and provides a shared container
selector with eBPF and APM tabs. Lab provides SQL over correlated events.
The trace waterfall shows reported timing,
tool calls, simulated model requests, and original spans. Container attribution
is context, not exact span-to-kernel causality. Real model reasoning/provider
traffic is not yet validated.

**Success criteria**

1. Capture trace/run identity, span or observation identity, parent relationships,
   agent/version, tool name, start/end times, and available workload identity.
   Exclude raw prompts, tool arguments/results, and credentials by default.
2. Define an application-to-runtime identity bridge using verified workload and
   process execution identities. Kernel events do not natively contain run IDs;
   workload/time proximity alone remains a candidate association, not causation.
3. Import traces alongside original runtime evidence with source identifiers and
   duplicate-safe retry. Keep missing context explicit.
4. Select one run in the UI and inspect its spans/tool calls alongside process,
   file-permission, and TCP-attempt records. Show the correlation basis and
   uncertain or unmatched events without forcing attribution.
5. Reproduce the single-run demo and verify associations against known actions.
   Document freshness and collection limits; concurrent-run accuracy is a
   Milestone 9 gate, not a claim of this minimal demo.

**Collection-step acceptance — 2026-12-13**

The packaged deterministic Pydantic AI run delivered seven spans to Vector over
OTLP/HTTP with intact trace/span/parent IDs and all three tool spans. Updated
Tetragon policies loaded and retained the agent → shell → ordinary Python chain,
including file and TCP observations from both Python executables. Five lifecycle,
ten file, and three TCP records matched their original raw objects. Unrelated
Python and an out-of-prefix control were excluded from the kprobe policies while
remaining visible in lifecycle collection. Agent instrumentation/content-exclusion
and existing regression tests passed, as did 17 Vector tests. Both runtime and
trace staging use the explicit manual seven-day TTL. See
[reproduction and limits](agent-demo.md#recorded-acceptance--2026-12-13).

The UI adds duplicate-safe span import, container selection, and an OTel waterfall
beside eBPF evidence. The Docker correlation view uses the selected root span's
window and resolved container identity to show runtime candidates and mark
overlapping observed runs or tool spans. Vector adds versioned correlation fields
to staged OTLP batches, with legacy batch support in the importer.
DuckDB can infer a unique root from the resolved container, reported executable,
and observed lifecycle at run start. It follows recorded parent execution IDs
to mark descendants and falls back to container/time evidence when the root
or ancestry is unresolved. Namespace PID matching is deferred. See the
[correlation design](ebpf-trace-correlation.md) for the query and validation.
Regression tests cover container
filtering, original preservation, retries, malformed batches, late/ambiguous
identity, and offline span retention. The demo verified the inferred root and
the recorded agent → shell → Python chain. Broader correlation evaluation
remains in M9.

## Milestone 7.5: Workload demos and monitoring coverage

Exercise several benign agent workflows and determine whether the dashboard
has enough application and kernel evidence to explain their behavior before
designing security detection rules.

| Workflow | What to verify |
| --- | --- |
| Local document review | Tool spans and file permission checks for synthetic inputs and a generated report |
| Local service lookup | Tool spans and TCP attempts for a request to a fixture service |
| Subprocess analysis with a controlled failure | Tool outcome in the trace, observed execution and exit events, and readable parent links |
| Parallel runs in separate Compose containers | Each selected trace shows evidence from its own container |
| One live model run | Confirm a provider response and inspect model and tool spans alongside whatever provider and local traffic Tetragon observes |

Run the deterministic cases first. For the live run, agree on a provider, model,
and spending cap. Use synthetic inputs, pass credentials outside Git, keep the
existing request and tool budgets, and bound provider output. Record the actual
tool choices and outcomes.

**Parallel run evidence.** Two deterministic runs in separate containers held
their root spans open for three seconds and overlapped by 3,051.5 ms. An
isolated datastore imported their captured evidence. The fake-secret run showed
its fixture and incident file checks, while document review showed the incident
and report checks. Both resolved to their own inferred agent process. The regular
dashboard import hit its DuckDB memory limit on accumulated staging data, so
dashboard verification and fresh-stack reproduction remain pending.

The dashboard import was subsequently changed to process large runtime
snapshots in bounded chunks. On the retained 1.3 GB staging set it imported
313,141 runtime events and 11 spans. Lab showed four fake-secret checks for
the first parallel container and zero for the document-review container.
Fresh-stack reproduction remains pending.

For each workflow, compare its tool outcomes with the raw Tetragon capture,
normalized records, and dashboard. Record what was visible, missing, or
ambiguous. Distinguish a missing kernel observation from a gap in policy scope,
normalization, or correlation. For example, an existing connection can carry
another request without a fresh TCP connect event.

Add an observation event type only when a demo exposes a specific gap that
prevents explaining behavior. Candidate gaps include file rename or delete and
short-lived child processes that execute no new binary. If the current process,
file, and TCP coverage is sufficient, record that decision. For any added
signal, verify what its hook proves and check how much extra event traffic it
adds.

M7.5 is complete when the workflows have a repeatable runbook, one live model
run is verified, and a coverage matrix records the evidence and any justified
collector changes. Security rules start in M8. Detection quality and deeper
concurrency evaluation remain in M9.

## Milestone 8: SQL security investigations

Use editable SQL over trace-scoped `correlated_events` to investigate runtime
activity alongside tool spans. PR 17 added a starter query for a TCP attempt
during a file-only tool, deterministic comparisons, and the Lab query interface.
Tool expectations are expressed in the query.

The fake-secret workflow and benign document-review comparison were verified
through the local pipeline and Lab. Continue with an unexpected outbound TCP
attempt and a bounded file-to-network sequence. Parallel container runs, a live
model run, and a coverage matrix remain open in M7.5.

**Success criteria**

1. Queries return supporting event IDs, relevant process and tool context, and
   timing so the original records can be examined.
2. Each investigation has repeatable triggering and benign scenarios. Missing
   or ambiguous attribution remains visible in the correlated evidence.
3. Describe permission checks, TCP attempts, and event sequences according to
   what the collected hooks establish.
4. Re-imports preserve source evidence without duplicates. Explain the selected
   run window and how late or incomplete evidence changes query results.
5. Run and edit the investigations in the local UI. Persisted findings, severity,
   and automated notifications are future design choices.

## Milestone 9: Attack evaluation and correlation hardening

Evaluate the unified tool with reproducible benign and suspicious agent runs,
then harden correlation beyond the isolated-run demo. Use disposable fake
secrets and a local receiver. Kernel activity alone does not prove prompt injection.

**Success criteria**

1. A scenario runner records ground truth, scenario/run identity, timing, expected
   behavior, and application-side outcomes separately from detector results.
   Include an untrusted-input scenario and benign activity with similar signals.
2. Test overlapping runs in one workload, replicas, tool subprocesses, PID reuse,
   clock offsets, missing/partial spans, delayed/out-of-order arrivals, and
   trace-source outages. Ambiguous or unmatched events stay visible.
3. Follow a run through its tool spans, process ancestry, file checks, network
   attempts, and findings; navigate back to original evidence and see gaps.
4. Report detected/missed scenarios, false positives, incorrect correlations,
   and unassigned events against ground truth. Repeated scenarios must not mix
   prior runs into evaluation results.
5. Measure trace ingestion/correlation and detection delays, separating event
   arrival, manual import, and rule execution. Measure added resource use and
   avoid real-time claims based only on batch demonstrations.

## Milestone 10: Measured portfolio release

Package a reproducible local demonstration of the unified investigation tool,
with evidence supporting its security and performance claims.

**Success criteria**

1. A fresh Docker Desktop setup reproduces a benign run, a suspicious run, the
   combined investigation timeline, and evidence-linked findings.
2. Publish an architecture diagram, threat model, coverage matrix, sanitized
   sample evidence, and a short walkthrough explaining the design tradeoffs.
3. Report workload overhead, collector/tool resource use, event loss under the
   tested conditions, query latency, detection delay, and correlation accuracy
   with reproducible methods and dataset sizes.
4. Document limitations: hook semantics, collection scope, discovery gaps,
   batch freshness, trace trust, concurrent-run ambiguity, and retention.
   Every resume claim maps to implemented behavior and recorded validation.
5. Keep credentials, local state, and sensitive runtime captures outside Git.
   No cloud resizing, public deployment, or additional paid service is required.

## Deferred work

- Enforcement: excluded from this roadmap.
- Production Kubernetes packaging: local Kubernetes discovery/collector setup
  needed for Milestone 6 is in scope; broader deployment hardening is deferred.
  Retain one host-level Tetragon collector per node.
- Statistical anomaly detection: evaluate explainable baselines after labeled
  scenarios and benign comparisons establish detection quality.
- Shared analytical serving or ClickHouse: revisit only when measured ingestion
  or multi-user query requirements exceed the local DuckDB workflow.
- Additional kernel signals, DNS/domain attribution, and further trace providers:
  select based on demonstrated investigation gaps rather than collecting by default.
