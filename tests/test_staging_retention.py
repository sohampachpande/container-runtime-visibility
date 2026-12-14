"""Staging TTL uses inactivity age, not event-date filenames."""

import json
import contextlib
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts.retain_staging import expire, maintain, main


class StagingRetentionTests(unittest.TestCase):
    def test_offline_helper_expires_both_streams_without_touching_checkpoints(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ('staging', 'agent-traces'):
                directory = root / name
                directory.mkdir()
                old = directory / 'events-2020-01-01.jsonl'
                old.write_text('expired test event\n')
                os.utime(old, (1, 1))
                (directory / 'events-2026-12-13.jsonl').write_text('recent event\n')
            (root / 'checkpoints.json').write_text('keep')
            arguments = ['retain_staging', '--offline', str(root / 'staging'),
                         '--agent-traces', str(root / 'agent-traces'), '--apply']
            with patch('sys.argv', arguments), contextlib.redirect_stdout(io.StringIO()) as output:
                main()
            self.assertEqual(set(json.loads(output.getvalue())), {'runtime', 'agent_traces'})
            for name in ('staging', 'agent-traces'):
                self.assertFalse((root / name / 'events-2020-01-01.jsonl').exists())
                self.assertTrue((root / name / 'events-2026-12-13.jsonl').exists())
            self.assertEqual((root / 'checkpoints.json').read_text(), 'keep')

    def test_preview_apply_boundary_and_unrelated_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            staging = root / 'staging'
            staging.mkdir()
            now = 1800000000
            cutoff = now - 7 * 86400
            for name, modified in [('events-2026-01-01.jsonl', cutoff - 1),
                                   ('events-2025-01-01.jsonl', now),
                                   ('events-2026-01-02.jsonl', cutoff),
                                   ('checkpoint.json', cutoff - 1)]:
                path = staging / name
                path.write_text('retained evidence\n')
                os.utime(path, (modified, modified))
            checkpoint = root / 'checkpoints.json'
            checkpoint.write_text('checkpoint')
            (staging / 'events-2020-01-01.jsonl').symlink_to(checkpoint)
            (staging / 'events-2020-01-02.jsonl').mkdir()
            expected = ['events-2026-01-01.jsonl']
            self.assertEqual(expire(staging, now)['expired_files'], expected)
            self.assertTrue((staging / expected[0]).exists())
            self.assertEqual(expire(staging, now, apply=True)['expired_files'], expected)
            self.assertFalse((staging / expected[0]).exists())
            self.assertTrue((staging / 'events-2025-01-01.jsonl').exists())
            self.assertTrue((staging / 'events-2026-01-02.jsonl').exists())
            self.assertTrue((staging / 'checkpoint.json').exists())
            self.assertEqual(checkpoint.read_text(), 'checkpoint')
            self.assertEqual(expire(staging, now, apply=True)['expired_files'], [])

    def test_restart_previously_running_services_after_helper_failure(self):
        vector = {'Id': 'vector-id', 'State': {'Running': True},
                  'Config': {'Labels': {'com.docker.compose.service': 'vector'}},
                  'Mounts': [{'Destination': '/var/lib/vector', 'Type': 'volume', 'Name': 'test-volume'}]}
        ui = {'Id': 'ui-id', 'State': {'Running': False},
              'Config': {'Labels': {'com.docker.compose.service': 'datastore-ui'}}}
        stopped = dict(vector, State={'Running': False})
        responses = ['vector-id ui-id', json.dumps([vector, ui]), '[]', '',
                     json.dumps([stopped, ui]), subprocess.CalledProcessError(1, 'helper'), '']
        with patch('scripts.retain_staging.subprocess.check_output', side_effect=responses) as call:
            with self.assertRaises(subprocess.CalledProcessError):
                maintain(['compose', '-p', 'test'])
        commands = [item.args[0] for item in call.call_args_list]
        self.assertIn(['docker', 'stop', '--time', '30', 'vector-id'], commands)
        self.assertEqual(commands[-1], ['docker', 'start', 'vector-id'])


if __name__ == '__main__':
    unittest.main()
