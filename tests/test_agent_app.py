"""Exercise real tools and instrumentation with a deterministic model, no API key."""

import functools
import http.server
import importlib.util
import json
from pathlib import Path
import tempfile
import threading
import unittest


@unittest.skipUnless(importlib.util.find_spec('pydantic_ai'), 'Run in the agent image with its requirements')
class AgentAppTests(unittest.TestCase):
    def test_three_tools_emit_one_trace_without_content(self):
        from agent_app.main import build_agent
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        from pydantic_ai.models.test import TestModel

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            private = 'NONPUBLIC-DEMO-CONTENT'
            (root / 'incident.txt').write_text(private + '\nsecond line\n')
            (root / 'guide.txt').write_text('Local service guide')
            server = http.server.ThreadingHTTPServer(('127.0.0.1', 0),
                functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(root)))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            exporter = InMemorySpanExporter()
            provider = TracerProvider()
            provider.add_span_processor(SimpleSpanProcessor(exporter))
            try:
                agent = build_agent(TestModel(custom_output_text='Test complete'), provider, root,
                                    f'http://127.0.0.1:{server.server_port}/guide.txt')
                with provider.get_tracer('test').start_as_current_span('test-run') as parent:
                    result = agent.run_sync('Read the notes, get documentation, and run analysis.')
                    trace_id = parent.get_span_context().trace_id
                self.assertEqual(result.output, 'Test complete')
                report = json.loads((root / 'report.json').read_text())
                self.assertEqual(report['lines'], 2)
                self.assertEqual(report['words'], 3)
                spans = exporter.get_finished_spans()
                self.assertGreaterEqual(len(spans), 6)
                self.assertEqual({span.context.trace_id for span in spans}, {trace_id})
                tools = {span.attributes.get('gen_ai.tool.name') for span in spans}
                self.assertTrue({'read_document', 'fetch_documentation', 'run_analysis'} <= tools, tools)
                self.assertNotIn(private, json.dumps([dict(span.attributes) for span in spans]))
                self.assertNotIn(private, json.dumps([[dict(event.attributes) for event in span.events]
                                                     for span in spans]))
                self.assertTrue(any(span.parent is not None for span in spans))
            finally:
                provider.shutdown()
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)


if __name__ == '__main__':
    unittest.main()
