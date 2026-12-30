"""Own the local database and publish immutable snapshots of append-only JSONL."""

import hashlib
import json
import time
import os
from pathlib import Path
import tempfile
import threading

import duckdb

from src.ingestion.ingest_events import EVENT_TABLE, ingest_batch, project
from src.datastore_ui.traces import SPAN_TABLE, SPAN_VIEW, project_spans


VIEW = '''CREATE OR REPLACE VIEW security_events AS
    SELECT event_id, event_time, event_type, events.host_name, process_exec_id,
           events.container_id_prefix,
           lookup.container_id AS discovered_container_id, lookup.name AS container_name,
           lookup.project AS compose_project, lookup.service AS compose_service,
           lookup.workload_key,
           CASE WHEN lookup.matches > 1 THEN 'ambiguous'
                WHEN lookup.matches = 1 THEN 'matched' ELSE 'unmatched' END AS attribution,
           coalesce(normalized_event->>'category', CASE
               WHEN event_type IN ('process_exec', 'process_exit') THEN 'process'
               ELSE 'other' END) AS category,
           normalized_event->'process'->>'binary' AS executable,
           normalized_event->'process'->>'arguments' AS arguments,
           normalized_event->'file'->>'path' AS file_path,
           TRY_CAST(normalized_event->'file'->>'permission_mask' AS INTEGER) AS permission_mask,
           TRY_CAST(normalized_event->'file'->>'permission_result' AS INTEGER) AS permission_result,
           normalized_event->'network'->>'destination_ip' AS destination_ip,
           TRY_CAST(normalized_event->'network'->>'destination_port' AS INTEGER) AS destination_port,
           normalized_event->'network'->>'state' AS socket_state,
           normalized_event
    FROM events LEFT JOIN workload_lookup AS lookup
      ON events.host_name = lookup.host_name
     AND events.container_id_prefix = lookup.container_id_prefix'''

IMPORT_CHUNK_BYTES = 8 * 1024 * 1024

LIFECYCLES = '''CREATE OR REPLACE VIEW process_lifecycles AS
    WITH grouped AS (
        SELECT host_name, coalesce(nullif(process_exec_id, ''), 'event:' || event_id) AS lifecycle_id,
               any_value(nullif(process_exec_id, '')) AS process_exec_id,
               any_value(container_id_prefix) AS container_id_prefix,
               max(event_time) AS event_time,
               min(event_time) FILTER (WHERE event_type = 'process_exec') AS executed_at,
               max(event_time) FILTER (WHERE event_type = 'process_exit') AS exited_at,
               arg_min(event_id, event_time) AS first_event_id,
               arg_min(event_id, event_time) FILTER (WHERE event_type = 'process_exec') AS execution_event_id,
               arg_max(event_id, event_time) FILTER (WHERE event_type = 'process_exit') AS exit_event_id
        FROM events WHERE event_type IN ('process_exec', 'process_exit')
        GROUP BY host_name, lifecycle_id
    ), details AS (
        SELECT grouped.*,
               context.normalized_event->'process'->>'binary' AS executable,
               context.normalized_event->'process'->>'arguments' AS arguments,
               context.normalized_event->'parent'->>'binary' AS parent_executable,
               coalesce(TRY_CAST(context.normalized_event->'process'->>'start_time' AS TIMESTAMPTZ), executed_at) AS started_at,
               TRY_CAST(exited.normalized_event->'tetragon'->'process_exit'->>'status' AS INTEGER) AS exit_status,
               exited.normalized_event->'tetragon'->'process_exit'->>'signal' AS exit_signal,
               execution_event_id IS NOT NULL AS execution_seen,
               exit_event_id IS NOT NULL AS exit_seen, 'process' AS category
        FROM grouped
        JOIN events AS context ON context.event_id = coalesce(execution_event_id, first_event_id)
        LEFT JOIN events AS exited ON exited.event_id = exit_event_id
    )
    SELECT *, CASE WHEN exited_at >= started_at THEN
               date_diff('microseconds', started_at, exited_at) / 1000000.0
           END AS duration_seconds,
           CASE WHEN exit_seen THEN 'Exit observed' ELSE 'No exit observed' END AS observation
    FROM details'''


def snapshot(source, directory):
    """Copy the initial complete-line prefix; later appends wait for next import."""
    directory.mkdir(parents=True, exist_ok=True)
    with source.open('rb') as capture, tempfile.TemporaryDirectory(dir=directory) as temporary:
        before = os.fstat(capture.fileno())
        remaining = before.st_size
        partial = Path(temporary) / 'capture.jsonl'
        digest = hashlib.sha256()
        rows = 0
        with partial.open('wb') as output:
            while remaining:
                line = capture.readline(remaining)
                remaining -= len(line)
                if not line.endswith(b'\n'):
                    break
                output.write(line)
                digest.update(line)
                rows += bool(line.strip())
        after = os.fstat(capture.fileno())
        if after.st_size < before.st_size or source.stat().st_ino != before.st_ino:
            raise ValueError(f'Staging file was truncated or replaced during capture: {source.name}')
        if not rows:
            return None
        completed = directory / f'{digest.hexdigest()}.jsonl'
        partial.chmod(0o600)
        try:
            os.link(partial, completed)
        except FileExistsError:
            pass
        return completed


class Store:
    """One cached owner per UI process; a lock also serializes browser sessions."""

    def __init__(self, source, directory, trace_source=None):
        self.source = Path(source)
        self.trace_source = Path(trace_source) if trace_source else self.source.parent / 'agent-traces'
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.database = self.directory / 'events.duckdb'
        self.lock = threading.Lock()
        with duckdb.connect(str(self.database), config={'threads': 1, 'memory_limit': '128MB'}) as connection:
            connection.execute(f'CREATE TABLE IF NOT EXISTS events ({EVENT_TABLE}, PRIMARY KEY (event_id))')
            connection.execute('''CREATE TABLE IF NOT EXISTS workload_lookup (
                host_name VARCHAR, container_id_prefix VARCHAR, matches BIGINT,
                container_id VARCHAR, name VARCHAR, project VARCHAR, service VARCHAR, workload_key VARCHAR)''')
            connection.execute('ALTER TABLE workload_lookup ADD COLUMN IF NOT EXISTS present BOOLEAN DEFAULT false')
            connection.execute(VIEW)
            connection.execute(LIFECYCLES)
            connection.execute(f'CREATE TABLE IF NOT EXISTS spans ({SPAN_TABLE})')
            connection.execute('''CREATE TABLE IF NOT EXISTS span_batches (
                batch_id VARCHAR PRIMARY KEY, source_spans BIGINT, latest_end_ns BIGINT)''')
            connection.execute(SPAN_VIEW)

    def sync_discovery(self, source):
        """Refresh query-time metadata; original events and snapshots never change."""
        state = json.loads(Path(source).read_text())
        if state.get('version') != 1 or not isinstance(state.get('instances'), list):
            raise ValueError('Unsupported discovery snapshot')
        fields = ['host_name', 'container_id', 'name', 'project', 'service', 'workload_key']
        records = []
        identities = set()
        for item in state['instances']:
            identity = item['container_id']
            if not isinstance(identity, str) or len(identity) != 64 or any(c not in '0123456789abcdef' for c in identity):
                raise ValueError('Invalid discovered container identity')
            if not isinstance(item['host_name'], str) or not item['host_name']:
                raise ValueError('Missing discovery host identity')
            key = (item['host_name'], identity)
            if key in identities:
                raise ValueError('Duplicate discovered instance')
            identities.add(key)
            row = [item.get(field) for field in fields]
            if any(value is not None and not isinstance(value, str) for value in row):
                raise ValueError('Invalid discovery metadata')
            records.append([*row, item.get('deleted_at') is None and item.get('state') != 'deleted'])
        with self.lock, duckdb.connect(str(self.database), config={'threads': 1, 'memory_limit': '128MB'}) as connection:
            connection.execute('BEGIN TRANSACTION')
            try:
                connection.execute('CREATE TEMP TABLE discovered (host_name VARCHAR, container_id VARCHAR, name VARCHAR, project VARCHAR, service VARCHAR, workload_key VARCHAR, present BOOLEAN)')
                if records:
                    connection.executemany('INSERT INTO discovered VALUES (?,?,?,?,?,?,?)', records)
                connection.execute('DELETE FROM workload_lookup')
                connection.execute('''INSERT INTO workload_lookup
                    SELECT host_name, substr(container_id, 1, prefix_length), count(*),
                           CASE WHEN count(*) = 1 THEN any_value(container_id) END,
                           CASE WHEN count(*) = 1 THEN any_value(name) END,
                           CASE WHEN count(*) = 1 THEN any_value(project) END,
                           CASE WHEN count(*) = 1 THEN any_value(service) END,
                           CASE WHEN count(*) = 1 THEN any_value(workload_key) END,
                           count(*) = 1 AND bool_or(present)
                    FROM discovered CROSS JOIN range(12, 65) AS prefixes(prefix_length)
                    GROUP BY host_name, substr(container_id, 1, prefix_length)''')
                connection.execute('COMMIT')
            except Exception:
                connection.execute('ROLLBACK')
                raise
        age = time.time() - state.get('inventory_at', 0)
        return {'healthy': 0 <= age < 65 and state.get('watch_connected') is True and not state.get('error'),
                'instances': len(records), 'inventory_age_seconds': age,
                'watch_connected': state.get('watch_connected', False)}

    def import_latest(self):
        results = []
        with self.lock:
            for source in sorted(self.source.glob('*.jsonl')):
                with tempfile.TemporaryDirectory(dir=self.directory) as temporary:
                    completed = snapshot(source, Path(temporary))
                    if completed is None:
                        continue
                    if completed.stat().st_size <= IMPORT_CHUNK_BYTES:
                        published = snapshot(completed, self.directory / 'captures')
                        results.append(ingest_batch(published, self.directory / 'parquet', self.database))
                        continue
                    # Check envelope syntax before publishing or importing any chunk.
                    with completed.open('rb') as capture:
                        for number, line in enumerate(capture, 1):
                            if line.strip():
                                try:
                                    project(json.loads(line))
                                except (ValueError, TypeError) as error:
                                    raise ValueError(f'{source.name}:{number}: {error}') from error
                    chunk = Path(temporary) / 'chunk.jsonl'
                    with completed.open('rb') as capture:
                        while True:
                            size = 0
                            has_records = False
                            with chunk.open('wb') as output:
                                while size < IMPORT_CHUNK_BYTES:
                                    line = capture.readline()
                                    if not line:
                                        break
                                    output.write(line)
                                    size += len(line)
                                    has_records = has_records or bool(line.strip())
                            if not size:
                                break
                            if has_records:
                                published = snapshot(chunk, self.directory / 'captures')
                                results.append(ingest_batch(published, self.directory / 'parquet', self.database))
        return results

    def import_latest_traces(self):
        results = []
        with self.lock:
            for source in sorted(self.trace_source.glob('*.jsonl')):
                completed = snapshot(source, self.directory / 'trace-captures')
                if completed is None:
                    continue
                batch_id = completed.stem
                with duckdb.connect(str(self.database), config={'threads': 1, 'memory_limit': '128MB'}) as connection:
                    if connection.execute('SELECT 1 FROM span_batches WHERE batch_id = ?', [batch_id]).fetchone():
                        results.append({'source_spans': 0, 'inserted_spans': 0})
                        continue
                    connection.execute('BEGIN TRANSACTION')
                    try:
                        has_cutoff = connection.execute("SELECT count(*) FROM information_schema.tables WHERE table_name = 'retention_state'").fetchone()[0]
                        cutoff = connection.execute('SELECT epoch_ns(max(cutoff)) FROM retention_state').fetchone()[0] if has_cutoff else None
                        before = connection.execute('SELECT count(*) FROM spans').fetchone()[0]
                        count, latest = 0, 0
                        with completed.open() as capture:
                            for number, line in enumerate(capture, 1):
                                if not line.strip():
                                    continue
                                try:
                                    rows = list(project_spans(json.loads(line)))
                                except (ValueError, KeyError, TypeError) as error:
                                    raise ValueError(f'{source.name}:{number}: invalid OTLP batch: {error}') from error
                                count += len(rows)
                                latest = max([latest, *(row[5] for row in rows)])
                                retained = [row for row in rows if cutoff is None or row[5] >= cutoff]
                                if retained:
                                    connection.executemany('INSERT INTO spans VALUES (' + ','.join('?' for _ in retained[0]) + ') ON CONFLICT DO NOTHING', retained)
                        inserted = connection.execute('SELECT count(*) FROM spans').fetchone()[0] - before
                        connection.execute('INSERT INTO span_batches VALUES (?,?,?)', [batch_id, count, latest])
                        connection.execute('COMMIT')
                        results.append({'source_spans': count, 'inserted_spans': inserted})
                    except Exception:
                        connection.execute('ROLLBACK')
                        raise
        return results

    def lifecycles(self, where='', parameters=None):
        # Bound identities before joining wide JSON payloads. LIMIT after those
        # joins can still exhaust the query budget on historical infrastructure.
        _, keys, _ = self.query('''SELECT host_name,
            coalesce(nullif(process_exec_id, ''), 'event:' || event_id) AS lifecycle_id
            FROM (SELECT * FROM security_events
                  WHERE event_type IN ('process_exec', 'process_exit')) AS processes''' +
            where + ' GROUP BY host_name, lifecycle_id ORDER BY max(event_time) DESC, lifecycle_id LIMIT 200', parameters)
        condition = 'false'
        values = []
        if keys:
            condition = '(host_name, lifecycle_id) IN (' + ','.join('(?,?)' for _ in keys) + ')'
            values = [value for key in keys for value in key]
        return self.query('''SELECT lifecycle_id, executable, parent_executable,
            started_at, exited_at, duration_seconds, exit_status, exit_signal,
            observation, arguments, container_id_prefix, host_name, execution_seen,
            first_event_id, execution_event_id, exit_event_id
            FROM process_lifecycles WHERE ''' + condition +
            ' ORDER BY event_time DESC, lifecycle_id', values)

    def query(self, sql, parameters=None):
        """Return up to 500 rows from one SELECT, with local file access disabled."""
        with self.lock, duckdb.connect(str(self.database), read_only=True, config={
                'threads': 1, 'memory_limit': '128MB', 'enable_external_access': False,
                'autoload_known_extensions': False, 'autoinstall_known_extensions': False}) as connection:
            statements = connection.extract_statements(sql)
            if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
                raise ValueError('Enter one SELECT query. Database changes are disabled.')
            timer = threading.Timer(5, connection.interrupt)
            timer.start()
            try:
                result = connection.execute(sql, parameters or [])
                columns = [column[0] for column in result.description]
                rows = result.fetchmany(501)
                return columns, rows[:500], len(rows) > 500
            finally:
                timer.cancel()
                timer.join()
