#!/usr/bin/env python3
"""Preview/apply a seven-day staging TTL while Vector and its UI are stopped."""

import argparse
import datetime
import json
import re
import subprocess
import time
from pathlib import Path


def expire(directory, now, apply=False):
    """Caller must stop every staging writer and reader before invoking this."""
    directory = Path(directory)
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError('Expected a regular staging directory')
    cutoff = now - 7 * 24 * 60 * 60
    expired = []
    for path in sorted(directory.iterdir()):
        if (re.fullmatch(r'events-\d{4}-\d{2}-\d{2}\.jsonl', path.name)
                and not path.is_symlink() and path.is_file()
                and path.stat().st_mtime < cutoff):
            expired.append(path)
    report = {'applied': apply, 'ttl_days': 7,
              'cutoff': datetime.datetime.fromtimestamp(cutoff, datetime.timezone.utc).isoformat(),
              'expired_files': [path.name for path in expired],
              'expired_bytes': sum(path.stat().st_size for path in expired)}
    if apply:
        for path in expired:
            path.unlink()
    return report


def maintain(compose, apply=False, image='python:3.12-slim'):
    def docker(*args):
        return subprocess.check_output(['docker', *args], text=True)

    ids = docker(*compose, 'ps', '--all', '--quiet', 'vector', 'datastore-ui').split()
    if not ids:
        raise ValueError('Create the Compose Vector service before maintenance')
    containers = json.loads(docker('inspect', *ids))
    vector = next((item for item in containers
                   if item['Config']['Labels'].get('com.docker.compose.service') == 'vector'), None)
    if vector is None:
        raise ValueError('Compose project has no Vector container')
    volume = next((mount['Name'] for mount in vector['Mounts']
                   if mount['Destination'] == '/var/lib/vector' and mount['Type'] == 'volume'), None)
    if volume is None:
        raise ValueError('Expected a named Vector data volume')
    # Resolve the helper image before pausing processing; do not pull implicitly.
    docker('image', 'inspect', image)
    running = [item['Id'] for item in containers if item['State']['Running']]
    try:
        if running:
            docker('stop', '--time', '30', *running)
        if any(item['State']['Running'] for item in json.loads(docker('inspect', *ids))):
            raise ValueError('Vector/UI must be stopped before cleanup')
        args = ['run', '--rm', '--network', 'none', '--cap-drop', 'ALL',
                '--security-opt', 'no-new-privileges:true',
                '--mount', f'type=volume,source={volume},target=/vector',
                '--mount', f'type=bind,source={Path(__file__).resolve()},target=/maintenance.py,readonly',
                '--entrypoint', 'python', image, '/maintenance.py', '--offline', '/vector/staging',
                '--agent-traces', '/vector/agent-traces']
        if apply:
            args.append('--apply')
        print(docker(*args), end='')
    finally:
        if running:
            docker('start', *running)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--desktop', action='store_true')
    parser.add_argument('--project', help='Compose project name')
    parser.add_argument('-f', '--file', action='append', dest='files')
    parser.add_argument('--image', default='python:3.12-slim', help='Locally available Python helper image')
    parser.add_argument('--apply', action='store_true', help='Delete expired staging files; default is preview')
    parser.add_argument('--offline', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--agent-traces', type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.offline:
            now = time.time()
            report = {'runtime': expire(args.offline, now, args.apply)}
            if args.agent_traces and args.agent_traces.exists():
                report['agent_traces'] = expire(args.agent_traces, now, args.apply)
            print(json.dumps(report, indent=2))
            return
        compose = ['compose']
        project = args.project or ('runtime-visibility-desktop' if args.desktop else None)
        if project:
            compose += ['-p', project]
        files = args.files or (['compose.yaml', 'compose.desktop.yaml', 'compose.demo.yaml']
                              if args.desktop else ['compose.yaml', 'compose.demo.yaml'])
        for file in files:
            compose += ['-f', file]
        maintain(compose, args.apply, args.image)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f'Staging retention failed: {error}\n')


if __name__ == '__main__':
    main()
