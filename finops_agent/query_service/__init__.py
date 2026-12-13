"""Query service: semantic catalog, SQL builder and deterministic cost logic.

In production this runs as a Lambda behind an MCP endpoint and executes on
Athena. Locally the same code executes on DuckDB over synthetic Gold tables.
"""
