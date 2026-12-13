"""A local stand-in for the ticketing system (Jira), reached as an MCP server.

Only one write exists in the whole agent: creating a ticket after a person has
approved a proposal draft. The proposal id is the idempotency key, so a
proposal submitted twice still has one ticket. Nothing here changes a cloud
resource.
"""
