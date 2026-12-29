"""Streamlit dashboard; run with `python -m streamlit run src/datastore_ui/app.py`."""

import datetime
import errno
import json
import os

import altair as alt
import duckdb
import pandas as pd
import streamlit as st

from src.datastore_ui.store import Store
from src.datastore_ui.agent_view import render_apm, render_investigation, select_trace


st.set_page_config(page_title='Runtime visibility', page_icon='◉', layout='wide')


@st.cache_resource
def store():
    return Store(os.environ.get('STAGING_DIR', '/source/staging'),
                 os.environ.get('DATASTORE_DIR', '/data'),
                 os.environ.get('TRACE_DIR', '/source/agent-traces'))


def frame(sql, parameters=None):
    columns, rows, truncated = store().query(sql, parameters)
    return pd.DataFrame.from_records(rows, columns=columns), truncated


def permission_mask_label(value):
    if pd.isna(value):
        return None
    mask = int(value)
    if mask < 0:
        return f'Unknown ({mask})'
    parts = [name for bit, name in ((4, 'Read'), (2, 'Write'), (1, 'Execute')) if mask & bit]
    if mask & ~7:
        parts.append(f'Other flags (0x{mask & ~7:x})')
    return ' + '.join(parts) if parts else 'None (0)'


def permission_result_label(value):
    if pd.isna(value):
        return None
    result = int(value)
    if result == 0:
        return 'Allowed'
    if result < 0:
        return f"Error: {errno.errorcode.get(-result, 'unknown')} ({result})"
    return f'Unknown ({result})'


st.title('Runtime visibility')
st.caption('Select a container to inspect its eBPF observations and OpenTelemetry traces.')

with st.sidebar:
    st.header('Capture')
    st.caption('Import a snapshot of complete events without stopping Vector.')
    if st.button('Import latest', type='primary', use_container_width=True):
        try:
            with st.spinner('Snapshotting and importing events…'):
                results = store().import_latest()
                trace_results = store().import_latest_traces()
            if results or trace_results:
                st.success(f"Imported {sum(result['inserted_rows'] for result in results):,} runtime events and "
                           f"{sum(result['inserted_spans'] for result in trace_results):,} spans.")
            else:
                st.info('No complete staging records yet. Run the security probe, then import again.')
        except (OSError, ValueError, duckdb.Error) as error:
            st.error(f'Import stopped: {error}. Earlier completed batches remain available; retry is safe.')

@st.fragment(run_every=10)
def discovery_status():
    try:
        status = store().sync_discovery(os.environ.get('DISCOVERY_FILE', '/metadata/docker.json'))
        if status['healthy']:
            st.caption(f"Docker discovery connected · {status['instances']} current/recent instances")
        else:
            st.warning('Workload discovery is stale or disconnected. Attribution uses cached metadata; current coverage is uncertain.')
    except (OSError, ValueError, KeyError, duckdb.Error):
        st.warning('Workload discovery is unavailable. Events are retained; attribution may be missing or cached.')


discovery_status()

summary, _ = frame('SELECT count(*) AS records, min(event_time) AS first_event, max(event_time) AS latest_event FROM events')
total = int(summary.iloc[0]['records'])
if total == 0:
    st.info('No imported events yet. Choose Import latest in the sidebar to read Vector’s staging files.')
else:
    st.caption(f"{total:,} stored records · Latest imported event: {summary.iloc[0]['latest_event']} · Times shown in UTC")

view = st.radio('View', ['Explore', 'SQL', 'Lab'], horizontal=True, key='view', label_visibility='collapsed')
if view in ('Explore', 'Lab'):
    project = os.environ.get('MONITORED_COMPOSE_PROJECT', '')
    service = os.environ.get('MONITORED_COMPOSE_SERVICE', '')
    inventory_filter = 'length(container_id_prefix) = 64 AND matches = 1'
    inventory_parameters = []
    if project:
        inventory_filter += ' AND present AND project = ?'
        inventory_parameters.append(project)
        if service:
            inventory_filter += ' AND service = ?'
            inventory_parameters.append(service)
    containers, _ = frame('''SELECT DISTINCT container_id, name, project, service, host_name
        FROM workload_lookup WHERE ''' + inventory_filter + ' ORDER BY project, service, name',
        inventory_parameters)
    all_label = f'All {service} containers' if project and service else 'All containers'
    options = {'all': all_label} if len(containers) != 1 or not project or not service else {}
    if not project:
        options['unattributed'] = 'Unattributed evidence'
    for _, row in containers.iterrows():
        options[row['container_id']] = f"{row['name'] or row['container_id'][:12]} · {row['container_id'][:12]}"
    if not project:
        unknown, _ = frame('''SELECT DISTINCT container_id_prefix FROM security_events
            WHERE attribution != 'matched' AND container_id_prefix IS NOT NULL ORDER BY 1''')
        for prefix in unknown['container_id_prefix']:
            options['prefix:' + prefix] = f'Unknown container · {prefix}'
    default = containers.iloc[0]['container_id'] if project and service and not containers.empty else 'all'
    legacy = os.environ.get('MONITORED_CONTAINER_ID', '')
    if default == 'all' and legacy:
        default = next((key for key in options if key.startswith('prefix:') and legacy.startswith(key[7:])), 'all')
    with st.sidebar:
        st.header('Container filters')
        if project:
            st.caption(f'Compose project: {project}' + (f' · Service: {service}' if service else ''))
            if containers.empty:
                st.info('No existing Docker containers match this workload.')
        chosen = st.selectbox('Container', list(options), index=list(options).index(default), format_func=options.get)
        window = st.selectbox('Time window', ['Last captured hour', 'Last captured 24 hours', 'All captured data'])
    conditions, parameters = [], []
    trace_conditions, trace_parameters = [], []
    if project:
        observed = 'discovered_container_id IN (SELECT container_id FROM workload_lookup WHERE ' + inventory_filter + ')'
        conditions.append(observed)
        parameters.extend(inventory_parameters)
        trace_conditions.append(observed)
        trace_parameters.extend(inventory_parameters)
    if chosen == 'unattributed':
        conditions.append("attribution != 'matched'")
        trace_conditions.append("attribution != 'matched'")
    elif chosen.startswith('prefix:'):
        conditions.append('container_id_prefix = ?')
        parameters.append(chosen[7:])
        trace_conditions.append('false')
    elif chosen != 'all':
        conditions.append('discovered_container_id = ?')
        parameters.append(chosen)
        trace_conditions.append('discovered_container_id = ?')
        trace_parameters.append(chosen)
    scope = ' WHERE ' + ' AND '.join(conditions) if conditions else ''
    trace_scope = ' WHERE ' + ' AND '.join(trace_conditions) if trace_conditions else ''
    scoped_summary, _ = frame('SELECT max(event_time) AS latest FROM security_events' + scope, parameters)
    trace_summary, _ = frame('SELECT to_timestamp(max(end_ns) / 1e9) AS latest FROM agent_spans' + trace_scope, trace_parameters)
    times = [value for value in [scoped_summary.iloc[0]['latest'], trace_summary.iloc[0]['latest']] if pd.notna(value)]
    latest = max(times) if times else None
    if latest is not None:
        st.caption(f'Capture boundary: {latest} · Times shown in UTC')
    if latest is not None and window != 'All captured data':
        since = latest - datetime.timedelta(hours=1 if window == 'Last captured hour' else 24)
        conditions.append('event_time >= ?')
        parameters.append(since)
        trace_conditions.append('end_ns >= ?')
        trace_parameters.append(int(since.timestamp() * 1e9))
    trace_where = ' WHERE ' + ' AND '.join(trace_conditions) if trace_conditions else ''
    selected_trace = select_trace(store(), trace_where, trace_parameters)
    if view == 'Lab':
        if selected_trace:
            trace_id, _, _, _, roots = selected_trace
            render_investigation(store(), trace_id, roots)
        else:
            st.info('No imported traces for this container and time window.')
    else:
        runtime_tab, trace_tab = st.tabs(['eBPF Runtime Events', 'APM'])
        with trace_tab:
            if selected_trace:
                trace_id, trace, span_where, span_parameters, roots = selected_trace
                render_apm(store(), trace_id, trace, span_where, span_parameters, roots)
            else:
                st.info('No imported traces for this container and time window.')
        with runtime_tab:
            categories = st.multiselect('eBPF category', ['process', 'file', 'network', 'other'])
            if categories:
                conditions.append('category IN (' + ','.join('?' for _ in categories) + ')')
                parameters.extend(categories)
            where = ' WHERE ' + ' AND '.join(conditions) if conditions else ''
            counts, _ = frame('SELECT category, count(*) AS records FROM security_events' + where + ' GROUP BY category', parameters)
            values = dict(zip(counts['category'], counts['records']))
            for column, category in zip(st.columns(4), ['process', 'file', 'network', 'other']):
                column.metric(category.title(), int(values.get(category, 0)))
            st.caption('Counts are exported observations. Permission checks can repeat; TCP attempts do not prove connection success.')

            chart, destinations = st.columns([2, 1])
            with chart:
                st.subheader('Events over time')
                timeline, truncated = frame("SELECT date_trunc('minute', event_time) AS minute, category, count(*) AS records FROM security_events" + where + ' GROUP BY minute, category ORDER BY minute DESC, category', parameters)
                if not timeline.empty:
                    timeline['time_utc'] = timeline['minute'].dt.strftime('%Y-%m-%d %H:%M UTC')
                    st.altair_chart(alt.Chart(timeline).mark_bar().encode(
                        x=alt.X('minute:T', title='Time (UTC)', scale=alt.Scale(type='utc')),
                        y=alt.Y('records:Q', title='Records'), color='category:N',
                        tooltip=['time_utc:N', 'category:N', 'records:Q']), use_container_width=True)
                    if truncated:
                        st.caption('Chart limited to the latest 500 time/category groups. Narrow the time window for detail.')
                else:
                    st.info('No events match these filters.')
            with destinations:
                st.subheader('Top TCP destinations')
                destination_where = where + (' AND ' if conditions else ' WHERE ') + "category = 'network'"
                top, _ = frame("SELECT coalesce(destination_ip, 'unknown') || ':' || coalesce(CAST(destination_port AS VARCHAR), '?') AS endpoint, count(*) AS attempts FROM security_events" + destination_where + ' GROUP BY endpoint ORDER BY attempts DESC LIMIT 10', parameters)
                if not top.empty:
                    st.altair_chart(alt.Chart(top).mark_bar().encode(
                        x=alt.X('attempts:Q', title='Attempts', axis=alt.Axis(tickMinStep=1)),
                        y=alt.Y('endpoint:N', title=None, sort='-x'),
                        tooltip=['endpoint:N', 'attempts:Q']), use_container_width=True)
                else:
                    st.caption('No TCP attempts in this selection.')

            if not categories or 'process' in categories:
                st.subheader('Process lifecycles')
                columns, rows, _ = store().lifecycles(where, parameters)
                processes = pd.DataFrame.from_records(rows, columns=columns)
                hidden = ['lifecycle_id', 'first_event_id', 'execution_event_id', 'exit_event_id']
                selected = st.dataframe(processes.drop(columns=hidden), hide_index=True,
                                        on_select='rerun', selection_mode='single-row', key='processes', width='stretch')
                st.caption('One row per host/execution identity, never PID alone. No exit observed does not prove a process is still running. Time filtering uses the last lifecycle observation; charts and counters count raw records.')
                if selected.selection.rows and selected.selection.rows[0] < len(processes):
                    process = processes.iloc[selected.selection.rows[0]]
                    ids = list(dict.fromkeys(value for value in process[hidden[1:]].tolist() if pd.notna(value)))
                    details, _ = frame('SELECT event_type, normalized_event FROM events WHERE event_id IN (' + ','.join('?' for _ in ids) + ') ORDER BY event_time', ids)
                    for _, detail in details.iterrows():
                        st.write(detail['event_type'])
                        st.json(json.loads(detail['normalized_event']))

            st.subheader('File, network, and other observations')
            detail_where = where + (' AND ' if conditions else ' WHERE ') + "category != 'process'"
            events, _ = frame('SELECT event_id, event_time, category, executable, container_name, file_path, permission_mask, permission_result, destination_ip, destination_port, socket_state, compose_project, compose_service FROM security_events' + detail_where + ' ORDER BY event_time DESC, event_id LIMIT 200', parameters)
            display_events = events.drop(columns=['event_id']).copy()
            display_events['permission_mask'] = display_events['permission_mask'].map(permission_mask_label)
            display_events['permission_result'] = display_events['permission_result'].map(permission_result_label)
            selection = st.dataframe(display_events, hide_index=True,
                                     on_select='rerun', selection_mode='single-row', key='events', width='stretch')
            st.caption('Latest 200 matching records. Select a row to inspect the complete normalized and original event.')
            if selection.selection.rows:
                index = selection.selection.rows[0]
                if index < len(events):
                    detail, _ = frame('SELECT normalized_event FROM events WHERE event_id = ?', [events.iloc[index]['event_id']])
                    st.json(json.loads(detail.iloc[0]['normalized_event']))

if view == 'SQL':
    st.subheader('Query captured events')
    st.caption('One read-only SELECT · Up to 500 rows · 5-second timeout · File access disabled. Explore filters do not apply here.')
    with st.expander('Available fields'):
        schema, _ = frame("SELECT table_name, column_name, data_type FROM information_schema.columns WHERE table_name IN ('security_events', 'process_lifecycles', 'agent_spans', 'spans') ORDER BY table_name, ordinal_position")
        st.dataframe(schema, hide_index=True, width='stretch')
        st.code("SELECT normalized_event->'tetragon' AS original_event FROM security_events LIMIT 1", language='sql')
    with st.form('sql_query'):
        sql = st.text_area('SQL', value='SELECT category, count(*) AS records\nFROM security_events\nGROUP BY category\nORDER BY records DESC', height=150)
        submitted = st.form_submit_button('Run query', type='primary')
    if submitted:
        try:
            result, truncated = frame(sql)
            st.dataframe(result, hide_index=True, width='stretch')
            st.caption(f'{len(result):,} rows shown' + ('; result limited to 500 rows.' if truncated else '.'))
        except (ValueError, duckdb.Error) as error:
            st.error(f'Query failed: {error}')
