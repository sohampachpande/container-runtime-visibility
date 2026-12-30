# Container Runtime Visibility

## Motivation / Goal

Build a runtime visibility agent and pipeline to monitor agentic workflows at
the Linux kernel level: which processes they launch, which sensitive files they
access, and where they attempt to connect.

The motivation came from the [Hugging Face incident](https://openai.com/index/hugging-face-incident-and-the-road-ahead/),
in which agents repurposed JFrog Artifactory as an unauthorized message board
to communicate and coordinate. It raised a practical question: how can we
observe the system activity behind an agent's actions?

This project builds on my experience with OpenTelemetry (OTel), adding kernel
and container telemetry as another source of visibility. The dashboard connects
runtime evidence to selected agent traces using container identity, process
ancestry, and timing. The lab includes OWASP Juice Shop and an instrumented
Pydantic AI workspace assistant.

## What We Built

```text
Docker Desktop's Linux VM
  Tetragon ── runtime JSON ──► Vector ── JSONL → Parquet ─┐
  Agent ───── OTLP traces ───► Vector ── JSONL ───────────┼─► DuckDB
  Docker discovery ── container metadata ────────────────┘      │
                                                     Streamlit UI / SQL
```

Docker discovery runs separately, watching native Engine inventory/events and
publishing metadata read-only to the UI. Vector and the UI do not get Docker
socket access. Attribution can resolve late without rewriting original evidence.

1. **Kernel collection:** Tetragon observes process execution/exit,
   sensitive-file permission checks, and outbound TCP connection attempts.
2. **Event pipeline:** Vector normalizes events into a shared schema, preserves
   original payloads, retains container lifecycle events, and
   exposes counters with bounded metric labels.
3. **Local storage:** completed JSONL snapshots become compressed Parquet and
   native DuckDB tables. Validation runs in bounded batches; repeated imports
   do not duplicate database records.
4. **Investigation UI:** a separate container owns DuckDB and provides filters,
   a trace waterfall, runtime event inspection, process ancestry, and Lab SQL
   templates with saved query and result snapshots. DuckDB infers the run's root execution using container identity,
   executable, and observed lifetime, then follows Tetragon parent execution IDs.
   Tool associations use timing and overlapping matches remain ambiguous.

## Status

**Milestone 5 is complete for the bounded local-lab scope, including manual
retention. M6 Docker discovery is implemented; Kubernetes validation is deferred.
M7 Docker trace correlation is complete for the deterministic demo. M7.5 remains
open, and M8 SQL investigations are underway.** See [milestones and verified evidence](docs/milestone.md).

| Area | Current state |
| --- | --- |
| End-to-end pipeline | All three event categories verified through Tetragon, Vector, Parquet, DuckDB, and the dashboard on Docker Desktop. |
| Collection coverage | File/network policies target Node.js and the dedicated agent Python executable plus descendants; files are restricted to the disposable probe/workspace prefixes. File checks and TCP attempts do not prove completed reads or successful connections. |
| Workload discovery | Native Docker inventory/events discover containers automatically. The UI groups native Compose services across replacements/replicas; unmatched evidence is retained. [Identity and limits](docs/process-noise.md). |
| Operational work | Imports and retention are manual. Bounded rotation, outage/load, process-crash, and disk-full checks passed; automatic retention scheduling, hard quotas, and production-capacity guarantees remain outside acceptance. [Evidence and limits](docs/datastore-ingestion.md#live-storage-acceptance--2026-12-06). |
| Agent integration | Pydantic AI exports content-excluded OTLP spans to Vector. The deterministic demo verifies the inferred agent execution and observed descendants. Real-model validation remains pending. [Correlation design](docs/ebpf-trace-correlation.md). |
| Lab | Editable SQL templates query correlated events for a selected trace. Named queries and result snapshots can be saved in the datastore volume. [Lab guide](docs/datastore-ui.md). |

**Instrumented agent:** [Run the Pydantic AI demo and verify OTLP/kernel coverage](docs/agent-demo.md).

**Try the lab:** [Docker Desktop setup](docs/docker-desktop.md) ·
[Dashboard and SQL](docs/datastore-ui.md) ·
[Datastore design](docs/datastore.md).

## Compose setup

`compose.yaml` contains the monitoring stack. Add your application service to
that file or supply another Compose file with `-f`; `compose.demo.yaml` supplies
the optional Juice Shop example. On Docker Desktop also include
`compose.desktop.yaml`. Docker Desktop observes its Linux VM, not macOS.

On Docker Desktop, start discovery, collection, and the optional dashboard:

```sh
docker compose -p runtime-visibility-desktop -f compose.yaml -f compose.desktop.yaml -f compose.demo.yaml --profile ui up -d --build
```

No per-container selection or application registration is required. Discovery
uses the native Docker API; only its service has Docker socket access. Vector/UI
receive no Docker socket. The UI defaults to existing containers in this Compose project. Set
`MONITORED_COMPOSE_PROJECT` and optionally `MONITORED_COMPOSE_SERVICE` to
change the UI scope. Standalone
containers are discovered even without Compose labels; their logical workload
remains unknown. On native Linux omit `compose.desktop.yaml`.
See [discovery permissions, health, history, and gaps](docs/process-noise.md).


The bundled policies cover Juice Shop's Node executable and the dedicated
agent Python executable plus descendants. File paths use disposable probe and
agent workspace prefixes. For another runtime, copy the policies to a local
directory, edit the binary/path selectors, and set `TETRAGON_POLICY_DIR` when
running Compose. Recreate Tetragon and verify actual events using
[the policy guide](docs/security-events.md). These filters apply host-wide;
Docker discovery does not constrain collection. A matching executable and loaded
policy alone do not establish complete coverage.

The earlier OOM exercise is preserved in [archive/oom](https://github.com/sohampachpande/container-runtime-visibility/blob/archive/gcp/archive/oom/debugging-workflow.md).

## Copyright

Copyright 2026 Soham Pachpande. All rights reserved.

No license is granted for reuse of this project's original code or documentation.
Third-party components retain their respective licenses.

## Repository layout

- `src/datastore_ui/`, `src/discovery/`, and `src/ingestion/` contain the dashboard,
  Docker discovery, and storage code.
- `config/tetragon/` and `config/vector/` contain collector configuration.
- `demo/agent_app/` contains the instrumented example workload and fixtures.
- `scripts/` contains operational commands and verification helpers; `tests/`
  and `docs/` contain tests and project documentation.
