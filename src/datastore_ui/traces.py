"""Project Vector's normalized OTLP batches without changing the source spans."""

import json
import re


SPAN_TABLE = '''trace_id VARCHAR, span_id VARCHAR, parent_span_id VARCHAR,
    name VARCHAR, start_ns BIGINT, end_ns BIGINT, service_name VARCHAR,
    instance_id VARCHAR, container_identity VARCHAR, namespace_pid BIGINT,
    run_id VARCHAR, mode VARCHAR, tool_name VARCHAR, operation VARCHAR,
    status VARCHAR, original JSON, PRIMARY KEY (trace_id, span_id)'''

SPAN_VIEW = '''CREATE OR REPLACE VIEW agent_spans AS
    WITH identities AS (
        SELECT container_id_prefix, sum(matches) AS matches,
            CASE WHEN sum(matches) = 1 THEN any_value(container_id) END AS container_id,
            CASE WHEN sum(matches) = 1 THEN any_value(name) END AS name,
            CASE WHEN sum(matches) = 1 THEN any_value(host_name) END AS host_name
        FROM workload_lookup
        GROUP BY container_id_prefix
    )
    SELECT spans.*, identities.container_id AS discovered_container_id,
        identities.name AS container_name, identities.host_name,
        CASE WHEN identities.matches = 1 THEN 'matched'
             WHEN identities.matches > 1 THEN 'ambiguous' ELSE 'unmatched' END AS attribution
    FROM spans LEFT JOIN identities ON spans.container_identity = identities.container_id_prefix'''


def attributes(items):
    values = {}
    for item in items:
        value = item['value']
        if len(value) == 1:
            values[item['key']] = next(iter(value.values()))
    return values


def project_spans(batch):
    projected = batch.get('correlation_schema_version') == 1
    for resource in batch['resourceSpans']:
        context = resource.get('resource', {})
        meta = attributes(context.get('attributes', []))
        instance = meta.get('service.instance.id')
        identity = resource['container_identity'] if projected else meta.get('container.id') or instance
        if not isinstance(identity, str) or re.fullmatch('[a-fA-F0-9]{12,64}', identity) is None:
            identity = None
        else:
            identity = identity.lower()
        for scope in resource.get('scopeSpans', []):
            for span in scope.get('spans', []):
                trace_id, span_id = span['traceId'], span['spanId']
                parent = span.get('parentSpanId') or None
                if (not isinstance(trace_id, str) or not re.fullmatch('[a-f0-9]{32}', trace_id)
                        or not isinstance(span_id, str) or not re.fullmatch('[a-f0-9]{16}', span_id)
                        or (parent is not None and not re.fullmatch('[a-f0-9]{16}', parent))):
                    raise ValueError('Expected hex-normalized OTLP trace/span IDs')
                fields = span['correlation'] if projected else {
                    'start_ns': span['startTimeUnixNano'], 'end_ns': span['endTimeUnixNano'],
                }
                start, end = int(fields['start_ns']), int(fields['end_ns'])
                if not 0 <= start <= end < 2**63:
                    raise ValueError('Invalid span time range')
                attrs = attributes(span.get('attributes', []))
                run_id = fields['run_id'] if projected else attrs.get('demo.run_id')
                tool = fields['tool_name'] if projected else attrs.get('gen_ai.tool.name')
                status = (span.get('status') or {}).get('code', 'UNSET')
                status = {0: 'UNSET', 1: 'OK', 2: 'ERROR',
                          'STATUS_CODE_UNSET': 'UNSET', 'STATUS_CODE_OK': 'OK',
                          'STATUS_CODE_ERROR': 'ERROR'}.get(status, status)
                original_span = {key: value for key, value in span.items() if key != 'correlation'} if projected else span
                original = {'resource': context, 'scope': scope.get('scope', {}), 'span': original_span}
                yield (trace_id, span_id, parent, span['name'], start, end,
                       meta.get('service.name'), instance, identity, meta.get('process.pid'),
                       run_id, attrs.get('demo.mode'), tool,
                       attrs.get('gen_ai.operation.name'), status, json.dumps(original, sort_keys=True))
