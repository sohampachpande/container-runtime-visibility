#!/usr/bin/env python3
"""Run the deterministic agent and verify OTLP IDs plus parent/child telemetry."""

import argparse
import collections
import json
from pathlib import Path
import re
import subprocess
import tempfile
import time
import uuid


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--desktop', action='store_true')
parser.add_argument('--project', default='runtime-visibility-desktop')
parser.add_argument('-f', '--file', action='append', dest='files')
args = parser.parse_args()
compose = ['compose', '-p', args.project]
files = args.files or (['compose.yaml', 'compose.desktop.yaml', 'compose.agent.yaml']
                       if args.desktop else ['compose.yaml', 'compose.agent.yaml'])
for file in files:
    compose += ['-f', file]
compose += ['--profile', 'agent']


def docker(*arguments):
    return subprocess.check_output(['docker', *arguments], text=True)


services = {}
for service in ('vector', 'tetragon', 'discovery', 'agent-docs'):
    identity = docker(*compose, 'ps', '-q', service).strip()
    assert identity, f'Start {service} before acceptance'
    services[service] = identity
policies = docker('exec', services['tetragon'], 'tetra', '--server-address',
                  'unix:///var/run/tetragon/tetragon.sock', 'tracingpolicy', 'list')
for policy in ('runtime-sensitive-file', 'runtime-network-connect'):
    assert any(policy in line and 'enabled' in line for line in policies.splitlines()), policies


def records(service, pattern):
    output = docker('exec', services[service], 'sh', '-c',
                    f'for f in {pattern}; do if [ -f "$f" ]; then cat "$f"; fi; done')
    return [json.loads(line) for line in output.splitlines() if line.strip()]


name = 'runtime-agent-probe-' + uuid.uuid4().hex[:12]
controls = []
try:
    output = docker(*compose, 'run', '-T', '--no-deps', '--name', name, 'agent', '--model', 'test')
    run = json.loads(output.strip().splitlines()[-1])
    container = json.loads(docker('inspect', name))[0]
    identity = container['Id']
    assert run['mode'] == 'test' and identity.startswith(run['container_hostname'])
    deadline = time.monotonic() + 25
    while True:
        staged = records('vector', '/var/lib/vector/staging/events-*.jsonl')
        scoped = [event for event in staged
                  if len((event.get('container') or {}).get('id_prefix') or '') >= 12
                  and identity.startswith(event['container']['id_prefix'])]
        batches = records('vector', '/var/lib/vector/agent-traces/events-*.jsonl')
        spans = [span for batch in batches for resource in batch.get('resourceSpans', [])
                 for scope in resource.get('scopeSpans', []) for span in scope.get('spans', [])
                 if span['traceId'] == run['trace_id']]
        if spans and {event['category'] for event in scoped} >= {'process', 'file', 'network'}:
            break
        assert time.monotonic() < deadline, 'Missing trace or kernel records'
        time.sleep(0.5)
    assert len(spans) >= 7
    span_ids = {span['spanId'] for span in spans}
    for span in spans:
        assert re.fullmatch('[0-9a-f]{32}', span['traceId']), span['traceId']
        assert re.fullmatch('[0-9a-f]{16}', span['spanId']), span['spanId']
        assert not span.get('parentSpanId') or span['parentSpanId'] in span_ids
    attributes = [{item['key']: item['value'] for item in span.get('attributes', [])} for span in spans]
    tools = {item.get('gen_ai.tool.name', {}).get('stringValue') for item in attributes}
    assert tools >= {'read_document', 'fetch_documentation', 'run_analysis'}, tools
    assert any(item.get('demo.run_id', {}).get('stringValue') == run['run_id'] for item in attributes)
    executions = {event['process']['exec_id']: event for event in scoped if event['event_type'] == 'process_exec'}
    agent = next(event for event in executions.values() if event['process']['binary'] == '/opt/runtime-agent/python3.12')
    child = next(event for event in executions.values() if event['process']['binary'] == '/usr/local/bin/python3.12')
    shell = executions[child['parent']['exec_id']]
    assert shell['process']['binary'] == '/bin/sh'
    assert shell['parent']['exec_id'] == agent['process']['exec_id']
    for event in (agent, child):
        observed = {item['category'] for item in scoped if item['process']['exec_id'] == event['process']['exec_id']}
        assert observed >= {'file', 'network'}, (event['process']['binary'], observed)
    raw = records('tetragon', '/var/log/tetragon/*.log')
    fingerprints = {json.dumps(event, sort_keys=True) for event in raw}
    assert all(json.dumps(event['tetragon'], sort_keys=True) in fingerprints for event in scoped)
    # Same workspace, unrelated interpreter: verify host-wide executable selection.
    network = next(iter(container['NetworkSettings']['Networks']))
    cases = [('/usr/local/bin/python3.12',
              "from pathlib import Path; import urllib.request; "
              "Path('/tmp/runtime-visibility-agent/incident.txt').read_text(); "
              "urllib.request.urlopen('http://agent-docs:8080/guide.txt', timeout=5).read()"),
             ('/opt/runtime-agent/python3.12',
              "from pathlib import Path; p=Path('/tmp/runtime-visibility-control.txt'); "
              "p.write_text('disposable'); p.read_text()")]
    for binary, program in cases:
        control = docker('create', '--network', network, '--entrypoint', binary,
                         container['Image'], '-c', program).strip()
        controls.append(control)
        docker('start', '-a', control)
        assert json.loads(docker('inspect', control))[0]['State']['ExitCode'] == 0
    time.sleep(2)
    for control in controls:
        observed = []
        for event in records('tetragon', '/var/log/tetragon/*.log'):
            for kind in ('process_exec', 'process_exit', 'process_kprobe'):
                prefix = event.get(kind, {}).get('process', {}).get('docker') or ''
                if len(prefix) >= 12 and control.startswith(prefix):
                    observed.append(kind)
        assert 'process_exec' in observed and 'process_exit' in observed, observed
        assert 'process_kprobe' not in observed, observed
    metadata = json.loads(docker('exec', services['discovery'], 'cat', '/metadata/docker.json'))
    assert any(item['container_id'] == identity for item in metadata['instances'])
    result = {'run': run, 'spans': len(spans), 'tools': sorted(tools - {None}),
              'kernel_categories': dict(collections.Counter(event['category'] for event in scoped)),
              'agent_exec_id': agent['process']['exec_id'], 'child_exec_id': child['process']['exec_id'],
              'host_pid': agent['process']['pid'], 'exact_raw_preservation': True,
              'unrelated_interpreter_and_control_path_excluded': True}
    evidence = Path(tempfile.mkdtemp(prefix='runtime-visibility-agent-evidence-'))
    (evidence / 'result.json').write_text(json.dumps(result, indent=2))
    (evidence / 'spans.json').write_text(json.dumps(spans, indent=2))
    (evidence / 'runtime.json').write_text(json.dumps(scoped, indent=2))
    print(json.dumps(result, indent=2))
    print(f'Evidence: {evidence}')
finally:
    # Only the uniquely named disposable probe created by this command.
    subprocess.run(['docker', 'rm', '-f', name], check=False, stdout=subprocess.DEVNULL)
    for control in controls:
        subprocess.run(['docker', 'rm', '-f', control], check=False, stdout=subprocess.DEVNULL)
