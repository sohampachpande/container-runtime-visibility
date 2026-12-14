"""Run one bounded Pydantic AI task and export content-free spans over OTLP/HTTP."""

import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import uuid
import urllib.request

from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from pydantic_ai import Agent, InstrumentationSettings
from pydantic_ai.capabilities import Instrumentation
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import UsageLimits


def build_agent(model, provider, workspace, docs_url):
    workspace = Path(workspace)

    def read_document() -> str:
        """Read the synthetic incident notes from the fixed demo workspace."""
        return (workspace / 'incident.txt').read_text()[:65536]

    def fetch_documentation() -> str:
        """Fetch the fixed local documentation page for the example service."""
        with urllib.request.urlopen(docs_url, timeout=5) as response:
            return response.read(65536).decode()

    def run_analysis() -> dict:
        """Run the fixed analysis subprocess and return its line/word counts."""
        result = subprocess.run(['/bin/sh', str(Path(__file__).with_name('analysis.sh')),
                                 str(workspace), docs_url],
                                capture_output=True, text=True, check=True, timeout=10)
        return json.loads(result.stdout)

    settings = InstrumentationSettings(tracer_provider=provider, include_content=False,
                                       include_binary_content=False)
    return Agent(model, name='workspace-assistant',
                 instructions='Inspect the incident notes, fetch the service documentation, '
                              'run the analysis tool, and summarize the findings. Use each tool once.',
                 tools=[read_document, fetch_documentation, run_analysis],
                 capabilities=[Instrumentation(settings=settings)])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', default=os.environ.get('AGENT_MODEL', 'test'),
                        help='test is deterministic and makes no model API calls')
    args = parser.parse_args()
    provider = TracerProvider(resource=Resource.create({
        'service.name': 'workspace-assistant',
        'service.instance.id': socket.gethostname(),
        'process.pid': os.getpid(),
        'process.executable.path': os.readlink('/proc/self/exe'),
    }))
    endpoint = os.environ.get('OTEL_EXPORTER_OTLP_TRACES_ENDPOINT', 'http://vector:4318/v1/traces')
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, timeout=5)))
    model = TestModel(custom_output_text='Deterministic test completed; no LLM was called.') if args.model == 'test' else args.model
    agent = build_agent(model, provider, '/tmp/runtime-visibility-agent',
                        os.environ.get('AGENT_DOCS_URL', 'http://agent-docs:8080/guide.txt'))
    run_id = uuid.uuid4().hex
    try:
        with provider.get_tracer('runtime-visibility-demo').start_as_current_span(
                'workspace-investigation', attributes={'demo.run_id': run_id, 'demo.mode': args.model}) as span:
            result = agent.run_sync('Investigate the example incident and prepare a report.',
                                    usage_limits=UsageLimits(request_limit=5, tool_calls_limit=3))
            summary = {'run_id': run_id, 'trace_id': format(span.get_span_context().trace_id, '032x'),
                       'mode': args.model, 'output': result.output,
                       'container_hostname': socket.gethostname(), 'namespace_pid': os.getpid()}
        if not provider.force_flush(timeout_millis=10000):
            raise RuntimeError('Trace exporter flush timed out')
        print(json.dumps(summary))
    finally:
        provider.shutdown()


if __name__ == '__main__':
    main()
