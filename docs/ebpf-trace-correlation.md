# eBPF and OpenTelemetry trace correlation

The run view brings application spans and kernel observations together. It
infers which Tetragon execution started the selected run, then follows recorded
parent execution IDs. The UI reports process ancestry separately from tool
timing so the reader can judge each association.

```mermaid
flowchart LR
    A[Agent OTel spans] --> V[Vector normalization]
    T[Tetragon runtime events] --> V
    V --> S[Trace JSONL]
    V --> E[Runtime JSONL and Parquet]
    S --> D[DuckDB]
    E --> D
    I[Docker discovery metadata] --> D
    D --> U[Run waterfall and runtime evidence]
```

## Inputs and matching keys

| Input | Fields used |
| --- | --- |
| OTel root span | Trace ID, root start and end, resource container identity hint, and the existing `process.executable.path` attribute |
| Tetragon | Collector host, container ID prefix, event time, event type, executable, execution ID, and `parent.exec_id` |
| Discovery | Container ID and host used to resolve an unambiguous container prefix |

Vector normalizes event fields and stages the streams separately. It hex encodes
OTLP IDs, adds versioned correlation fields, and preserves source evidence.
DuckDB resolves container identity from imported discovery metadata. The
root match requires no Docker PID lookup or additional agent instrumentation.
The host PID in Tetragon is used only to detect a later observed execution
replacing an earlier one. Namespace PID matching is deferred.

## What DuckDB does for each run

1. **Scope the evidence.** Resolve each root span to one container and
   collector host. Use its start and end as the event window. The comparison
   uses microsecond precision to match the runtime timestamp column. Events
   outside the window are available in the eBPF tab.
2. **Infer the root execution.** Look back at captured executions from the same
   host and container, including executions before the root span. Match the
   executable reported by OTel. Exclude an execution if an exit or a subsequent
   execution on the same host PID was observed by run start. Accept the match
   only when one execution ID remains. This is an inference from observed
   telemetry. Missing lifecycle records can affect it.
3. **Walk the observed execution edges.** Recursively match each child's
   `parent.exec_id` to an execution ID already in the chain. Require one
   consistent parent for the child in the scoped execution records. In the demo,
   the shell and analysis Python share a host PID across `exec` and have
   distinct execution IDs. Missing parent links leave that branch unresolved.
4. **Expose the basis in Lab.** SQL queries over `correlated_events` can show
   **Inferred agent process**, **Observed descendant**, or **Container/time
   candidate**, together with tool-span and overlapping-run counts. Tool
   association uses span timing. Include `event_id` to locate the original
   runtime record in **eBPF Runtime Events** or SQL. Import again to include
   late telemetry. Lab displays up to 500 query rows.

Lab queries eligible runs together and includes trace, container, and host IDs
for filtering in SQL. Its process-link template selects the latest trace with
correlated events in SQL; edit that expression to inspect another run. It returns
no rows when no run has correlated events. Saved investigations contain a query
and result snapshot. Rerun a query after importing new evidence to refresh it.

A file permission check records a permission decision. A TCP attempt records
an attempt to connect. An ancestry link identifies a recorded process
relationship, while timing alone gives a candidate tool association.

## Why correlation runs in DuckDB

The lab already imports captures in batches. Querying those records on demand
lets late arrivals update the result and keeps the rules inspectable alongside
the original evidence. Vector can extract execution IDs and enrich events from
known metadata. A cache hit only provides context available at arrival time,
which leaves gaps when parent events arrive late or cache entries expire.

If query cost grows with production traffic, move ancestry resolution to an
incremental background worker. Persist execution-to-parent edges and
run-to-execution links so the dashboard can read them directly. Keep the source
records for retries and backfill. In Kubernetes, the same execution-edge model
applies once workload identity can be resolved using cluster, node, Pod UID,
and runtime container ID. Kubernetes attribution remains future work.

## Verification

The deterministic Docker demo emitted seven spans and 18 kernel observations.
In a disposable DuckDB database the inferred execution matched the verifier's
expected root, and both parent edges in the agent → shell → analysis Python
chain matched. The run window contained five observations from the inferred
agent execution and ten from observed descendants. Regression tests cover
competing roots, missing ancestry, and distinct executions sharing a host PID.

`scripts/verify-agent.py` is a manually invoked host-side acceptance command.
The live dashboard derives its results from imported telemetry. See the
[demo instructions](agent-demo.md#verification) and the
[DuckDB query](../src/datastore_ui/correlation.py).
