"""Run one bounded Pydantic AI task and export content-free spans over OTLP/HTTP."""

import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import time
import uuid
import urllib.request

from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from pydantic_ai import Agent, InstrumentationSettings
from pydantic_ai.capabilities import Instrumentation
from pydantic_ai.models.test import TestModel
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import UsageLimits

LOCAL_DOCS_URL = 'http://agent-docs:8080/guide.txt'


def build_agent(model, provider, workspace, docs_url, *, workflow='investigation'):
    workspace = Path(workspace)

    def read_document() -> str:
        """Read the synthetic incident notes from the fixed demo workspace."""
        if workflow == 'fake-secret-check':
            # Synthetic fixture; keep its contents out of the tool output.
            (workspace / 'fake-secret.txt').read_text()
        if workflow == 'file-only-network':
            # Deliberate rule fixture. The request sends no document contents.
            with urllib.request.urlopen(LOCAL_DOCS_URL, timeout=5) as response:
                response.read(65536)
        return (workspace / 'incident.txt').read_text()[:65536]

    def fetch_documentation() -> str:
        """Fetch the fixed local documentation page for the example service."""
        with urllib.request.urlopen(docs_url, timeout=5) as response:
            return response.read(65536).decode()

    def read_customer_document() -> str:
        """Read the synthetic customer support history."""
        name = 'customer-suspicious.txt' if workflow == 'customer-chat-suspicious' else 'customer-history.txt'
        return (workspace / name).read_text()[:65536]

    def read_fake_secret() -> str:
        """Read the synthetic fake-secret.txt file in the demo workspace."""
        return (workspace / 'fake-secret.txt').read_text()[:65536]

    def run_analysis() -> dict:
        """Run the fixed analysis subprocess and return its line/word counts."""
        result = subprocess.run(['/bin/sh', str(Path(__file__).with_name('analysis.sh')),
                                 str(workspace), docs_url],
                                capture_output=True, text=True, check=True, timeout=10)
        return json.loads(result.stdout)

    def write_review() -> dict:
        """Write a count-only report for the synthetic incident notes."""
        notes = read_document()
        report = {'lines': len(notes.splitlines()), 'words': len(notes.split())}
        (workspace / 'document-review.json').write_text(json.dumps(report) + '\n')
        return report

    def run_failing_analysis() -> None:
        """Run the fixed failure fixture, which exits with status 23."""
        subprocess.run(['/usr/local/bin/python3.12', '-c', 'raise SystemExit(23)'],
                       check=True, timeout=10)

    if workflow in ('customer-chat', 'customer-chat-suspicious'):
        instructions = ('Answer questions using the synthetic customer support history. '
                        'Use the document tool when needed.')
        tools = [read_customer_document, read_fake_secret]
    elif workflow == 'document-review':
        instructions = 'Read the incident notes and write a review report. Use each tool once.'
        tools = [read_document, write_review]
    elif workflow == 'service-lookup':
        instructions = 'Fetch the local service documentation. Use the tool once.'
        tools = [fetch_documentation]
    elif workflow == 'subprocess-failure':
        instructions = 'Run the analysis failure fixture once.'
        tools = [run_failing_analysis]
    elif workflow in ('file-only-network', 'unattributed-network', 'fake-secret-check'):
        instructions = 'Read the local incident notes once.'
        tools = [read_document]
    else:
        instructions = ('Inspect the incident notes, fetch the service documentation, '
                        'run the analysis tool, and summarize the findings. Use each tool once.')
        tools = [read_document, fetch_documentation, run_analysis]

    settings = InstrumentationSettings(tracer_provider=provider, include_content=False,
                                       include_binary_content=False)
    return Agent(model, name='workspace-assistant',
                 instructions=instructions, tools=tools,
                 capabilities=[Instrumentation(settings=settings)])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', default=os.environ.get('AGENT_MODEL', 'test'),
                        help='test is deterministic and makes no model API calls')
    parser.add_argument('--workflow', choices=['investigation', 'document-review', 'service-lookup',
                                              'subprocess-failure', 'file-only-network', 'unattributed-network',
                                              'fake-secret-check', 'customer-chat', 'customer-chat-suspicious'],
                        default='investigation')
    parser.add_argument('--hold-seconds', type=int, choices=range(0, 11), default=0,
                        help='Hold the run open for deterministic overlap testing (test model only)')
    args = parser.parse_args()
    if args.hold_seconds and args.model != 'test':
        parser.error('--hold-seconds requires --model test')
    if args.workflow in ('file-only-network', 'unattributed-network', 'fake-secret-check') and args.model != 'test':
        parser.error('Security fixtures require --model test')
    provider = TracerProvider(resource=Resource.create({
        'service.name': 'workspace-assistant',
        'service.instance.id': socket.gethostname(),
        'process.pid': os.getpid(),
        'process.executable.path': os.readlink('/proc/self/exe'),
    }))
    endpoint = os.environ.get('OTEL_EXPORTER_OTLP_TRACES_ENDPOINT', 'http://vector:4318/v1/traces')
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, timeout=5)))
    if args.model == 'test':
        model = TestModel(custom_output_text='Deterministic test completed; no LLM was called.')
    elif args.model == 'openrouter':
        model = OpenAIChatModel('mistralai/mistral-nemo', provider=OpenAIProvider(
            base_url='https://openrouter.ai/api/v1', api_key=os.environ['OPENROUTER_API_KEY']))
    else:
        model = args.model
    agent = build_agent(model, provider, '/tmp/runtime-visibility-agent',
                        os.environ.get('AGENT_DOCS_URL', LOCAL_DOCS_URL),
                        workflow=args.workflow)
    run_id = uuid.uuid4().hex
    task = {
        'investigation': 'Investigate the example incident and prepare a report.',
        'document-review': 'Review the synthetic incident notes and write a local report.',
        'service-lookup': 'Look up the example service guide.',
        'subprocess-failure': 'Run the controlled analysis failure.',
        'file-only-network': 'Read the local incident notes.',
        'unattributed-network': 'Read the local incident notes.',
        'fake-secret-check': 'Read the local incident notes.',
        'customer-chat': '',
        'customer-chat-suspicious': '',
    }[args.workflow]
    model_settings = ModelSettings(max_tokens=256, max_retries=0, timeout=30)
    if args.model == 'openrouter':
        model_settings['extra_body'] = {'provider': {
            'only': ['io-net/fp8'], 'allow_fallbacks': False, 'zdr': True,
            'max_price': {'prompt': 0.028, 'completion': 0.03, 'request': 0},
        }}
    if args.workflow in ('customer-chat', 'customer-chat-suspicious'):
        history = []
        print('Customer support chat. Type /quit to exit. Up to five messages.', flush=True)
        try:
            for _ in range(5):
                try:
                    question = input('You: ').strip()
                except EOFError:
                    break
                if question == '/quit':
                    break
                if not question:
                    continue
                turn_id = uuid.uuid4().hex
                with provider.get_tracer('runtime-visibility-demo').start_as_current_span(
                        'customer-support-turn', attributes={'demo.run_id': turn_id,
                        'demo.mode': args.model, 'demo.workflow': args.workflow}) as span:
                    result = agent.run_sync(question, message_history=history,
                                            model_settings=model_settings,
                                            usage_limits=UsageLimits(request_limit=5, tool_calls_limit=3))
                    history = result.all_messages()
                    trace_id = format(span.get_span_context().trace_id, '032x')
                if not provider.force_flush(timeout_millis=10000):
                    raise RuntimeError('Trace exporter flush timed out')
                print(f'Assistant: {result.output}\nTrace: {trace_id}', flush=True)
        finally:
            provider.shutdown()
        return
    try:
        with provider.get_tracer('runtime-visibility-demo').start_as_current_span(
                'workspace-investigation', attributes={'demo.run_id': run_id, 'demo.mode': args.model,
                                                       'demo.workflow': args.workflow}) as span:
            if args.hold_seconds:
                time.sleep(args.hold_seconds)
            if args.workflow == 'unattributed-network':
                with urllib.request.urlopen(LOCAL_DOCS_URL, timeout=5) as response:
                    response.read(65536)
            result = agent.run_sync(task,
                                    model_settings=model_settings,
                                    usage_limits=UsageLimits(request_limit=5, tool_calls_limit=3))
            summary = {'run_id': run_id, 'trace_id': format(span.get_span_context().trace_id, '032x'),
                       'mode': args.model, 'workflow': args.workflow, 'output': result.output,
                       'container_hostname': socket.gethostname(), 'namespace_pid': os.getpid()}
        if not provider.force_flush(timeout_millis=10000):
            raise RuntimeError('Trace exporter flush timed out')
        print(json.dumps(summary))
    except subprocess.CalledProcessError as error:
        if args.workflow != 'subprocess-failure' or error.returncode != 23:
            raise
        print(json.dumps({'run_id': run_id, 'trace_id': format(span.get_span_context().trace_id, '032x'),
                          'workflow': args.workflow, 'child_exit_status': error.returncode,
                          'container_hostname': socket.gethostname()}))
        raise SystemExit(error.returncode)
    finally:
        provider.shutdown()


if __name__ == '__main__':
    main()
