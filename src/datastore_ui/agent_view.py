"""Container-scoped span timing and original OTLP evidence in the existing UI."""

import datetime
import json
import sqlite3

import altair as alt
import duckdb
import pandas as pd
import streamlit as st

from src.datastore_ui.correlation import run_events


FILE_ONLY_NETWORK_SQL = """SELECT offset_ms, tool_name, target, process_link, event_id
FROM correlated_events
WHERE event_kind = 'tcp_connect_attempt'
  AND service_name = 'workspace-assistant'
  AND tool_name IN ('read_document', 'write_review')
  AND tool_span_matches = 1
  AND overlapping_runs = 0
  AND process_link IN ('Inferred agent process', 'Observed descendant')
ORDER BY offset_ms, event_id;"""

QUERY_TEMPLATES = {
    'File-only tool making a TCP attempt': FILE_ONLY_NETWORK_SQL,
    'Fake-secret permission checks': """SELECT offset_ms, tool_name, file_path, permission_mask, permission_result,
       process_link, tool_span_matches, overlapping_runs, event_id
FROM correlated_events
WHERE event_kind = 'file_permission_check'
  AND file_path = '/tmp/runtime-visibility-agent/fake-secret.txt'
ORDER BY offset_ms, event_id;""",
    'All correlated events': """SELECT *
FROM correlated_events
ORDER BY offset_ms, event_id;""",
    'How process links are derived': """WITH RECURSIVE
-- The selected trace and its uniquely resolved container and host.
bounds AS (
    SELECT s.trace_id, s.discovered_container_id AS container_id, s.host_name,
           s.start_ns // 1000 AS start_us, s.end_ns // 1000 AS end_us,
           s.original->'resource'->'attributes' AS attributes
    FROM agent_spans s
    WHERE s.trace_id IN (SELECT DISTINCT trace_id FROM correlated_events)
      AND s.parent_span_id IS NULL
    QUALIFY count(*) OVER () = 1
),
prefixes AS (
    SELECT w.container_id_prefix
    FROM workload_lookup w JOIN bounds b
      ON w.container_id = b.container_id AND w.host_name = b.host_name
    WHERE w.matches = 1
),
root_binary AS (
    SELECT min(a.value->'value'->>'stringValue') AS executable
    FROM bounds b, json_each(b.attributes) a
    WHERE a.value->>'key' = 'process.executable.path'
    HAVING count(*) = 1
),
-- Include lifecycle events before the run starts.
lifecycle AS (
    SELECT e.process_exec_id, e.event_type, e.event_time,
           e.normalized_event->'process'->>'binary' AS executable,
           e.normalized_event->'process'->>'pid' AS host_pid,
           e.normalized_event->'parent'->>'exec_id' AS parent_id
    FROM events e CROSS JOIN bounds b
    WHERE e.host_name = b.host_name AND e.event_time <= make_timestamptz(b.end_us)
      AND e.container_id_prefix IN (SELECT container_id_prefix FROM prefixes)
      AND e.event_type IN ('process_exec', 'process_exit') AND e.process_exec_id <> ''
),
-- Select a unique executable still plausibly active at run start.
root_execution AS (
    SELECT min(e.process_exec_id) AS exec_id, min(e.event_time) AS started
    FROM lifecycle e CROSS JOIN bounds b CROSS JOIN root_binary r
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
),
edges AS (
    SELECT e.process_exec_id AS child_id, min(e.parent_id) AS parent_id
    FROM lifecycle e CROSS JOIN root_execution r
    WHERE e.event_type = 'process_exec' AND e.event_time >= r.started
    GROUP BY e.process_exec_id
    HAVING count(DISTINCT e.parent_id) = 1 AND count(e.parent_id) = count(*)
),
lineage(exec_id) AS (
    SELECT exec_id FROM root_execution
    UNION
    SELECT e.child_id FROM edges e JOIN lineage l ON e.parent_id = l.exec_id
)
SELECT c.offset_ms, c.event_kind, c.executable, c.process_exec_id, c.parent_exec_id,
       (SELECT exec_id FROM root_execution) AS inferred_root_exec_id,
       CASE WHEN c.process_exec_id = (SELECT exec_id FROM root_execution)
                THEN 'Inferred agent process'
            WHEN c.process_exec_id IN (SELECT exec_id FROM lineage)
                THEN 'Observed descendant'
            ELSE 'Container/time candidate' END AS process_link,
       c.event_id
FROM correlated_events c
ORDER BY c.offset_ms, c.event_id;""",

}


def render_investigation(store, trace_id, roots):
    if len(roots) != 1:
        st.info('Investigation needs one root span in this selection.')
        return
    container_id, host, start_ns, end_ns = roots[0]
    if not container_id or not host:
        st.info('Investigation needs an unambiguous Docker container identity.')
        return

    st.subheader('Lab')
    template = st.selectbox('Query template', list(QUERY_TEMPLATES))
    descriptions = {
        'File-only tool making a TCP attempt': 'Find TCP attempts associated with file-only tools.',
        'Fake-secret permission checks': 'Find permission checks on the synthetic secret fixture.',
        'All correlated events': 'Show runtime observations associated with the selected trace window.',
        'How process links are derived': 'Inspect the SQL that infers the root process and follows parent execution IDs.',
    }
    st.caption(descriptions[template])
    drafts = st.session_state.setdefault('investigation-drafts', {})
    editor_key = 'investigation-sql-editor'

    if st.session_state.get('investigation-active-template') != template:
        st.session_state[editor_key] = drafts.get(template, QUERY_TEMPLATES[template])
        st.session_state['investigation-active-template'] = template

    def save_draft():
        drafts[template] = st.session_state[editor_key]

    sql = st.text_area('SQL', key=editor_key, height=250, on_change=save_draft)
    submitted_key = f'investigation-submitted-sql-{template}'
    if st.button('Run query'):
        st.session_state[submitted_key] = sql
    query = st.session_state.get(submitted_key, QUERY_TEMPLATES[template])
    try:
        columns, rows, truncated = run_events(store, trace_id, container_id, host, start_ns, end_ns,
                                             select=query)
    except (ValueError, duckdb.Error) as error:
        st.error(f'Query failed: {error}')
        return

    st.dataframe(pd.DataFrame(rows, columns=columns), hide_index=True, width='stretch')
    st.caption(f'{len(rows):,} rows shown' + (' · Limited to 500 rows' if truncated else ''))

    with sqlite3.connect(str(store.directory / 'investigations.sqlite3')) as connection:
        connection.execute('''CREATE TABLE IF NOT EXISTS investigations (
            id INTEGER PRIMARY KEY, name TEXT NOT NULL, trace_id TEXT NOT NULL,
            sql TEXT NOT NULL, columns_json TEXT NOT NULL, rows_json TEXT NOT NULL,
            truncated INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)''')
        with st.form('save-investigation', clear_on_submit=True):
            name = st.text_input('Save investigation as')
            save = st.form_submit_button('Save query and results')
        if save:
            if not name.strip():
                st.warning('Enter a name for the investigation.')
            else:
                connection.execute('''INSERT INTO investigations
                    (name, trace_id, sql, columns_json, rows_json, truncated)
                    VALUES (?, ?, ?, ?, ?, ?)''',
                    [name.strip(), trace_id, query, json.dumps(columns),
                     json.dumps(rows, default=str), int(truncated)])
                st.success('Investigation saved.')
        saved = connection.execute('''SELECT id, name, trace_id, sql, columns_json,
            rows_json, truncated, created_at FROM investigations ORDER BY id DESC''').fetchall()

    if saved:
        st.subheader('Saved investigations')
        by_id = {item[0]: item for item in saved}
        selected = st.selectbox('Saved query and results', list(by_id),
                                format_func=lambda identity: f'{by_id[identity][1]} · {by_id[identity][7]} UTC')
        item = by_id[selected]
        st.caption(f'Trace {item[2]} · Saved results')
        st.code(item[3], language='sql')
        def load_saved_query():
            drafts[template] = item[3]
            st.session_state[editor_key] = item[3]

        st.button('Load saved SQL into editor', on_click=load_saved_query)
        st.dataframe(pd.DataFrame(json.loads(item[5]), columns=json.loads(item[4])),
                     hide_index=True, width='stretch')
        if item[6]:
            st.caption('Saved results were limited to 500 rows.')


def select_trace(store, where, parameters):
    columns, rows, _ = store.query('''SELECT trace_id, min(start_ns) AS started_ns,
        max(end_ns) AS ended_ns, count(*) AS spans, max(run_id) AS run_id,
        max(mode) AS mode, max(service_name) AS service_name
        FROM agent_spans''' + where +
        ' GROUP BY trace_id ORDER BY started_ns DESC LIMIT 100', parameters)
    traces = pd.DataFrame(rows, columns=columns)
    if traces.empty:
        return None
    choices = traces.set_index('trace_id').to_dict('index')

    def label(identity):
        trace = choices[identity]
        started = datetime.datetime.fromtimestamp(trace['started_ns'] / 1e9, datetime.timezone.utc)
        return f"{trace['service_name'] or 'Unknown service'} · {started:%Y-%m-%d %H:%M:%S UTC} · {identity[:8]}"

    selected = st.selectbox('Trace', traces['trace_id'].tolist(), format_func=label)
    trace = choices[selected]
    selected_where = where + (' AND ' if where else ' WHERE ') + 'trace_id = ?'
    selected_parameters = [*parameters, selected]
    roots = store.query('''SELECT discovered_container_id, host_name, start_ns, end_ns
        FROM agent_spans''' + selected_where + ' AND parent_span_id IS NULL LIMIT 2', selected_parameters)[1]
    return selected, trace, selected_where, selected_parameters, roots


def render_apm(store, selected, trace, selected_where, selected_parameters, roots):
    origin_ns = roots[0][2] if len(roots) == 1 else trace['started_ns']
    if trace['mode'] == 'test':
        st.info('Deterministic demo: the application reports test mode. Model spans are simulated; no LLM was called.')
    metrics = store.query('''SELECT count(*), count(tool_name),
        count(*) FILTER (WHERE operation = 'chat'), count(*) FILTER (WHERE status = 'ERROR')
        FROM agent_spans''' + selected_where, selected_parameters)[1][0]
    for column, name, value in zip(st.columns(4),
            ['Spans', 'Tool calls', 'Simulated model requests' if trace['mode'] == 'test' else 'Model requests', 'Span errors'], metrics):
        column.metric(name, value)
    st.caption(f"Trace duration: {(trace['ended_ns'] - trace['started_ns']) / 1e6:.1f} ms · "
               f"Run: {trace['run_id'] or 'not reported'} · Trace: {selected}")
    columns, rows, _ = store.query('''SELECT span_id, parent_span_id, name, operation,
        tool_name, start_ns, end_ns, status, attribution, service_name
        FROM agent_spans''' + selected_where + ' ORDER BY start_ns, span_id LIMIT 200', selected_parameters)
    spans = pd.DataFrame(rows, columns=columns)
    spans['start_ms'] = (spans['start_ns'] - origin_ns) / 1e6
    spans['end_ms'] = (spans['end_ns'] - origin_ns) / 1e6
    spans['duration_ms'] = (spans['end_ns'] - spans['start_ns']) / 1e6
    spans['label'] = [f"{index + 1}. {row['tool_name'].replace('_', ' ').title() if pd.notna(row['tool_name']) else row['name']}"
                      for index, row in spans.iterrows()]
    st.subheader('Trace waterfall')
    st.altair_chart(alt.Chart(spans).mark_bar().encode(
        x=alt.X('start_ms:Q', title='Milliseconds since trace start'), x2='end_ms:Q',
        y=alt.Y('label:N', sort=spans['label'].tolist(), title=None),
        color=alt.Color('operation:N', title='Operation'),
        tooltip=['name:N', 'duration_ms:Q', 'status:N', 'attribution:N']), use_container_width=True)
    st.dataframe(spans[['name', 'operation', 'duration_ms', 'status', 'attribution']],
                 hide_index=True, width='stretch')
    missing = set(spans['parent_span_id'].dropna()) - set(spans['span_id'])
    if missing:
        st.warning('Some parent spans are not in this displayed set. The trace may be partial or exceed the 200-span display limit.')
    st.caption('Trace details use the selected container and time window. At most 100 traces and 200 spans per trace are displayed. UNSET means no explicit span status was reported. '
               'Container co-location is not proof that a kernel event belongs to a particular span.')
    with st.expander('Inspect original span'):
        span_id = st.selectbox('Span', spans['span_id'].tolist(),
                               format_func=lambda value: spans.loc[spans['span_id'] == value, 'label'].iloc[0])
        original = store.query('SELECT original FROM spans WHERE trace_id = ? AND span_id = ?', [selected, span_id])[1][0][0]
        st.json(json.loads(original))
