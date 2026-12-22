# Design: Runtime Security Telemetry Agent

## Decision

Use Tetragon as the host-level eBPF collector and focus this project on runtime
evidence and security investigation. The current lab observes process
execution/exit, selected file-permission checks, and outbound TCP attempts.

This project owns the event schema, Vector pipeline, local storage, and
investigation UI. Docker discovery and basic agent trace correlation are
implemented. See the [correlation design](ebpf-trace-correlation.md) and the
[milestone roadmap](milestone.md) for future scope and acceptance criteria.

Run one collector per Linux node, separate from workloads. Docker Compose is
the current deployment; production Kubernetes packaging is deferred.

## Test environment

The current development environment is Docker Desktop's Linux VM. Combine
`compose.yaml`, `compose.desktop.yaml`, and `compose.demo.yaml` to run Tetragon, Vector, and Juice
Shop. The collector observes the VM's Linux kernel, not macOS. See
[the local development guide](docker-desktop.md) for verified kernel details
and commands.

The earlier [GCP VM setup](https://github.com/sohampachpande/container-runtime-visibility/blob/archive/gcp/archive/README.md) is archived. The Raspberry Pi
5 remains an OOM demonstration host; its current kernel lacks BTF.

## Collection strategy

Tetragon supplies structured events and tracing-policy hooks. Reuse it rather
than building a general-purpose collector. The project focuses on interpreting
and investigating the captured evidence. See [collection boundaries and
deployment](ebpf-collector.md).

## Event model

The agent emits normalized runtime-security events as structured JSON. Vector receives those events, performs pipeline-level transformation and routing, and derives low-cardinality metrics.

The current envelope retains:

- timestamp
- event type
- host identity
- available process and parent objects, including execution identity
- Docker container ID prefix when available
- event-specific fields and the original Tetragon JSON

Missing metadata stays null. Verified probes do not export raw cgroup identity;
a Docker ID prefix is not a cgroup ID. See [the schema and routing](vector.md).
Runtime events are logs; Vector derives counters with bounded labels.
Application traces are staged separately and correlated with runtime events in DuckDB.

## Event pipeline

~~~text
Tetragon
  → JSON runtime-security events
  → Vector
      → JSONL staging → Parquet batches → native DuckDB tables → SQL
      → low-cardinality metrics
~~~

Vector is the initial event-pipeline component. It keeps collection, normalization, routing, and metric derivation separate from kernel-hook code.
The [datastore decision](datastore.md) selects local JSONL staging, Parquet batch
conversion, and import into native DuckDB tables for analytical queries.
All three event categories passed end-to-end validation. Milestone 5 completed
bounded local-lab acceptance, including manual retention, on 2026-12-06. See
[storage evidence and limits](datastore-ingestion.md#live-storage-acceptance--2026-12-06).
Revisit a database server only when measured needs exceed the local workflow.

## Collection scope

Process execution/exit events with a container-ID prefix of at least 12 characters
are retained without waiting for metadata. Docker-native discovery publishes an
atomic metadata snapshot on a separate volume; the UI joins it at query time by
host and unambiguous ID prefix. Native Compose labels group service instances.
Vector and the UI have no Docker socket. See [identity, health, and gaps](process-noise.md).

File and TCP policies match `/nodejs/bin/node` and the dedicated agent Python
executable plus descendants, host-wide. File paths must use the disposable probe
prefix or agent workspace.
Permission checks do not prove completed reads, and TCP attempts do not prove
successful connections. See [verified coverage and probes](security-events.md).

OOM collection is outside Milestone 5; the original standalone debugging
exercise remains available.

Inspect startup logs and run fresh probes on each target kernel; the project
does not implement automatic capability reporting.

## Detection and serving boundaries

No detection engine is implemented. The roadmap starts with explicit rules and
reproducible benign/suspicious scenarios; statistical methods are deferred until
those scenarios establish a need. Do not use PIDs or raw paths as metric labels.

DuckDB serves the optional [local dashboard](datastore-ui.md), which owns the
database and serializes imports and queries. Keep manual imports and maintenance
for this lab. Storage alternatives and migration criteria belong in
[the datastore decision](datastore.md#when-to-move-to-clickhouse); an API,
scheduler, and alert delivery service are not current requirements.

## Long-term target: AI agent runtime monitoring

The long-term use case is investigating unexpected activity by an AI agent.

Kernel observations provide independent evidence of process execution,
permission checks, and connection attempts within collection scope. They cannot
establish task intent, completed reads, or successful network communication by
themselves.

The Pydantic AI demo exports run/model/tool spans over OTLP/HTTP to a separate
Vector trace path. A deterministic three-tool run and descendant kernel coverage
are verified. The dashboard imports both streams and uses container identity,
executable, and observed process lifetimes to infer a run's root execution.
It follows recorded parent execution IDs for ancestry. See the
[correlation design](ebpf-trace-correlation.md) and [demo](agent-demo.md).
Real-model validation remains pending.

Do not collect raw prompts, tool arguments, or file contents by default. They can contain sensitive data and are not required for the first behavior baselines.

Domain attribution and additional signals remain deferred until an investigation
demonstrates a gap. Sensitivity classification comes from policy or path classes,
not the kernel event alone.

## Non-goals

Enforcement is out of scope. Production Kubernetes packaging, shared analytical
serving, and statistical anomaly detection are deferred; see
[the roadmap](milestone.md#deferred-work).
