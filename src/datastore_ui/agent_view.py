"""Container-scoped span timing and original OTLP evidence in the existing UI."""

import datetime
import json

import altair as alt
import pandas as pd
import streamlit as st

from src.datastore_ui.correlation import run_events


def render_runtime(store, trace_id, roots):
    st.subheader('Runtime events during this run')
    if len(roots) != 1:
        st.info('Runtime correlation needs one root span in this selection.')
        return
    container_id, host, start_ns, end_ns = roots[0]
    if not container_id or not host:
        st.info('Runtime correlation needs an unambiguous Docker container identity.')
        return
    columns, rows, _ = run_events(store, trace_id, container_id, host, start_ns, end_ns)
    st.caption('Process links use a unique executable match within the container at run start, then recorded parent execution IDs. Tool associations use timing.')
    if not rows:
        st.info('No imported runtime events match this container and run window.')
        return
    events = pd.DataFrame(rows[:200], columns=columns)
    events['exit_status'] = events['exit_status'].astype('Int64')
    root_id = events['inferred_root_exec_id'].iloc[0]
    if root_id:
        st.caption(f'Inferred root execution ID: {root_id}')
    else:
        st.caption('No unique root execution inferred. Events remain container/time candidates.')
    if len(rows) > 200:
        st.caption('Showing the first 200 runtime candidates in this run.')
    selection = st.dataframe(events.drop(columns=['event_id', 'process_exec_id', 'inferred_root_exec_id']), hide_index=True,
                             column_config={'exit_status': st.column_config.NumberColumn('Exit status', format='%d')},
                             on_select='rerun', selection_mode='single-row',
                             key=f'run-events-{trace_id}-{container_id}', width='stretch')
    if selection.selection.rows and selection.selection.rows[0] < len(events):
        event_id = events.iloc[selection.selection.rows[0]]['event_id']
        detail = store.query('SELECT normalized_event FROM events WHERE event_id = ?', [event_id])[1]
        if detail:
            st.json(json.loads(detail[0][0]))


def render(store, where, parameters):
    columns, rows, _ = store.query('''SELECT trace_id, min(start_ns) AS started_ns,
        max(end_ns) AS ended_ns, count(*) AS spans, max(run_id) AS run_id,
        max(mode) AS mode, max(service_name) AS service_name
        FROM agent_spans''' + where +
        ' GROUP BY trace_id ORDER BY started_ns DESC LIMIT 100', parameters)
    traces = pd.DataFrame(rows, columns=columns)
    if traces.empty:
        st.info('No imported OTel traces for this container and time window. Run the agent, then choose Import latest.')
        return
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
    render_runtime(store, selected, roots)
