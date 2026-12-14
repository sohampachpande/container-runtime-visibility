#!/usr/bin/env python3
"""Measure bounded synthetic batch ingestion in a new disposable directory."""

import argparse
import json
from pathlib import Path
import resource
import sys
import tempfile
import time

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.ingestion.ingest_events import ingest_batch


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--batches', type=int, default=5)
    parser.add_argument('--rows', type=int, default=2000, help='Unique rows per batch')
    args = parser.parse_args()
    if args.batches <= 0 or args.rows <= 0:
        parser.error('batches and rows must be positive')
    with tempfile.TemporaryDirectory(prefix='runtime-visibility-storage-load-') as temporary:
        root = Path(temporary)
        parquet, database = root / 'parquet', root / 'events.duckdb'
        results = []
        source_bytes = 0
        for batch in range(args.batches):
            source = root / f'{batch}.jsonl'
            with source.open('w') as output:
                for number in range(args.rows):
                    identity = batch * args.rows + number
                    raw = {'process_exec': {'process': {'exec_id': f'synthetic:{identity}',
                                                       'arguments': 'x' * 2048}},
                           'time': '2026-12-06T00:00:00Z', 'node_name': 'synthetic'}
                    record = {'schema_version': 1, 'collector': 'tetragon',
                              'timestamp': raw['time'], 'event_type': 'process_exec',
                              'host': {'name': 'synthetic'}, 'tetragon': raw}
                    output.write(json.dumps(record) + '\n')
            source_bytes += source.stat().st_size
            started = time.perf_counter()
            result = ingest_batch(source, parquet, database)
            elapsed = time.perf_counter() - started
            if result['inserted_rows'] != args.rows:
                raise RuntimeError('Row-count mismatch')
            started = time.perf_counter()
            retry = ingest_batch(source, parquet, database)
            if retry['inserted_rows'] != 0:
                raise RuntimeError('Retry duplicated rows')
            results.append({'import_seconds': elapsed,
                            'retry_seconds': time.perf_counter() - started})
        with duckdb.connect(str(database), read_only=True, config={
                'threads': 1, 'memory_limit': '128MB'}) as connection:
            started = time.perf_counter()
            count = connection.execute('SELECT count(*) FROM events').fetchone()[0]
            query_seconds = time.perf_counter() - started
            if count != args.batches * args.rows:
                raise RuntimeError('Reopened database count mismatch')
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        print(json.dumps({'synthetic_only': True, 'rows': count, 'batches': results,
                          'source_bytes': source_bytes,
                          'parquet_bytes': sum(p.stat().st_size for p in parquet.glob('*.parquet')),
                          'database_bytes': database.stat().st_size,
                          'count_query_seconds': query_seconds,
                          'peak_process_rss_bytes': peak if sys.platform == 'darwin' else peak * 1024,
                          'limits': 'Sequential batches; no collector, Vector, UI, or sustained live input'},
                         indent=2))


if __name__ == '__main__':
    main()
