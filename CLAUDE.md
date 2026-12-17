# Rules for AI coding assistants

From docs/PROJECT_SPEC.md, section 15.

- Read docs/PROJECT_SPEC.md before changing code. Reuse the existing module and tool names.
- The model never writes SQL, never computes amounts, and never sets the user's data scope.
- Tool signatures must not include user, role or department parameters.
- If required evidence is missing, block the recommendation. Never let it pass.
- Build on LangGraph only. Do not add AgentCore or any dependency on it.
- Cost figures never go into the document index or user memory.
- Long-term memory uses the LangGraph Store, keyed by user ID, without an embedding index.
- Keep models, storage and retrieval behind interfaces with a local stand-in, so tests run offline.
- Run the full test suite and the offline evaluation after each change. Do not weaken a test to make it pass.
- Use synthetic data only. Never commit credentials, real bills or real names.
- Ask before creating billable resources or running a paid model evaluation. State the estimated cost.
- Do not push, deploy or delete cloud resources without explicit approval.

## Checks to run

```bash
make gate                       # ruff, pytest, offline evaluation (what CI runs)
cd web && npm run typecheck && npm test && npm run build
```

Postgres tests run when `FINOPS_TEST_POSTGRES_URL` is set; CI sets it.
