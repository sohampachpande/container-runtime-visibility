"""Bounded operational checks use disposable synthetic storage only."""

import datetime
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import duckdb

from src.datastore_ui.store import Store
from src.ingestion.ingest_events import ingest_batch
from src.ingestion.retain_events import retain
from test_ingest_events import execution


class StorageOperationsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='runtime-visibility-operations-')
        self.root = Path(self.temporary.name)
        self.source = self.root / 'staging'
        self.source.mkdir()
        self.directory = self.root / 'store'
        self.store = Store(self.source, self.directory)
        self.cutoff = datetime.datetime(2026, 10, 28, tzinfo=datetime.timezone.utc)

    def tearDown(self):
        self.temporary.cleanup()

    def capture(self, name, numbers, timestamp='2026-10-27T12:00:00Z'):
        path = self.source / name
        with path.open('w') as output:
            for number in numbers:
                record = execution(number)
                record['timestamp'] = timestamp
                record['tetragon']['time'] = timestamp
                output.write(json.dumps(record) + '\n')
        return path

    def count(self):
        with duckdb.connect(str(self.store.database), read_only=True) as connection:
            return connection.execute('SELECT count(*) FROM events').fetchone()[0]

    def test_retention_preview_cleanup_and_replay_boundary(self):
        old = self.capture('old.jsonl', [1, 2])
        self.store.import_latest()
        new = self.capture('new.jsonl', [3], '2026-10-29T12:00:00Z')
        self.store.import_latest()
        report = retain(self.directory, self.cutoff, 1)
        self.assertEqual(report['expired_rows'], 2)
        self.assertEqual(len(report['expired_files']), 2)
        self.assertTrue(report['over_budget'])
        self.assertEqual(self.count(), 3)
        retain(self.directory, self.cutoff, 10**8, apply=True)
        self.assertEqual(self.count(), 1)
        self.assertTrue(old.exists())  # Never delete Vector's source staging.
        self.assertTrue(new.exists())
        # A differently hashed overlapping capture must not resurrect old rows.
        self.capture('mixed.jsonl', [1, 4])
        self.store.import_latest()
        self.assertEqual(self.count(), 1)
        retry = retain(self.directory, self.cutoff, 10**8, apply=True)
        self.assertEqual(retry['expired_rows'], 0)
        self.assertEqual(len(list((self.directory / 'parquet').glob('*.parquet'))), 1)
        self.assertEqual(len(list((self.directory / 'captures').glob('*.jsonl'))), 1)
        with self.assertRaisesRegex(ValueError, 'backwards'):
            retain(self.directory, self.cutoff - datetime.timedelta(days=1), 10**8, apply=True)

    def test_mixed_batch_retains_new_events_and_artifact(self):
        path = self.capture('mixed.jsonl', [1])
        recent = execution(2)
        recent['timestamp'] = '2026-10-29T12:00:00Z'
        with path.open('a') as output:
            output.write(json.dumps(recent) + '\n')
        self.store.import_latest()
        report = retain(self.directory, self.cutoff, 10**8, apply=True)
        self.assertEqual(report['expired_rows'], 1)
        self.assertEqual(report['expired_files'], [])
        self.assertEqual(self.count(), 1)
        self.store.import_latest()
        self.assertEqual(self.count(), 1)

    def test_failed_artifact_delete_is_retryable_after_retention_commit(self):
        self.capture('old.jsonl', [1])
        self.store.import_latest()
        original = Path.unlink
        def denied(path, *args, **kwargs):
            if path.suffix == '.parquet':
                raise OSError(errno.EACCES, 'injected unlink failure')
            return original(path, *args, **kwargs)
        with patch.object(Path, 'unlink', denied), self.assertRaises(OSError):
            retain(self.directory, self.cutoff, 10**8, apply=True)
        self.assertEqual(self.count(), 0)
        retain(self.directory, self.cutoff, 10**8, apply=True)
        self.assertEqual(list((self.directory / 'parquet').glob('*.parquet')), [])

    def test_empty_store_and_symlinked_artifact_directory(self):
        report = retain(self.directory, self.cutoff, 10**8)
        self.assertEqual(report['expired_rows'], 0)
        self.assertEqual(report['expired_files'], [])
        (self.directory / 'parquet').symlink_to(self.source, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'symlinked artifact'):
            retain(self.directory, self.cutoff, 10**8, apply=True)

    @unittest.skipUnless(os.environ.get('BOUNDED_TEST_FILESYSTEM'),
                         'Requires an explicitly mounted disposable filesystem of at most 16 MiB')
    def test_actual_full_bounded_filesystem_preserves_database_and_retry(self):
        mount = Path(os.environ['BOUNDED_TEST_FILESYSTEM'])
        stat = os.statvfs(mount)
        self.assertLessEqual(stat.f_blocks * stat.f_frsize, 16 * 1024 * 1024)
        with tempfile.TemporaryDirectory(dir=mount) as temporary:
            directory = Path(temporary)
            database = directory / 'events.duckdb'
            source = self.capture('full-disk.jsonl', [1])
            with duckdb.connect(str(database)) as connection:
                connection.execute('CREATE TABLE sentinel (value INTEGER)')
                connection.execute('INSERT INTO sentinel VALUES (42)')
            with self.assertRaises(OSError) as raised:
                with (directory / 'filler').open('wb') as filler:
                    while True:
                        filler.write(b'x' * 65536)
            self.assertEqual(raised.exception.errno, errno.ENOSPC)
            try:
                with self.assertRaises((OSError, duckdb.Error)):
                    ingest_batch(source, directory / 'parquet', database)
            finally:
                (directory / 'filler').unlink()
            with duckdb.connect(str(database), read_only=True) as connection:
                self.assertEqual(connection.execute('SELECT * FROM sentinel').fetchall(), [(42,)])
            self.assertTrue(source.exists())
            self.assertEqual(ingest_batch(source, directory / 'parquet', database)['inserted_rows'], 1)
            self.assertEqual(ingest_batch(source, directory / 'parquet', database)['inserted_rows'], 0)

    def test_database_open_disk_full_keeps_published_batch_for_retry(self):
        source = self.capture('events.jsonl', [1, 2])
        original = duckdb.connect
        def connect(*args, **kwargs):
            if args:
                raise OSError(errno.ENOSPC, 'injected database disk full')
            return original(*args, **kwargs)
        with patch('src.ingestion.ingest_events.duckdb.connect', connect):
            with self.assertRaises(OSError):
                ingest_batch(source, self.directory / 'parquet', self.store.database)
        self.assertEqual(self.count(), 0)
        self.assertEqual(len(list((self.directory / 'parquet').glob('*.parquet'))), 1)
        self.assertEqual(ingest_batch(source, self.directory / 'parquet', self.store.database)['inserted_rows'], 2)

    def test_publication_disk_full_preserves_source_and_retry(self):
        source = self.capture('events.jsonl', [1, 2])
        parquet = self.directory / 'parquet'
        with patch('src.ingestion.ingest_events.os.link', side_effect=OSError(errno.ENOSPC, 'injected disk full')):
            with self.assertRaises(OSError):
                ingest_batch(source, parquet, self.store.database)
        self.assertEqual(self.count(), 0)
        self.assertEqual(list(parquet.iterdir()), [])
        self.assertTrue(source.exists())
        self.assertEqual(ingest_batch(source, parquet, self.store.database)['inserted_rows'], 2)

    def test_process_kill_before_and_after_commit_recovers_without_duplicates(self):
        source = self.capture('crash.jsonl', range(200))
        program = '''
import os, signal, sys
from src.ingestion import ingest_events
original = ingest_events.duckdb.connect
class Connection:
    def __init__(self, connection): self.connection = connection
    def __enter__(self): self.connection.__enter__(); return self
    def __exit__(self, *args): return self.connection.__exit__(*args)
    def execute(self, sql, parameters=None):
        result = self.connection.execute(sql, parameters or [])
        if (sys.argv[4] == 'before' and sql.startswith('INSERT INTO imported_batches')) or (sys.argv[4] == 'after' and sql == 'COMMIT'):
            os.kill(os.getpid(), signal.SIGKILL)
        return result
    def __getattr__(self, name): return getattr(self.connection, name)
def connect(*args, **kwargs):
    connection = original(*args, **kwargs)
    return Connection(connection) if args else connection
ingest_events.duckdb.connect = connect
ingest_events.ingest_batch(*sys.argv[1:4])
'''
        for boundary in ('before', 'after'):
            with self.subTest(boundary=boundary):
                directory = self.root / boundary
                directory.mkdir()
                parquet, database = directory / 'parquet', directory / 'events.duckdb'
                result = subprocess.run([sys.executable, '-c', program, str(source), str(parquet),
                                         str(database), boundary], capture_output=True, timeout=30)
                self.assertEqual(result.returncode, -9, result.stderr.decode())
                imported = ingest_batch(source, parquet, database)
                self.assertEqual(imported['inserted_rows'], 200 if boundary == 'before' else 0)
                with duckdb.connect(str(database), read_only=True) as connection:
                    self.assertEqual(connection.execute('SELECT count(*) FROM events').fetchone()[0], 200)
                    self.assertEqual(connection.execute('SELECT count(*) FROM imported_batches').fetchone()[0], 1)
                self.assertEqual(ingest_batch(source, parquet, database)['inserted_rows'], 0)


if __name__ == '__main__':
    unittest.main()
