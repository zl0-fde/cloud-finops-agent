"""Tracing and usage accounting.

Every request gets one trace: a root span, one span per graph node, one per
model call and one per tool call, carrying the request id, the agent role, the
query ids and the document ids. Locally the spans go to an in-memory exporter;
in the hosted runtime the same spans go to the managed tracing backend through
an OTLP exporter configured outside this code.
"""
