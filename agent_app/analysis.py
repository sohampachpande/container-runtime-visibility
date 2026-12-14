"""Fixed child workload: read the fixture, fetch local docs, and write counts."""

import json
from pathlib import Path
import sys
import urllib.request


def analyze(workspace, docs_url):
    workspace = Path(workspace)
    text = (workspace / 'incident.txt').read_text()
    with urllib.request.urlopen(docs_url, timeout=5) as response:
        documentation = response.read(65536)
    report = {'lines': len(text.splitlines()), 'words': len(text.split()),
              'documentation_bytes': len(documentation)}
    (workspace / 'report.json').write_text(json.dumps(report) + '\n')
    return report


if __name__ == '__main__':
    print(json.dumps(analyze(sys.argv[1], sys.argv[2])))
