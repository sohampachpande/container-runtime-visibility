"""Find runtime candidates for a selected Docker agent run."""


def run_events(store, trace_id, container_id, host, start_ns, end_ns, *, select=None):
    # Runtime timestamps in DuckDB have microsecond precision.
    start_us, end_us = start_ns // 1000, end_ns // 1000
    # The outer SELECT lets the editor use its own WITH clause.
    output = '''SELECT event_id, offset_ms, category, event_type, exit_status, executable, target,
                       process_exec_id, inferred_root_exec_id, process_link, association
                FROM correlated_events ORDER BY event_time, event_id LIMIT 201'''
    if select is not None:
        output = 'SELECT * FROM (\n' + select.strip().removesuffix(';') + '\n) AS investigation_output'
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
            CROSS JOIN bounds b
            WHERE events.host_name = b.host_name
              AND event_time BETWEEN make_timestamptz(b.start_us) AND make_timestamptz(b.end_us)
              AND container_id_prefix IN (SELECT container_id_prefix FROM prefixes)
        ), details AS (
            SELECT event_id, event_time, event_type, process_exec_id, epoch_us(event_time) AS event_us,
                   coalesce(normalized_event->>'category', CASE
                       WHEN event_type IN ('process_exec', 'process_exit') THEN 'process'
                       ELSE 'other' END) AS category,
                   normalized_event->'process'->>'binary' AS executable,
                   normalized_event->'parent'->>'exec_id' AS parent_exec_id,
                   CASE WHEN event_type = 'process_exit' THEN
                       TRY_CAST(normalized_event->'tetragon'->'process_exit'->>'status' AS INTEGER)
                   END AS exit_status,
                   normalized_event->'network'->>'observation' AS network_observation,
                   normalized_event->'network'->>'protocol' AS network_protocol,
                   normalized_event->'file'->>'path' AS file_path,
                   TRY_CAST(normalized_event->'file'->>'permission_mask' AS INTEGER) AS permission_mask,
                   TRY_CAST(normalized_event->'file'->>'permission_result' AS INTEGER) AS permission_result,
                   normalized_event->'network'->>'destination_ip' AS destination_ip,
                   normalized_event->'network'->>'destination_port' AS destination_port
            FROM candidates
        ), correlated_events AS (
        SELECT e.event_id, b.trace_id, e.event_time,
               (e.event_us - b.start_us) / 1000.0 AS offset_ms,
               e.category, e.event_type,
               CASE WHEN e.network_observation = 'connect_attempt' AND e.network_protocol = 'IPPROTO_TCP'
                    THEN 'tcp_connect_attempt'
                    WHEN e.category = 'file' THEN 'file_permission_check'
                    ELSE e.event_type END AS event_kind,
               e.exit_status, e.executable, e.parent_exec_id, e.file_path, e.permission_mask, e.permission_result,
               e.destination_ip, e.destination_port,
               coalesce(e.file_path, e.destination_ip || ':' || e.destination_port) AS target,
               e.process_exec_id,
               (SELECT exec_id FROM root_execution) AS inferred_root_exec_id,
               CASE WHEN e.process_exec_id = (SELECT exec_id FROM root_execution) THEN 'Inferred agent process'
                    WHEN e.process_exec_id IN (SELECT exec_id FROM lineage) THEN 'Observed descendant'
                    ELSE 'Container/time candidate' END AS process_link,
               CASE WHEN other_runs.matches > 0 THEN 'Ambiguous: overlapping observed runs'
                    WHEN tools.matches > 1 THEN 'Ambiguous: overlapping tool spans'
                    WHEN tools.matches = 1 THEN 'Same container, during ' || tools.tool
                    ELSE 'Same container, during run' END AS association,
               CASE WHEN tools.matches = 1 THEN tools.span_id END AS span_id,
               CASE WHEN tools.matches = 1 THEN tools.tool END AS tool_name,
               CASE WHEN tools.matches = 1 THEN tools.service_name END AS service_name,
               tools.matches AS tool_span_matches, other_runs.matches AS overlapping_runs
        FROM details e CROSS JOIN bounds b
        LEFT JOIN LATERAL (
            SELECT count(*) AS matches, min(s.tool_name) AS tool,
                   min(s.span_id) AS span_id, min(s.service_name) AS service_name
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
        )
        ''' + output, [trace_id, container_id, host, start_us, end_us])


def all_run_events(store, select):
    """Query runtime evidence correlated independently to every eligible root span."""
    return store.query('''
        WITH RECURSIVE bounds AS MATERIALIZED (
            SELECT trace_id, discovered_container_id AS container_id, host_name,
                   start_ns // 1000 AS start_us, end_ns // 1000 AS end_us,
                   original->'resource'->'attributes' AS attributes
            FROM agent_spans
            WHERE parent_span_id IS NULL AND discovered_container_id IS NOT NULL AND host_name IS NOT NULL
            QUALIFY count(*) OVER (PARTITION BY trace_id, discovered_container_id, host_name) = 1
        ), prefixes AS MATERIALIZED (
            SELECT b.*, w.container_id_prefix
            FROM bounds b JOIN workload_lookup w
              ON w.container_id = b.container_id AND w.host_name = b.host_name AND w.matches = 1
        ), root_binary AS (
            SELECT b.trace_id, b.container_id, b.host_name,
                   min(a.value->'value'->>'stringValue') AS executable
            FROM bounds b, json_each(b.attributes) a
            WHERE a.value->>'key' = 'process.executable.path'
            GROUP BY b.trace_id, b.container_id, b.host_name
            HAVING count(*) = 1
        ), lifecycle AS MATERIALIZED (
            SELECT b.trace_id, b.container_id, b.host_name, b.start_us, b.end_us,
                   e.process_exec_id, e.event_type, e.event_time,
                   e.normalized_event->'process'->>'binary' AS executable,
                   e.normalized_event->'process'->>'pid' AS host_pid,
                   e.normalized_event->'parent'->>'exec_id' AS parent_id
            FROM prefixes b JOIN events e ON e.host_name = b.host_name
              AND e.container_id_prefix = b.container_id_prefix
              AND e.event_time <= make_timestamptz(b.end_us)
            WHERE e.event_type IN ('process_exec', 'process_exit') AND e.process_exec_id <> ''
        ), root_execution AS (
            SELECT e.trace_id, e.container_id, e.host_name,
                   min(e.process_exec_id) AS exec_id, min(e.event_time) AS started
            FROM lifecycle e JOIN root_binary r USING (trace_id, container_id, host_name)
            WHERE e.event_type = 'process_exec' AND e.executable = r.executable
              AND e.event_time <= make_timestamptz(e.start_us)
              AND NOT EXISTS (
                  SELECT 1 FROM lifecycle later
                  WHERE later.trace_id = e.trace_id AND later.container_id = e.container_id
                    AND later.host_name = e.host_name
                    AND later.event_time BETWEEN e.event_time AND make_timestamptz(e.start_us)
                    AND ((later.event_type = 'process_exit' AND later.process_exec_id = e.process_exec_id)
                      OR (later.event_type = 'process_exec' AND later.host_pid = e.host_pid
                          AND later.process_exec_id <> e.process_exec_id AND later.event_time > e.event_time))
              )
            GROUP BY e.trace_id, e.container_id, e.host_name
            HAVING count(DISTINCT e.process_exec_id) = 1
        ), edges AS (
            SELECT e.trace_id, e.container_id, e.host_name, e.process_exec_id AS child_id,
                   min(e.parent_id) AS parent_id
            FROM lifecycle e JOIN root_execution r USING (trace_id, container_id, host_name)
            WHERE e.event_type = 'process_exec' AND e.event_time >= r.started
            GROUP BY e.trace_id, e.container_id, e.host_name, e.process_exec_id
            HAVING count(DISTINCT e.parent_id) = 1 AND count(e.parent_id) = count(*)
        ), lineage(trace_id, container_id, host_name, exec_id) AS (
            SELECT trace_id, container_id, host_name, exec_id FROM root_execution
            UNION
            SELECT e.trace_id, e.container_id, e.host_name, e.child_id
            FROM edges e JOIN lineage l
              ON e.trace_id = l.trace_id AND e.container_id = l.container_id
             AND e.host_name = l.host_name AND e.parent_id = l.exec_id
        ), candidates AS (
            SELECT b.trace_id, b.container_id, b.host_name, b.start_us,
                   e.event_id, e.event_time, e.event_type, e.process_exec_id, e.normalized_event
            FROM prefixes b JOIN events e ON e.host_name = b.host_name
              AND e.container_id_prefix = b.container_id_prefix
              AND e.event_time BETWEEN make_timestamptz(b.start_us) AND make_timestamptz(b.end_us)
        ), details AS (
            SELECT *, epoch_us(event_time) AS event_us,
                   coalesce(normalized_event->>'category', CASE
                       WHEN event_type IN ('process_exec', 'process_exit') THEN 'process' ELSE 'other' END) AS category,
                   normalized_event->'process'->>'binary' AS executable,
                   normalized_event->'parent'->>'exec_id' AS parent_exec_id,
                   CASE WHEN event_type = 'process_exit' THEN
                       TRY_CAST(normalized_event->'tetragon'->'process_exit'->>'status' AS INTEGER) END AS exit_status,
                   normalized_event->'network'->>'observation' AS network_observation,
                   normalized_event->'network'->>'protocol' AS network_protocol,
                   normalized_event->'file'->>'path' AS file_path,
                   TRY_CAST(normalized_event->'file'->>'permission_mask' AS INTEGER) AS permission_mask,
                   TRY_CAST(normalized_event->'file'->>'permission_result' AS INTEGER) AS permission_result,
                   normalized_event->'network'->>'destination_ip' AS destination_ip,
                   normalized_event->'network'->>'destination_port' AS destination_port
            FROM candidates
        ), correlated_events AS (
            SELECT e.event_id, e.trace_id, e.container_id, e.host_name, e.event_time,
                   (e.event_us - e.start_us) / 1000.0 AS offset_ms, e.category, e.event_type,
                   CASE WHEN e.network_observation = 'connect_attempt' AND e.network_protocol = 'IPPROTO_TCP'
                        THEN 'tcp_connect_attempt' WHEN e.category = 'file' THEN 'file_permission_check'
                        ELSE e.event_type END AS event_kind,
                   e.exit_status, e.executable, e.parent_exec_id, e.file_path, e.permission_mask, e.permission_result,
                   e.destination_ip, e.destination_port,
                   coalesce(e.file_path, e.destination_ip || ':' || e.destination_port) AS target,
                   e.process_exec_id, r.exec_id AS inferred_root_exec_id,
                   CASE WHEN e.process_exec_id = r.exec_id THEN 'Inferred agent process'
                        WHEN l.exec_id IS NOT NULL THEN 'Observed descendant'
                        ELSE 'Container/time candidate' END AS process_link,
                   CASE WHEN other_runs.matches > 0 THEN 'Ambiguous: overlapping observed runs'
                        WHEN tools.matches > 1 THEN 'Ambiguous: overlapping tool spans'
                        WHEN tools.matches = 1 THEN 'Same container, during ' || tools.tool
                        ELSE 'Same container, during run' END AS association,
                   CASE WHEN tools.matches = 1 THEN tools.span_id END AS span_id,
                   CASE WHEN tools.matches = 1 THEN tools.tool END AS tool_name,
                   CASE WHEN tools.matches = 1 THEN tools.service_name END AS service_name,
                   tools.matches AS tool_span_matches, other_runs.matches AS overlapping_runs
            FROM details e LEFT JOIN root_execution r USING (trace_id, container_id, host_name)
            LEFT JOIN lineage l ON l.trace_id = e.trace_id AND l.container_id = e.container_id
              AND l.host_name = e.host_name AND l.exec_id = e.process_exec_id
            LEFT JOIN LATERAL (
                SELECT count(*) AS matches, min(s.tool_name) AS tool, min(s.span_id) AS span_id,
                       min(s.service_name) AS service_name FROM agent_spans s
                WHERE s.trace_id = e.trace_id AND s.tool_name IS NOT NULL
                  AND s.discovered_container_id = e.container_id AND s.host_name = e.host_name
                  AND e.event_us BETWEEN s.start_ns // 1000 AND s.end_ns // 1000
            ) tools ON true
            LEFT JOIN LATERAL (
                SELECT count(*) AS matches FROM agent_spans s
                WHERE s.trace_id != e.trace_id AND s.parent_span_id IS NULL
                  AND s.discovered_container_id = e.container_id AND s.host_name = e.host_name
                  AND e.event_us BETWEEN s.start_ns // 1000 AND s.end_ns // 1000
            ) other_runs ON true
        )
        SELECT * FROM (\n''' + select.strip().removesuffix(';') + '\n) AS investigation_output')
