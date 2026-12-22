"""Find runtime candidates for a selected Docker agent run."""


def run_events(store, trace_id, container_id, host, start_ns, end_ns):
    # Runtime timestamps in DuckDB have microsecond precision.
    start_us, end_us = start_ns // 1000, end_ns // 1000
    return store.query('''
        WITH RECURSIVE bounds AS (
            SELECT ?::VARCHAR AS trace_id, ?::VARCHAR AS container_id,
                   ?::VARCHAR AS host_name, ?::BIGINT AS start_us,
                   ?::BIGINT AS end_us
        ), prefixes AS (
            SELECT w.container_id_prefix FROM workload_lookup w, bounds b
            WHERE w.container_id = b.container_id AND w.host_name = b.host_name AND w.matches = 1
        ), root_span AS (
            SELECT s.original->'resource'->'attributes' AS attributes
            FROM agent_spans s, bounds b
            WHERE s.trace_id = b.trace_id AND s.parent_span_id IS NULL
              AND s.discovered_container_id = b.container_id AND s.host_name = b.host_name
            QUALIFY count(*) OVER () = 1
        ), root_binary AS (
            SELECT min(a.value->'value'->>'stringValue') AS executable
            FROM root_span s, json_each(s.attributes) a
            WHERE a.value->>'key' = 'process.executable.path'
            HAVING count(*) = 1
        ), lifecycle AS MATERIALIZED (
            SELECT e.process_exec_id, e.event_type, e.event_time,
                   e.normalized_event->'process'->>'binary' AS executable,
                   e.normalized_event->'process'->>'pid' AS host_pid,
                   e.normalized_event->'parent'->>'exec_id' AS parent_id
            FROM events e, bounds b
            WHERE e.host_name = b.host_name AND e.event_time <= make_timestamptz(b.end_us)
              AND e.container_id_prefix IN (SELECT container_id_prefix FROM prefixes)
              AND e.event_type IN ('process_exec', 'process_exit') AND e.process_exec_id <> ''
        ), root_execution AS (
            SELECT min(e.process_exec_id) AS exec_id, min(e.event_time) AS started
            FROM lifecycle e, bounds b, root_binary r
            WHERE e.event_type = 'process_exec' AND e.executable = r.executable
              AND e.event_time <= make_timestamptz(b.start_us)
              AND NOT EXISTS (
                  SELECT 1 FROM lifecycle later
                  WHERE later.event_time BETWEEN e.event_time AND make_timestamptz(b.start_us)
                    AND ((later.event_type = 'process_exit' AND later.process_exec_id = e.process_exec_id)
                      OR (later.event_type = 'process_exec' AND later.host_pid = e.host_pid
                          AND later.process_exec_id <> e.process_exec_id
                          AND later.event_time > e.event_time))
              )
            HAVING count(DISTINCT e.process_exec_id) = 1
        ), edges AS (
            SELECT e.process_exec_id AS child_id, min(e.parent_id) AS parent_id
            FROM lifecycle e, root_execution r
            WHERE e.event_type = 'process_exec' AND e.event_time >= r.started
            GROUP BY e.process_exec_id
            HAVING count(DISTINCT e.parent_id) = 1 AND count(e.parent_id) = count(*)
        ), lineage(exec_id) AS (
            SELECT exec_id FROM root_execution
            UNION
            SELECT e.child_id FROM edges e JOIN lineage l ON e.parent_id = l.exec_id
        ), candidates AS MATERIALIZED (
            SELECT event_id, event_time, event_type, process_exec_id, normalized_event
            FROM events
            WHERE host_name = ? AND event_time BETWEEN make_timestamptz(?) AND make_timestamptz(?)
              AND container_id_prefix IN (SELECT container_id_prefix FROM prefixes)
            ORDER BY event_time, event_id LIMIT 201
        ), details AS (
            SELECT event_id, event_time, event_type, process_exec_id, epoch_us(event_time) AS event_us,
                   coalesce(normalized_event->>'category', CASE
                       WHEN event_type IN ('process_exec', 'process_exit') THEN 'process'
                       ELSE 'other' END) AS category,
                   normalized_event->'process'->>'binary' AS executable,
                   CASE WHEN event_type = 'process_exit' THEN
                       TRY_CAST(normalized_event->'tetragon'->'process_exit'->>'status' AS INTEGER)
                   END AS exit_status,
                   normalized_event->'file'->>'path' AS file_path,
                   normalized_event->'network'->>'destination_ip' AS destination_ip,
                   normalized_event->'network'->>'destination_port' AS destination_port
            FROM candidates
        )
        SELECT e.event_id, (e.event_us - b.start_us) / 1000.0 AS offset_ms,
               e.category, e.event_type, e.exit_status, e.executable,
               coalesce(e.file_path, e.destination_ip || ':' || e.destination_port) AS target,
               e.process_exec_id,
               (SELECT exec_id FROM root_execution) AS inferred_root_exec_id,
               CASE WHEN e.process_exec_id = (SELECT exec_id FROM root_execution) THEN 'Inferred agent process'
                    WHEN e.process_exec_id IN (SELECT exec_id FROM lineage) THEN 'Observed descendant'
                    ELSE 'Container/time candidate' END AS process_link,
               CASE WHEN other_runs.matches > 0 THEN 'Ambiguous: overlapping observed runs'
                    WHEN tools.matches > 1 THEN 'Ambiguous: overlapping tool spans'
                    WHEN tools.matches = 1 THEN 'Same container, during ' || tools.tool
                    ELSE 'Same container, during run' END AS association
        FROM details e CROSS JOIN bounds b
        LEFT JOIN LATERAL (
            SELECT count(*) AS matches, min(s.tool_name) AS tool
            FROM agent_spans s
            WHERE s.trace_id = b.trace_id AND s.tool_name IS NOT NULL
              AND s.discovered_container_id = b.container_id AND s.host_name = b.host_name
              AND e.event_us BETWEEN s.start_ns // 1000 AND s.end_ns // 1000
        ) tools ON true
        LEFT JOIN LATERAL (
            SELECT count(*) AS matches
            FROM agent_spans s
            WHERE s.trace_id != b.trace_id AND s.parent_span_id IS NULL
              AND s.discovered_container_id = b.container_id AND s.host_name = b.host_name
              AND e.event_us BETWEEN s.start_ns // 1000 AND s.end_ns // 1000
        ) other_runs ON true
        ORDER BY e.event_time, e.event_id
        ''', [trace_id, container_id, host, start_us, end_us, host, start_us, end_us])
