# Motivation

An AI agent can call a script to complete a legitimate task, but the script may
behave in an unexpected or harmful way. It might contain a bug, be compromised,
or be influenced by untrusted content the agent encountered. Understanding what
happened requires visibility into both the agent's decision and the activity
that followed.

For example, an agent reads a webpage and calls a shell tool. The resulting
script launches another process, accesses a sensitive file, and attempts an
outbound TCP connection. Agent telemetry can record the task, the webpage content,
and the tool call. Host-level telemetry can provide evidence of the process
execution, file access, and connection attempt, even when they happen inside a
container.

These observations complement each other. The agent's tool call explains what
was requested; kernel events show selected operations that occurred or were
attempted. A file access followed by a connection is a reason to investigate,
not proof that data was sent or that prompt injection caused the activity.

This project uses Tetragon to collect selected kernel events with process and
available workload context. It does not observe every action: visibility depends
on the loaded policies, supported hooks, and captured fields. Correlating those
events with a particular agent session or tool call is future work and requires
reliable attribution; timestamps alone may be insufficient when actions overlap.

The immediate goal is to understand and preserve trustworthy runtime evidence.
That foundation can later help explain what an agent-triggered script actually
did when its behavior differs from what was intended.
