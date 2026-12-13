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
and container telemetry as another source of visibility. The longer-term goal
is to connect that activity to agent runs and tool calls. That correlation is
future work; the current lab uses OWASP Juice Shop as its demo workload.

## What We Built

```text
Docker Desktop's Linux VM
  │
  Tetragon ── raw JSON logs ──► Vector
                                 │
                         normalized JSONL
                         shared Docker volume
                                 │ read-only mount
                                 ▼
                        datastore-ui container
                         "Import latest" button
                                 │
                      snapshot → Parquet → DuckDB
                                              │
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
   charts, original-event inspection, grouped process lifecycles, and a
   read-only SQL editor.

## Status

**Milestone 5 is complete for the bounded local-lab scope, including manual
retention. M6 Docker discovery is implemented; Kubernetes validation is deferred.
Milestones 7–10 are planned.** See [milestones and verified evidence](docs/milestone.md).

| Area | Current state |
| --- | --- |
| End-to-end pipeline | All three event categories verified through Tetragon, Vector, Parquet, DuckDB, and the dashboard on Docker Desktop. |
| Collection coverage | File/network policies target `/nodejs/bin/node`; file paths must start with `/tmp/runtime-visibility-sensitive-`. File checks and TCP attempts do not prove completed reads or successful connections. |
| Workload discovery | Native Docker inventory/events discover containers automatically. The UI groups native Compose services across replacements/replicas; unmatched evidence is retained. [Identity and limits](docs/process-noise.md). |
| Operational work | Imports and retention are manual. Bounded rotation, outage/load, process-crash, and disk-full checks passed; automatic retention scheduling, hard quotas, and production-capacity guarantees remain outside acceptance. [Evidence and limits](docs/datastore-ingestion.md#live-storage-acceptance--2026-12-06). |
| Agent integration | Agent-run/OTel correlation, detections, alerts, and an application API are future work. Collection is observation-only. |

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
receive no Docker socket. The UI defaults to this Compose project's `juice-shop`
service across replicas and replacements. Set `MONITORED_COMPOSE_PROJECT` and
`MONITORED_COMPOSE_SERVICE` for a different default UI scope. Standalone
containers are discovered even without Compose labels; their logical workload
remains unknown. On native Linux omit `compose.desktop.yaml`.
See [discovery permissions, health, history, and gaps](docs/process-noise.md).


The bundled file/network policies are Juice Shop examples, matching
`/nodejs/bin/node` and, for files, the disposable probe prefix. To configure
another executable, copy `collector/tetragon/policies` to a local directory,
edit `matchBinaries` and the file prefix in the copies, and set
`TETRAGON_POLICY_DIR` to that directory when running Compose. Recreate Tetragon
and verify policies and events using [the policy guide](docs/security-events.md).
Executable filters apply host-wide, not just to the selected container; file
and network events are not filtered by the process selection. A matching
executable and a loaded policy do not by themselves prove complete coverage.

The earlier OOM exercise is preserved in [archive/oom](archive/oom/debugging-workflow.md).

## Copyright

Copyright 2026 Soham Pachpande. All rights reserved.

No license is granted for reuse of this project's original code or documentation.
Third-party components retain their respective licenses.
