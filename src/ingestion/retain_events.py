#!/usr/bin/env python3
"""Preview or apply offline event-time retention to a UI-owned datastore directory."""

import argparse
import datetime
import json
from pathlib import Path
import re

import duckdb


DIGEST = re.compile(r'[0-9a-f]{64}')


def usage(directory):
    return sum(path.stat().st_size for path in directory.rglob('*')
               if path.is_file() and not path.is_symlink())


def retain(directory, cutoff, budget_bytes, apply=False):
    """Run only after stopping the UI/importer; never touch Vector staging."""
    directory = Path(directory)
    if cutoff.tzinfo is None or budget_bytes <= 0:
        raise ValueError('Use a timezone-aware cutoff and positive disk budget')
    database = directory / 'events.duckdb'
    if not database.is_file() or database.is_symlink():
        raise ValueError('Expected an existing, regular events.duckdb')
    if any((directory / name).is_symlink() for name in ('captures', 'parquet', 'trace-captures')):
        raise ValueError('Refusing symlinked artifact directories')
    before = usage(directory)
    expired = []
    with duckdb.connect(str(database), config={'threads': 1, 'memory_limit': '256MB'}) as connection:
        connection.execute('BEGIN TRANSACTION')
        try:
            rows = connection.execute('SELECT count(*) FROM events WHERE event_time < ?',
                                      [cutoff]).fetchone()[0]
            has_spans = connection.execute("SELECT count(*) FROM information_schema.tables WHERE table_name = 'spans'").fetchone()[0]
            span_cutoff = connection.execute('SELECT epoch_ns(?::TIMESTAMPTZ)', [cutoff]).fetchone()[0]
            expired_spans = connection.execute('SELECT count(*) FROM spans WHERE end_ns < ?', [span_cutoff]).fetchone()[0] if has_spans else 0
            has_span_batches = connection.execute("SELECT count(*) FROM information_schema.tables WHERE table_name = 'span_batches'").fetchone()[0]
            if has_span_batches:
                for (batch_id,) in connection.execute('SELECT batch_id FROM span_batches WHERE latest_end_ns < ?', [span_cutoff]).fetchall():
                    if not DIGEST.fullmatch(batch_id):
                        raise ValueError('Unexpected trace batch identity')
                    capture = directory / 'trace-captures' / (batch_id + '.jsonl')
                    if capture.is_symlink():
                        raise ValueError('Refusing a symlinked trace capture')
                    if capture.exists():
                        expired.append(capture)
            has_ledger = connection.execute(
                "SELECT count(*) FROM information_schema.tables WHERE table_name = 'imported_batches'").fetchone()[0]
            batches = connection.execute('SELECT batch_id, parquet_name FROM imported_batches').fetchall() if has_ledger else []
            for batch_id, parquet_name in batches:
                if not DIGEST.fullmatch(batch_id) or parquet_name != batch_id + '.parquet':
                    raise ValueError('Unexpected imported batch identity; cleanup stopped')
                parquet = directory / 'parquet' / parquet_name
                if parquet.is_symlink():
                    raise ValueError('Refusing a symlinked batch')
                if not parquet.exists():
                    continue
                latest = connection.execute('SELECT max(event_time) FROM read_parquet(?)',
                                            [str(parquet)]).fetchone()[0]
                if latest is not None and latest < cutoff:
                    expired.append(parquet)
                    capture = directory / 'captures' / (batch_id + '.jsonl')
                    if capture.is_symlink():
                        raise ValueError('Refusing a symlinked capture')
                    if capture.exists():
                        expired.append(capture)
            if apply:
                connection.execute('CREATE TABLE IF NOT EXISTS retention_state (cutoff TIMESTAMPTZ NOT NULL)')
                previous = connection.execute('SELECT max(cutoff) FROM retention_state').fetchone()[0]
                if previous is not None and cutoff < previous:
                    raise ValueError('Retention cutoff cannot move backwards')
                connection.execute('DELETE FROM events WHERE event_time < ?', [cutoff])
                if has_spans:
                    connection.execute('DELETE FROM spans WHERE end_ns < ?', [span_cutoff])
                connection.execute('DELETE FROM retention_state')
                connection.execute('INSERT INTO retention_state VALUES (?)', [cutoff])
            connection.execute('COMMIT')
        except Exception:
            connection.execute('ROLLBACK')
            raise
        # Commit the replay boundary before unlinking immutable artifacts. Failure
        # here leaves extra files for retry rather than resurrecting expired rows.
        if apply:
            for path in expired:
                path.unlink()
            connection.execute('CHECKPOINT')
    after = usage(directory)
    return {'applied': apply, 'cutoff': cutoff.isoformat(), 'expired_rows': rows,
            'expired_spans': expired_spans,
            'expired_files': [str(path.relative_to(directory)) for path in expired],
            'bytes_before': before, 'bytes_after': after, 'budget_bytes': budget_bytes,
            'over_budget': after > budget_bytes}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    parser.add_argument('--before', required=True, help='Exclusive ISO-8601 event-time cutoff with timezone')
    parser.add_argument('--budget-bytes', required=True, type=int)
    parser.add_argument('--apply', action='store_true', help='Delete expired data; default is preview')
    args = parser.parse_args()
    try:
        cutoff = datetime.datetime.fromisoformat(args.before.replace('Z', '+00:00'))
        result = retain(args.directory, cutoff, args.budget_bytes, args.apply)
    except (OSError, ValueError, duckdb.Error) as error:
        parser.exit(1, f'Retention failed: {error}\n')
    print(json.dumps(result, indent=2))
    if result['over_budget']:
        parser.exit(2, 'Datastore exceeds the supplied budget; no additional data was removed.\n')


if __name__ == '__main__':
    main()
