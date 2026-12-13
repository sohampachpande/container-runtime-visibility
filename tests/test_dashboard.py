"""Run UI interaction checks when the optional Streamlit dependency is installed."""

import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_datastore_ui import event


@unittest.skipUnless(importlib.util.find_spec('streamlit'), 'Install datastore_ui/requirements.txt for UI checks')
class DashboardTests(unittest.TestCase):
    def setUp(self):
        import streamlit
        streamlit.cache_resource.clear()

    def tearDown(self):
        import streamlit
        streamlit.cache_resource.clear()

    def test_native_service_scope_and_missing_discovery_warning(self):
        from streamlit.testing.v1 import AppTest
        from discovery.docker_discovery import Inventory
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
                app = AppTest.from_file('datastore_ui/app.py', default_timeout=15).run()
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

    def test_empty_state_and_import_query_flow(self):
        from streamlit.testing.v1 import AppTest

        with tempfile.TemporaryDirectory(prefix='runtime-visibility-dashboard-test-') as directory:
            root = Path(directory)
            source = root / 'staging'
            source.mkdir()
            with patch.dict(os.environ, {'STAGING_DIR': str(source), 'DATASTORE_DIR': str(root / 'data'),
                                         'MONITORED_CONTAINER_ID': 'a' * 64}):
                app = AppTest.from_file('datastore_ui/app.py', default_timeout=15).run()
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
                workload = next(select for select in app.selectbox if select.label == 'Workload')
                self.assertEqual(workload.value, 'Selected workload')
                workload.set_value('All workloads').run()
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
