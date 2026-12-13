"""Native Docker inventory/events; publish only allowlisted workload metadata."""

import json
import os
from pathlib import Path
import queue
import re
import signal
import tempfile
import threading
import time


HISTORY_SECONDS = 7 * 86400
RECONCILE_SECONDS = 30


class Inventory:
    def __init__(self, path):
        self.path = Path(path)
        self.state = {'version': 1, 'instances': [], 'inventory_at': 0,
                      'watch_connected': False, 'error': None}
        if self.path.exists():
            self.state.update(json.loads(self.path.read_text()))
        self.state.update(inventory_at=0, watch_connected=False, error=None)

    def record(self, identity, name, labels, state, now):
        if re.fullmatch('[a-f0-9]{64}', identity) is None:
            return
        project = labels.get('com.docker.compose.project')
        service = labels.get('com.docker.compose.service')
        key = (json.dumps(['docker', self.state['daemon_id'], project, service])
               if project and service else None)
        item = {'container_id': identity, 'daemon_id': self.state['daemon_id'],
                'host_name': self.state['host_name'], 'name': name.lstrip('/'),
                'project': project, 'service': service, 'workload_key': key,
                'state': state, 'last_seen': now, 'deleted_at': None}
        records = {row['container_id']: row for row in self.state['instances']}
        records[identity] = item
        self.state['instances'] = list(records.values())

    def reconcile(self, info, containers, now):
        if self.state.get('daemon_id') not in (None, info['ID']):
            self.state['inventory_at'] = 0
            raise ValueError('Docker daemon changed; use a separate metadata volume')
        self.state.update(daemon_id=info['ID'], host_name=info['Name'])
        present = {item['Id'] for item in containers}
        for item in containers:
            self.record(item['Id'], (item.get('Names') or [''])[0],
                        item.get('Labels') or {}, item['State'], now)
        for item in self.state['instances']:
            if item['container_id'] not in present and item['deleted_at'] is None:
                item.update(state='deleted', deleted_at=now)
        self.state['instances'] = [item for item in self.state['instances']
                                   if item['deleted_at'] is None or now - item['deleted_at'] < HISTORY_SECONDS]
        self.state.update(inventory_at=now, error=None)

    def event(self, event, now):
        if not self.state.get('inventory_at') or event.get('Type') != 'container':
            return
        action = event.get('Action')
        if action not in ('create', 'start', 'die', 'destroy', 'rename', 'pause', 'unpause'):
            return
        actor = event['Actor']
        labels = actor.get('Attributes') or {}
        state = {'create': 'created', 'start': 'running', 'die': 'exited',
                 'destroy': 'deleted', 'pause': 'paused', 'unpause': 'running'}
        previous = next((item for item in self.state['instances']
                         if item['container_id'] == actor['ID']), None)
        if previous:
            labels = dict(labels)
            labels.setdefault('com.docker.compose.project', previous['project'])
            labels.setdefault('com.docker.compose.service', previous['service'])
        if action == 'rename' and previous is None:
            return
        self.record(actor['ID'], labels.get('name', previous['name'] if previous else ''),
                    labels, state.get(action, previous['state'] if previous else 'unknown'), now)
        if action == 'destroy':
            next(item for item in self.state['instances']
                 if item['container_id'] == actor['ID'])['deleted_at'] = now

    def publish(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode='w', dir=self.path.parent, delete=False) as output:
            json.dump(self.state, output)
            output.write('\n')
            temporary = Path(output.name)
        temporary.chmod(0o644)
        temporary.replace(self.path)


def watch(messages):
    import docker
    since = int(time.time())
    while True:
        try:
            with docker.APIClient(base_url=os.environ.get('DOCKER_HOST', 'unix:///var/run/docker.sock'),
                                  version='auto', timeout=10) as client:
                stream = client.events(since=since, decode=True, filters={'type': 'container'})
                messages.put(('connected', True))
                for event in stream:
                    since = max(since, int(event.get('time', since)))
                    messages.put(('event', event))
                messages.put(('connected', False))
        except Exception as error:
            # Publish type only: API exceptions may contain sensitive endpoint details.
            messages.put(('error', type(error).__name__))
        time.sleep(1)


def main():
    import docker
    inventory = Inventory('/metadata/docker.json')
    inventory.publish()

    def shutdown(_signal, _frame):
        inventory.state['watch_connected'] = False
        inventory.publish()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, shutdown)
    messages = queue.Queue(maxsize=4096)
    threading.Thread(target=watch, args=(messages,), daemon=True).start()
    next_scan = 0
    while True:
        now = time.time()
        if now >= next_scan:
            try:
                with docker.APIClient(base_url=os.environ.get('DOCKER_HOST', 'unix:///var/run/docker.sock'),
                                      version='auto', timeout=5) as client:
                    inventory.reconcile(client.info(), client.containers(all=True), now)
            except Exception as error:
                inventory.state['error'] = type(error).__name__
            next_scan = time.time() + RECONCILE_SECONDS
            inventory.publish()
        try:
            kind, value = messages.get(timeout=0.25)
        except queue.Empty:
            continue
        if kind == 'event':
            inventory.event(value, time.time())
        elif kind == 'connected':
            inventory.state['watch_connected'] = value
        else:
            inventory.state.update(watch_connected=False, error=value)
            next_scan = min(next_scan, time.time() + 1)
        inventory.publish()


if __name__ == '__main__':
    main()
