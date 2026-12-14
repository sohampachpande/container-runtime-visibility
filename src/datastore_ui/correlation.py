"""Find runtime candidates for a selected Docker agent run."""


def run_events(store, trace_id, container_id, host, start_ns, end_ns):
    # Runtime timestamps in DuckDB have microsecond precision.
    return store.query('''
        WITH bounds AS (
            SELECT ?::VARCHAR AS trace_id, ?::VARCHAR AS container_id,
                   ?::VARCHAR AS host_name, ?::BIGINT AS start_us, ?::BIGINT AS end_us
        ), candidates AS (
            SELECT e.*, epoch_us(e.event_time) AS event_us
            FROM security_events e, bounds b
            WHERE e.discovered_container_id = b.container_id AND e.host_name = b.host_name
              AND e.event_time BETWEEN make_timestamptz(b.start_us) AND make_timestamptz(b.end_us)
            ORDER BY e.event_time, e.event_id LIMIT 201
        )
        SELECT e.event_id, (e.event_us - b.start_us) / 1000.0 AS offset_ms,
               e.category, e.event_type, e.executable,
               coalesce(e.file_path, e.destination_ip || ':' || e.destination_port) AS target,
               CASE WHEN other_runs.matches > 0 THEN 'Ambiguous: overlapping observed runs'
                    WHEN tools.matches > 1 THEN 'Ambiguous: overlapping tool spans'
                    WHEN tools.matches = 1 THEN 'Same container, during ' || tools.tool
                    ELSE 'Same container, during run' END AS association
        FROM candidates e CROSS JOIN bounds b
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
        ''', [trace_id, container_id, host, start_ns // 1000, end_ns // 1000])
