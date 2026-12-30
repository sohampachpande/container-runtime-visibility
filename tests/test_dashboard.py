"""Run UI interaction checks when the optional Streamlit dependency is installed."""

import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_datastore_ui import event


@unittest.skipUnless(importlib.util.find_spec('streamlit'), 'Install src/datastore_ui/requirements.txt for UI checks')
class DashboardTests(unittest.TestCase):
    def setUp(self):
        import streamlit
        streamlit.cache_resource.clear()

    def tearDown(self):
        import streamlit
        streamlit.cache_resource.clear()

    def test_native_service_scope_and_missing_discovery_warning(self):
        from streamlit.testing.v1 import AppTest
        from src.discovery.docker_discovery import Inventory
        import time

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'staging'
            source.mkdir()
            metadata = root / 'docker.json'
            model = Inventory(metadata)
            model.reconcile({'ID': 'daemon', 'Name': 'test-host'}, [{
                'Id': 'a' * 64, 'Names': ['/agent-1'], 'State': 'running',
                'Labels': {'com.docker.compose.project': 'native', 'com.docker.compose.service': 'agent'}}], time.time())
            model.state['watch_connected'] = True
            model.publish()
            (source / 'events.jsonl').write_text(json.dumps(event(1)) + '\n')
            with patch.dict(os.environ, {'STAGING_DIR': str(source), 'DATASTORE_DIR': str(root / 'data'),
                                         'DISCOVERY_FILE': str(metadata), 'MONITORED_COMPOSE_PROJECT': 'native',
                                         'MONITORED_COMPOSE_SERVICE': 'agent'}):
                app = AppTest.from_file('src/datastore_ui/app.py', default_timeout=15).run()
                next(button for button in app.button if button.label == 'Import latest').click().run()
                self.assertEqual(len(app.exception), 0)
                self.assertEqual(app.metric[0].value, '1')
                model.state['watch_connected'] = False
                model.publish()
                app.run()
                self.assertTrue(any('stale or disconnected' in warning.value for warning in app.warning))
                metadata.unlink()
                app.run()
                self.assertTrue(any('unavailable' in warning.value for warning in app.warning))
                # Cached mapping remains available while discovery is absent.
                self.assertEqual(app.metric[0].value, '1')

    def test_container_and_trace_selection_scope_explore_tabs(self):
        from streamlit.testing.v1 import AppTest
        from test_traces import batch, discovery

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / 'staging'
            source.mkdir()
            traces = root / 'agent-traces'
            traces.mkdir()
            records = [event(1), event(2, 'file'), event(3), event(4)]
            for record in records[2:]:
                record['container']['id_prefix'] = 'b' * 31
            (source / 'events.jsonl').write_text(''.join(json.dumps(record) + '\n' for record in records))
            foreign = batch('b' * 12)
            foreign['resourceSpans'][0]['scopeSpans'][0]['spans'] = [{
                **foreign['resourceSpans'][0]['scopeSpans'][0]['spans'][1],
                'spanId': 'c' * 16, 'name': 'foreign-container-span'}]
            (traces / 'events.jsonl').write_text(''.join(json.dumps(value) + '\n' for value in
                [batch(), batch('b' * 12, '2' * 32, 'fetch_documentation'), foreign]))
            meta = discovery(root / 'docker.json')
            # Another Compose project shares the daemon and has both evidence types.
            outsider = event(5)
            outsider['container']['id_prefix'] = 'c' * 31
            with (source / 'events.jsonl').open('a') as output:
                output.write(json.dumps(outsider) + '\n')
            with (traces / 'events.jsonl').open('a') as output:
                output.write(json.dumps(batch('c' * 12, '3' * 32)) + '\n')
            meta.record('c' * 64, 'other-agent', {'com.docker.compose.project': 'other',
                        'com.docker.compose.service': 'agent'}, 'running', 1)
            meta.record('d' * 64, 'removed-agent', {'com.docker.compose.project': 'demo',
                        'com.docker.compose.service': 'agent'}, 'deleted', 1)
            meta.record('e' * 64, 'agent-docs', {'com.docker.compose.project': 'demo',
                        'com.docker.compose.service': 'agent-docs'}, 'running', 1)
            meta.state['instances'][1]['state'] = 'exited'
            meta.publish()
            with patch.dict(os.environ, {'STAGING_DIR': str(source), 'TRACE_DIR': str(traces),
                    'DATASTORE_DIR': str(root / 'data'), 'DISCOVERY_FILE': str(meta.path),
                    'MONITORED_COMPOSE_PROJECT': 'demo', 'MONITORED_COMPOSE_SERVICE': 'agent'}):
                app = AppTest.from_file('src/datastore_ui/app.py', default_timeout=15).run()
                next(button for button in app.button if button.label == 'Import latest').click().run()
                self.assertEqual(len(app.exception), 0)
                self.assertEqual([tab.label for tab in app.tabs], ['eBPF Runtime Events', 'APM'])
                self.assertEqual([heading.value for heading in app.tabs[1].get('subheader')],
                                 ['Trace waterfall'])
                metrics = {metric.label: metric.value for metric in app.metric}
                self.assertEqual(metrics['Spans'], '2')
                self.assertEqual(metrics['Process'], '1')
                self.assertEqual(metrics['File'], '1')
                span_table = next(table.value for table in app.dataframe if 'name' in table.value.columns)
                self.assertNotIn('foreign-container-span', span_table['name'].tolist())
                app.radio[0].set_value('Lab').run()
                self.assertEqual(len(app.exception), 0)
                self.assertIn('Lab', [heading.value for heading in app.subheader])
                self.assertFalse(any(select.label in ('Trace', 'Container', 'Time window') for select in app.selectbox))
                self.assertIn('FROM correlated_events', app.text_area[0].value)
                self.assertTrue(next(table.value for table in app.dataframe
                                     if 'tool_name' in table.value.columns).empty)
                app.text_area[0].set_value('WITH scoped AS (SELECT * FROM correlated_events) SELECT count(*) AS events_in_run FROM scoped;')
                next(button for button in app.button if button.label == 'Run query').click().run()
                self.assertEqual(len(app.exception), 0)
                result = next(table.value for table in app.dataframe if 'events_in_run' in table.value.columns)
                self.assertEqual(result['events_in_run'].tolist(), [5])
                self.assertIn('1 rows shown', [caption.value for caption in app.caption])
                app.text_input[0].set_value('Test investigation')
                next(button for button in app.button if button.label == 'Save query and results').click().run()
                self.assertTrue(any(message.value == 'Investigation saved.' for message in app.success))
                self.assertEqual(next(select for select in app.selectbox
                                      if select.label == 'Saved query and results').options[0][:18],
                                 'Test investigation')
                app.text_area[0].set_value('SELECT 123 AS changed').run()
                next(button for button in app.button if button.label == 'Load saved SQL into editor').click().run()
                self.assertIn('events_in_run', app.text_area[0].value)
                template = next(select for select in app.selectbox if select.label == 'Query template')
                template.set_value('Fake-secret permission checks').run()
                self.assertIn("fake-secret.txt", app.text_area[0].value)
                app.text_area[0].set_value('SELECT event_id FROM correlated_events').run()
                template.set_value('All correlated events').run()
                self.assertIn('SELECT *', app.text_area[0].value)
                template.set_value('Fake-secret permission checks').run()
                self.assertEqual(app.text_area[0].value, 'SELECT event_id FROM correlated_events')
                template.set_value('File-only tool making a TCP attempt').run()
                self.assertIn('events_in_run', app.text_area[0].value)
                result = next(table.value for table in app.dataframe if 'events_in_run' in table.value.columns)
                self.assertEqual(result['events_in_run'].tolist(), [5])
                app.radio[0].set_value('Explore').run()
                self.assertNotIn('Findings', metrics)
                self.assertTrue(any('Deterministic demo' in info.value for info in app.info))
                self.assertEqual(next(select for select in app.selectbox if select.label == 'Trace').value, '1' * 32)
                next(select for select in app.selectbox if select.label == 'Container').set_value('b' * 64).run()
                self.assertEqual(len(app.exception), 0)
                metrics = {metric.label: metric.value for metric in app.metric}
                self.assertEqual(metrics['Process'], '2')
                self.assertEqual(metrics['File'], '0')
                trace_selector = next(select for select in app.selectbox if select.label == 'Trace')
                trace_selector.set_value('1' * 32).run()
                self.assertEqual(next(metric.value for metric in app.metric if metric.label == 'Spans'), '1')
                app.radio[0].set_value('Lab').run()
                self.assertFalse(any(select.label == 'Trace' for select in app.selectbox))
                app.radio[0].set_value('Explore').run()
                next(select for select in app.selectbox if select.label == 'Container').set_value('b' * 64).run()
                next(select for select in app.selectbox if select.label == 'Trace').set_value('2' * 32).run()
                self.assertEqual(next(metric.value for metric in app.metric if metric.label == 'Spans'), '2')
                next(button for button in app.button if button.label == 'Import latest').click().run()
                self.assertTrue(any('0 runtime events and 0 spans' in message.value for message in app.success))
                container = next(select for select in app.selectbox if select.label == 'Container')
                self.assertEqual(len(container.options), 3)
                self.assertFalse(any('other-agent' in option for option in container.options))
                self.assertFalse(any('removed-agent' in option or 'agent-docs' in option
                                     for option in container.options))
                container.set_value('all').run()
                metrics = {metric.label: metric.value for metric in app.metric}
                self.assertEqual(metrics['Process'], '3')
                self.assertEqual(metrics['File'], '1')
                self.assertEqual(len(next(select for select in app.selectbox if select.label == 'Trace').options), 2)

                with patch.dict(os.environ, {'MONITORED_COMPOSE_SERVICE': ''}):
                    app = AppTest.from_file('src/datastore_ui/app.py', default_timeout=15).run()
                    container = next(select for select in app.selectbox if select.label == 'Container')
                    self.assertEqual(container.value, 'all')
                    self.assertEqual(len(container.options), 4)
                    self.assertTrue(any('agent-docs' in option for option in container.options))
                    self.assertFalse(any('removed-agent' in option or 'other-agent' in option
                                         for option in container.options))

    def test_empty_state_and_import_query_flow(self):
        from streamlit.testing.v1 import AppTest

        with tempfile.TemporaryDirectory(prefix='runtime-visibility-dashboard-test-') as directory:
            root = Path(directory)
            source = root / 'staging'
            source.mkdir()
            with patch.dict(os.environ, {'STAGING_DIR': str(source), 'DATASTORE_DIR': str(root / 'data'),
                                         'MONITORED_CONTAINER_ID': 'a' * 64}):
                app = AppTest.from_file('src/datastore_ui/app.py', default_timeout=15).run()
                self.assertEqual(len(app.exception), 0)
                self.assertTrue(any('No imported events' in message.value for message in app.info))
                records = [event(1), event(2, 'file'), event(3, 'network')]
                infrastructure = event(4)
                infrastructure['container']['id_prefix'] = 'b' * 31
                records.append(infrastructure)
                (source / 'events.jsonl').write_text(''.join(json.dumps(record) + '\n' for record in records))
                next(button for button in app.button if button.label == 'Import latest').click().run()
                self.assertEqual(len(app.exception), 0)
                self.assertEqual([metric.value for metric in app.metric], ['1', '1', '1', '0'])
                table = next(item.value for item in app.dataframe if 'permission_mask' in item.value.columns)
                file_row = table[table['category'] == 'file'].iloc[0]
                self.assertEqual(file_row['permission_mask'], 'Read')
                self.assertEqual(file_row['permission_result'], 'Allowed')
                workload = next(select for select in app.selectbox if select.label == 'Container')
                self.assertEqual(workload.value, 'prefix:' + 'a' * 31)
                workload.set_value('all').run()
                self.assertEqual([metric.value for metric in app.metric], ['2', '1', '1', '0'])
                app.radio[0].set_value('SQL').run()
                app.text_area[0].set_value('SELECT category, count(*) AS records FROM security_events GROUP BY category ORDER BY category')
                next(button for button in app.button if button.label == 'Run query').click().run()
                self.assertEqual(len(app.exception), 0)
                self.assertEqual(app.dataframe[-1].value['category'].tolist(), ['file', 'network', 'process'])
                self.assertEqual(app.radio[0].value, 'SQL')
                app.text_area[0].set_value('DELETE FROM events')
                next(button for button in app.button if button.label == 'Run query').click().run()
                self.assertTrue(any('one SELECT' in error.value for error in app.error))
                self.assertEqual(len(app.exception), 0)
