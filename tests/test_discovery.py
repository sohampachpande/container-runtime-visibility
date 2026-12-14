"""Native identity transitions and query-time enrichment preserve evidence."""

import json
from pathlib import Path
import tempfile
import time
import unittest

from src.discovery.docker_discovery import HISTORY_SECONDS, Inventory
from src.datastore_ui.store import Store
from test_datastore_ui import event


def container(identity, project='demo', service='agent'):
    return {'Id': identity, 'Names': ['/agent-1'], 'State': 'running',
            'Labels': {'com.docker.compose.project': project,
                       'com.docker.compose.service': service, 'secret': 'never-export'}}


def lifecycle(identity, action, timestamp=10):
    return {'Type': 'container', 'Action': action, 'time': timestamp,
            'Actor': {'ID': identity, 'Attributes': {
                'name': 'agent-2', 'com.docker.compose.project': 'demo',
                'com.docker.compose.service': 'agent'}}}


class DiscoveryTests(unittest.TestCase):
    def test_inventory_events_replacement_replicas_history_and_allowlist(self):
        with tempfile.TemporaryDirectory() as temporary:
            model = Inventory(Path(temporary) / 'docker.json')
            info = {'ID': 'daemon', 'Name': 'test-host'}
            first, second = 'a' * 64, 'b' * 64
            model.reconcile(info, [container(first)], 1)
            model.event(lifecycle(second, 'create'), 2)
            model.event(lifecycle(second, 'start'), 3)
            self.assertEqual(len(model.state['instances']), 2)
            self.assertEqual(len({row['workload_key'] for row in model.state['instances']}), 1)
            model.event(lifecycle(first, 'die'), 4)
            model.event(lifecycle(first, 'destroy'), 5)
            model.reconcile(info, [container(second)], 6)
            self.assertEqual(model.state['instances'][0]['deleted_at'], 5)
            model.publish()
            self.assertNotIn('never-export', model.path.read_text())
            reopened = Inventory(model.path)
            self.assertEqual(len(reopened.state['instances']), 2)
            self.assertFalse(reopened.state['watch_connected'])
            reopened.reconcile(info, [container(second)], HISTORY_SECONDS + 6)
            self.assertEqual([row['container_id'] for row in reopened.state['instances']], [second])
            with self.assertRaisesRegex(ValueError, 'daemon changed'):
                reopened.reconcile({'ID': 'other', 'Name': 'test-host'}, [], 10)

    def test_reconcile_after_missed_delete_and_standalone_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            model = Inventory(Path(temporary) / 'docker.json')
            standalone = container('a' * 64)
            standalone['Labels'] = {}
            model.reconcile({'ID': 'daemon', 'Name': 'test-host'}, [standalone], 1)
            self.assertIsNone(model.state['instances'][0]['workload_key'])
            model.reconcile({'ID': 'daemon', 'Name': 'test-host'}, [], 30)
            self.assertEqual(model.state['instances'][0]['state'], 'deleted')

    def test_late_metadata_ambiguous_prefix_host_boundary_and_health(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            staging = root / 'staging'
            staging.mkdir()
            original = event(1)
            (staging / 'events.jsonl').write_text(json.dumps(original) + '\n')
            store = Store(staging, root / 'data')
            store.import_latest()
            self.assertEqual(store.query('SELECT attribution FROM security_events')[1], [('unmatched',)])
            model = Inventory(root / 'docker.json')
            info = {'ID': 'daemon', 'Name': 'test-host'}
            model.reconcile(info, [container('a' * 64)], time.time())
            model.state['watch_connected'] = True
            model.publish()
            self.assertTrue(store.sync_discovery(model.path)['healthy'])
            self.assertEqual(store.query('SELECT attribution, compose_project, compose_service FROM security_events')[1],
                             [('matched', 'demo', 'agent')])
            # Same exported prefix, distinct full IDs: never arbitrarily choose one.
            model.reconcile(info, [container('a' * 64), container('a' * 31 + 'b' * 33)], time.time())
            model.publish()
            store.sync_discovery(model.path)
            self.assertEqual(store.query('SELECT attribution, workload_key FROM security_events')[1], [('ambiguous', None)])
            model.state['instances'] = [dict(model.state['instances'][0], host_name='different-host')]
            model.state['inventory_at'] = time.time() - 70
            model.publish()
            self.assertFalse(store.sync_discovery(model.path)['healthy'])
            self.assertEqual(store.query('SELECT attribution FROM security_events')[1], [('unmatched',)])
            self.assertEqual(json.loads(store.query('SELECT normalized_event FROM events')[1][0][0]), original)


if __name__ == '__main__':
    unittest.main()
