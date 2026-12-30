"""OTLP import, attribution, replay, and partial-input boundaries."""

import datetime
import json
from pathlib import Path
import tempfile
import time
import unittest

from src.datastore_ui.store import Store
from src.datastore_ui.correlation import all_run_events, run_events
from src.discovery.docker_discovery import Inventory
from src.ingestion.retain_events import retain
from test_datastore_ui import event


def batch(identity='a' * 12, trace_id='1' * 32, tool='read_document'):
    start = 1793188800000000000  # 2026-10-28T12:00:00Z
    return {'resourceSpans': [{'resource': {'attributes': [
        {'key': 'service.name', 'value': {'stringValue': 'workspace-assistant'}},
        {'key': 'service.instance.id', 'value': {'stringValue': identity}},
        {'key': 'process.pid', 'value': {'intValue': 1}}]},
        'scopeSpans': [{'scope': {'name': 'demo'}, 'spans': [
            {'traceId': trace_id, 'spanId': 'a' * 16, 'name': 'workspace-investigation',
             'startTimeUnixNano': start, 'endTimeUnixNano': start + 100000000,
             'attributes': [{'key': 'demo.run_id', 'value': {'stringValue': trace_id[:8]}},
                            {'key': 'demo.mode', 'value': {'stringValue': 'test'}}]},
            {'traceId': trace_id, 'spanId': 'b' * 16, 'parentSpanId': 'a' * 16,
             'name': 'execute_tool ' + tool, 'startTimeUnixNano': start + 1000000,
             'endTimeUnixNano': start + 2000000,
             'attributes': [{'key': 'gen_ai.tool.name', 'value': {'stringValue': tool}},
                            {'key': 'gen_ai.operation.name', 'value': {'stringValue': 'execute_tool'}}]}]}]}]}


def discovery(path, identities=('a' * 64, 'b' * 64)):
    model = Inventory(path)
    model.reconcile({'ID': 'daemon', 'Name': 'test-host'}, [
        {'Id': identity, 'Names': ['/agent-' + identity[0]], 'State': 'running',
         'Labels': {'com.docker.compose.project': 'demo', 'com.docker.compose.service': 'agent'}}
        for identity in identities], time.time())
    model.state['watch_connected'] = True
    model.publish()
    return model


class TraceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.source = self.root / 'agent-traces'
        self.source.mkdir()
        self.file = self.source / 'events.jsonl'
        self.store = Store(self.root / 'staging', self.root / 'data')

    def tearDown(self):
        self.temporary.cleanup()

    def test_root_inference_walks_execution_ids_and_preserves_unlinked_events(self):
        capture = batch()
        capture['resourceSpans'][0]['resource']['attributes'].append({
            'key': 'process.executable.path', 'value': {'stringValue': '/agent'}})
        self.file.write_text(json.dumps(capture) + '\n')
        self.store.import_latest_traces()
        self.store.sync_discovery(discovery(self.root / 'docker.json').path)
        self.store.source.mkdir()
        runtime = self.store.source / 'events.jsonl'

        def execution(number, binary, pid, timestamp, parent=None):
            row = event(number)
            row['process'].update(binary=binary, pid=pid)
            row['timestamp'] = timestamp
            if parent:
                row['parent'] = {'exec_id': parent}
            return row

        before = '2026-10-28T11:59:59Z'
        during = '2026-10-28T12:00:00.001500Z'
        records = [execution(1, '/agent', 10, before),
                   execution(2, '/bin/sh', 20, during, 'ui-test:1'),
                   execution(3, '/python', 20, during, 'ui-test:2'),
                   execution(4, '/python', 30, during, 'missing')]
        file_check = event(1, 'file')
        file_check['timestamp'] = during
        records.append(file_check)
        child_exit = execution(3, '/python', 20, '2026-10-28T12:00:00.002500Z', 'ui-test:2')
        child_exit['event_type'] = 'process_exit'
        child_exit['tetragon'] = {'process_exit': {'status': 23}}
        records.append(child_exit)

        def import_records():
            runtime.write_text(''.join(json.dumps(row) + '\n' for row in records))
            self.store.import_latest()

        import_records()
        root = capture['resourceSpans'][0]['scopeSpans'][0]['spans'][0]
        args = (self.store, root['traceId'], 'a' * 64, 'test-host',
                root['startTimeUnixNano'], root['endTimeUnixNano'])
        columns, rows, _ = run_events(*args)
        self.assertEqual([(row[columns.index('event_type')], row[columns.index('exit_status')])
                          for row in rows if row[columns.index('exit_status')] is not None],
                         [('process_exit', 23)])
        by_exec = dict(zip((r[columns.index('process_exec_id')] for r in rows),
                           (r[columns.index('process_link')] for r in rows)))
        self.assertEqual(by_exec, {'ui-test:1': 'Inferred agent process',
                                   'ui-test:2': 'Observed descendant',
                                   'ui-test:3': 'Observed descendant',
                                   'ui-test:4': 'Container/time candidate'})
        _, cross_rows, _ = all_run_events(self.store,
            "SELECT process_exec_id, process_link FROM correlated_events WHERE trace_id = '" + root['traceId'] + "'")
        self.assertEqual(dict(cross_rows), by_exec)

        records.append(execution(5, '/agent', 50, before))
        import_records()
        self.assertEqual({r[columns.index('process_link')] for r in run_events(*args)[1]},
                         {'Container/time candidate'})

    def test_late_trace_and_overlaps_preserve_runtime_candidates(self):
        self.store.source.mkdir()
        timestamp = '2026-10-28T12:00:00.001500Z'
        candidate = event(1, 'file')
        candidate['timestamp'] = timestamp
        foreign = event(2, 'network')
        foreign['timestamp'] = timestamp
        foreign['container']['id_prefix'] = 'b' * 31
        outside = event(3)
        outside['timestamp'] = '2026-10-28T12:00:01Z'
        (self.store.source / 'events.jsonl').write_text(
            ''.join(json.dumps(record) + '\n' for record in [candidate, foreign, outside]))
        self.store.import_latest()
        self.store.sync_discovery(discovery(self.root / 'docker.json').path)
        projected = batch()
        projected['correlation_schema_version'] = 1
        resource = projected['resourceSpans'][0]
        resource['container_identity'] = 'a' * 12
        spans = resource['scopeSpans'][0]['spans']
        for span, tool in zip(spans, [None, 'read_document']):
            span['correlation'] = {'start_ns': span['startTimeUnixNano'],
                                   'end_ns': span['endTimeUnixNano'],
                                   'run_id': 'run-a' if tool is None else None, 'tool_name': tool}
        root = spans[0]
        with self.file.open('w') as capture:
            capture.write(json.dumps(projected) + '\n')
        self.store.import_latest_traces()
        args = (self.store, root['traceId'], 'a' * 64, 'test-host',
                root['startTimeUnixNano'], root['endTimeUnixNano'])
        _, rows, _ = run_events(*args)
        self.assertEqual([(row[1], row[-1]) for row in rows],
                         [(1.5, 'Same container, during read_document')])
        duplicate_tool = {**spans[1], 'spanId': 'c' * 16}
        spans.append(duplicate_tool)
        self.file.write_text(json.dumps(projected) + '\n')
        self.store.import_latest_traces()
        self.assertEqual([row[-1] for row in run_events(*args)[1]],
                         ['Ambiguous: overlapping tool spans'])
        with self.file.open('a') as capture:
            capture.write(json.dumps(batch(trace_id='2' * 32)) + '\n')
        self.store.import_latest_traces()
        self.store.import_latest_traces()
        self.assertEqual([row[-1] for row in run_events(*args)[1]],
                         ['Ambiguous: overlapping observed runs'])
        _, cross_rows, _ = all_run_events(
                self.store, "SELECT association, overlapping_runs FROM correlated_events WHERE trace_id = '" + root['traceId'] + "'")
        self.assertEqual(cross_rows, [('Ambiguous: overlapping observed runs', 1)])

    def test_correlated_events_exposes_tool_matches_and_keeps_stable_evidence(self):
        capture = batch()
        resource = capture['resourceSpans'][0]
        resource['resource']['attributes'].append({
            'key': 'process.executable.path', 'value': {'stringValue': '/nodejs/bin/node'}})
        root, tool = resource['scopeSpans'][0]['spans']
        expected = {**tool, 'spanId': 'c' * 16,
                    'startTimeUnixNano': root['startTimeUnixNano'] + 3000000,
                    'endTimeUnixNano': root['startTimeUnixNano'] + 4000000,
                    'attributes': [{'key': 'gen_ai.tool.name', 'value': {'stringValue': 'fetch_documentation'}}]}
        resource['scopeSpans'][0]['spans'].append(expected)
        self.file.write_text(json.dumps(capture) + '\n')
        self.store.import_latest_traces()
        self.store.sync_discovery(discovery(self.root / 'docker.json').path)
        self.store.source.mkdir()
        records = [event(1)]
        records[0]['timestamp'] = '2026-10-28T11:59:59Z'
        for index, time_fraction in enumerate(('001500', '003500', '005500'), 1):
            attempt = event(1, 'network')
            attempt['timestamp'] = f'2026-10-28T12:00:00.{time_fraction}Z'
            attempt['tetragon']['time'] = attempt['timestamp']
            attempt['network'].update(observation='connect_attempt', protocol='IPPROTO_TCP',
                                      destination_port=8080 + index)
            records.append(attempt)
        (self.store.source / 'events.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in records))
        self.store.import_latest()

        def results():
            columns, rows, _ = run_events(self.store, root['traceId'], 'a' * 64, 'test-host',
                                          root['startTimeUnixNano'], root['endTimeUnixNano'],
                                          select="SELECT * FROM correlated_events WHERE event_kind = 'tcp_connect_attempt' ORDER BY offset_ms")
            return [dict(zip(columns, row)) for row in rows]

        first = results()
        self.assertEqual([row['tool_name'] for row in first], ['read_document', 'fetch_documentation', None])
        self.assertEqual([row['tool_span_matches'] for row in first], [1, 1, 0])
        self.assertEqual([row['overlapping_runs'] for row in first], [0, 0, 0])
        self.assertEqual(first[0]['span_id'], tool['spanId'])
        self.assertEqual(first[0]['target'], '127.0.0.1:8081')
        self.store.import_latest()
        self.store.import_latest_traces()
        self.assertEqual(results(), first)
        resource['scopeSpans'][0]['spans'].append({**tool, 'spanId': 'd' * 16})
        self.file.write_text(json.dumps(capture) + '\n')
        self.store.import_latest_traces()
        overlap = next(row for row in results() if row['event_id'] == first[0]['event_id'])
        self.assertEqual(overlap['tool_span_matches'], 2)
        self.assertIsNone(overlap['span_id'])
        self.assertIsNone(overlap['tool_name'])

    def test_cross_trace_query_preserves_per_run_correlation(self):
        captures = [batch(), batch('b' * 12, '2' * 32, 'read_fake_secret')]
        self.file.write_text(''.join(json.dumps(value) + '\n' for value in captures))
        self.store.import_latest_traces()
        self.store.sync_discovery(discovery(self.root / 'docker.json').path)
        self.store.source.mkdir()
        records = []
        for index, prefix in enumerate(('a', 'b'), 1):
            record = event(index, 'file')
            record['container']['id_prefix'] = prefix * 31
            record['timestamp'] = '2026-10-28T12:00:00.001500Z'
            records.append(record)
        (self.store.source / 'events.jsonl').write_text(
            ''.join(json.dumps(record) + '\n' for record in records))
        self.store.import_latest()
        columns, rows, _ = all_run_events(self.store, "SELECT trace_id, tool_name, process_link FROM correlated_events ORDER BY trace_id")
        self.assertEqual(rows, [('1' * 32, 'read_document', 'Container/time candidate'),
                                ('2' * 32, 'read_fake_secret', 'Container/time candidate')])
        from src.datastore_ui.agent_view import QUERY_TEMPLATES
        for template in QUERY_TEMPLATES.values():
            all_run_events(self.store, template)
        for capture, identity in zip(captures, ('a' * 64, 'b' * 64)):
            root = capture['resourceSpans'][0]['scopeSpans'][0]['spans'][0]
            query = "SELECT trace_id, tool_name, process_link FROM correlated_events"
            _, scoped, _ = run_events(self.store, root['traceId'], identity, 'test-host',
                                      root['startTimeUnixNano'], root['endTimeUnixNano'], select=query)
            self.assertIn(scoped[0], rows)

    def test_duplicate_retry_growth_partial_tail_and_original_preservation(self):
        first = batch()
        partial = json.dumps(batch('b' * 12, '2' * 32))
        self.file.write_text(json.dumps(first) + '\n' + partial[:20])
        self.assertEqual(self.store.import_latest_traces()[0]['inserted_spans'], 2)
        self.assertEqual(self.store.import_latest_traces()[0]['inserted_spans'], 0)
        self.file.write_text(json.dumps(first) + '\n' + partial + '\n')
        self.assertEqual(self.store.import_latest_traces()[0]['inserted_spans'], 2)
        reopened = Store(self.root / 'staging', self.root / 'data')
        self.assertEqual(reopened.query('SELECT count(*) FROM spans')[1], [(4,)])
        original = json.loads(reopened.query("SELECT original FROM spans WHERE trace_id=? AND span_id=?", ['1' * 32, 'b' * 16])[1][0][0])
        self.assertEqual(original['span'], first['resourceSpans'][0]['scopeSpans'][0]['spans'][1])
        self.assertEqual(original['resource'], first['resourceSpans'][0]['resource'])

    def test_invalid_batch_rolls_back_all_spans_and_ledger(self):
        invalid = batch()
        invalid['resourceSpans'][0]['scopeSpans'][0]['spans'][1]['traceId'] = 'broken'
        self.file.write_text(json.dumps(batch()) + '\n' + json.dumps(invalid) + '\n')
        with self.assertRaisesRegex(ValueError, 'invalid OTLP'):
            self.store.import_latest_traces()
        self.assertEqual(self.store.query('SELECT count(*) FROM spans')[1], [(0,)])
        self.assertEqual(self.store.query('SELECT count(*) FROM span_batches')[1], [(0,)])
        self.assertTrue(self.file.exists())

    def test_late_discovery_ambiguity_and_unsupported_instance_identity(self):
        self.file.write_text(json.dumps(batch()) + '\n')
        self.store.import_latest_traces()
        self.assertEqual(self.store.query('SELECT DISTINCT attribution FROM agent_spans')[1], [('unmatched',)])
        meta = discovery(self.root / 'docker.json')
        self.store.sync_discovery(meta.path)
        self.assertEqual(self.store.query('SELECT DISTINCT attribution, discovered_container_id FROM agent_spans')[1], [('matched', 'a' * 64)])
        meta.state['instances'].append(dict(meta.state['instances'][0], container_id='a' * 12 + 'c' * 52))
        meta.publish()
        self.store.sync_discovery(meta.path)
        self.assertEqual(self.store.query('SELECT DISTINCT attribution, discovered_container_id FROM agent_spans')[1], [('ambiguous', None)])
        self.file.write_text(json.dumps(batch('custom-hostname', '3' * 32)) + '\n')
        self.store.import_latest_traces()
        self.assertEqual(self.store.query('SELECT DISTINCT attribution FROM agent_spans WHERE trace_id=?', ['3' * 32])[1], [('unmatched',)])

    def test_retention_expires_spans_snapshots_and_prevents_replay(self):
        self.file.write_text(json.dumps(batch()) + '\n')
        self.store.import_latest_traces()
        cutoff = datetime.datetime(2026, 10, 29, tzinfo=datetime.timezone.utc)
        preview = retain(self.root / 'data', cutoff, 10**8)
        self.assertEqual(preview['expired_spans'], 2)
        self.assertEqual(self.store.query('SELECT count(*) FROM spans')[1], [(2,)])
        retain(self.root / 'data', cutoff, 10**8, apply=True)
        self.assertEqual(self.store.query('SELECT count(*) FROM spans')[1], [(0,)])
        self.assertEqual(list((self.root / 'data' / 'trace-captures').glob('*.jsonl')), [])
        # A new overlapping batch must honor the persisted event-time cutoff.
        self.file.write_text(json.dumps(batch()) + '\n\n')
        self.assertEqual(self.store.import_latest_traces()[0]['inserted_spans'], 0)
        self.assertTrue(self.file.exists())


if __name__ == '__main__':
    unittest.main()
