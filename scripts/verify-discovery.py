#!/usr/bin/env python3
"""Probe native Docker discovery using disposable replicas against a running lab.

Temporarily stops discovery/UI; preserves existing telemetry. Creates/replaces
only uniquely named test workloads. Run from the repository root.
"""
import argparse
import json
import pathlib
import subprocess
import tempfile
import time
import uuid

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--desktop', action='store_true')
parser.add_argument('--project', default='runtime-visibility-desktop')
parser.add_argument('-f', '--file', action='append', dest='files')
parser.add_argument('--evidence-dir', type=pathlib.Path)
args = parser.parse_args()
files = args.files or (['compose.yaml', 'compose.desktop.yaml', 'compose.demo.yaml']
                       if args.desktop else ['compose.yaml', 'compose.demo.yaml'])
base = ['docker', 'compose', '-p', args.project]
for file in files:
    base += ['-f', file]
services = {}
for service in ('discovery', 'datastore-ui', 'juice-shop'):
    identity = subprocess.check_output([*base, 'ps', '-q', service], text=True).strip()
    if not identity:
        parser.error(f'Start {service} before acceptance')
    services[service] = identity

root = args.evidence_dir or pathlib.Path(tempfile.mkdtemp(prefix='runtime-visibility-m6-'))
root.mkdir(parents=True, exist_ok=True)
project = 'm6-probe-' + uuid.uuid4().hex[:8]
probe = root / 'probe.yaml'
probe.write_text('''services:
  agent:
    image: bkimminich/juice-shop:v20.3.0
    entrypoint: ["/nodejs/bin/node", "-e", "setInterval(() => {}, 1000)"]
    mem_limit: 128m
''')
def docker(*args, input=None):
    return subprocess.check_output(['docker', *args], input=input, text=True)
def compose(*args):
    return docker('compose', '-p', project, '-f', str(probe), *args)
def metadata():
    return json.loads(docker('exec', services['discovery'], 'cat', '/metadata/docker.json'))
def wait_for(predicate, timeout=40):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        result = predicate()
        if result:
            return result
        time.sleep(.5)
    raise AssertionError('Timed out')
def ids():
    return compose('ps', '-q', 'agent').split()
def exec_probe(identity, marker):
    docker('exec', identity, '/nodejs/bin/node', '-e', f'setTimeout(() => {{}}, 100) // {marker}')
markers = []
expected = set()
elapsed = {}
try:
    start = time.monotonic()
    compose('up', '-d', '--scale', 'agent=2')
    first = ids()
    assert len(first) == 2
    expected.update(first)
    wait_for(lambda: set(first).issubset({r['container_id'] for r in metadata()['instances']}))
    elapsed['replicas_seconds'] = time.monotonic() - start
    for identity in first:
        marker = 'm6_' + uuid.uuid4().hex
        markers.append(marker)
        exec_probe(identity, marker)
    compose('up', '-d', '--force-recreate', '--scale', 'agent=2')
    second = ids()
    assert not set(first) & set(second)
    expected.update(second)
    wait_for(lambda: set(second).issubset({r['container_id'] for r in metadata()['instances']}))
    for identity in second:
        marker = 'm6_' + uuid.uuid4().hex
        markers.append(marker)
        exec_probe(identity, marker)
    short=docker('create','--entrypoint','/nodejs/bin/node','bkimminich/juice-shop:v20.3.0','-e','setTimeout(() => {}, 100)').strip()
    docker('start', '-a', short)
    docker('rm', short)
    wait_for(lambda: any(r['container_id']==short and r['state']=='deleted' for r in metadata()['instances']))
    rows=[r for r in metadata()['instances'] if r['container_id'] in expected]
    assert len({r['workload_key'] for r in rows})==1
    assert all(r['deleted_at'] is not None for r in rows if r['container_id'] in first)
    print('Replica/replacement/short-lived discovery passed', flush=True)
    # A graceful discovery stop must report disconnected while Vector retains evidence.
    inventory_at = metadata()['inventory_at']
    docker('stop',services['discovery'])
    marker = 'm6_' + uuid.uuid4().hex
    markers.append(marker)
    exec_probe(second[0], marker)
    time.sleep(1)
    docker('stop',services['datastore-ui'])
    image=json.loads(docker('inspect',services['datastore-ui']))[0]['Image']
    def store_check(code):
        return docker('run','--rm','--volumes-from',services['datastore-ui'],
                      '--entrypoint','python',image,'-c',code)
    stale=store_check("from src.datastore_ui.store import Store; s=Store('/source/staging','/data'); print(s.sync_discovery('/metadata/docker.json')['healthy'])")
    assert stale.strip()=='False',stale
    docker('start',services['discovery'])
    wait_for(lambda: metadata()['inventory_at']>inventory_at and metadata()['watch_connected'])
    # Discovery reconnect is tested without a container identity refresh or Vector recreation.
    time.sleep(2)
    docker('exec','-i',services['juice-shop'],'/nodejs/bin/node',input=pathlib.Path('scripts/probe-security-events.js').read_text())
    time.sleep(3)
    code="""import json
from src.datastore_ui.store import Store
s=Store('/source/staging','/data')
health=s.sync_discovery('/metadata/docker.json'); assert health['healthy'],health
s.import_latest()
markers=MARKERS
for marker in markers:
    rows=s.query(\"SELECT event_type,attribution,compose_project,compose_service FROM security_events WHERE arguments LIKE ?\",['%'+marker+'%'])[1]
    assert len(rows)==2 and {r[0] for r in rows}=={'process_exec','process_exit'},(marker,rows)
    assert all(r[1:] == ('matched',PROJECT,'agent') for r in rows),rows
assert len(s.query(\"SELECT DISTINCT discovered_container_id FROM security_events WHERE compose_project=?\",[PROJECT])[1])==4
assert s.query(\"SELECT count(*) FROM security_events WHERE compose_project=? AND category='file'\",[LAB_PROJECT])[1][0][0]>=8
assert s.query(\"SELECT count(*) FROM security_events WHERE compose_project=? AND category='network'\",[LAB_PROJECT])[1][0][0]>=1
assert all(r['inserted_rows']==0 for r in s.import_latest())
print(json.dumps({'health':health,'markers_verified':len(markers),'replacements_and_replicas':4,'categories':s.query('SELECT category,count(*) FROM security_events GROUP BY category')[1]}))
""".replace('MARKERS',repr(markers)).replace('LAB_PROJECT',repr(args.project)).replace('PROJECT',repr(project))
    result = json.loads(store_check(code))
    result['discovery_latency'] = elapsed
    (root / 'result.json').write_text(json.dumps(result, indent=2))
    print(json.dumps(result, indent=2), flush=True)
    docker('start',services['datastore-ui'])
finally:
    try:
        compose('down')  # Only this script's uniquely named disposable workload.
    finally:
        docker('start', services['discovery'], services['datastore-ui'])

print(f'Evidence: {root}')
