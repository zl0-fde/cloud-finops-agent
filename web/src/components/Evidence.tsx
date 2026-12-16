import type { AgentResponse } from "../types";

/** The facts, documents and calls behind an answer, folded away by default. */
export function Evidence({ response }: { response: AgentResponse }) {
  const { facts, sources, tool_calls: tools, model_calls: models, usage } = response;
  if (!facts.length && !sources.length && !tools.length) return null;
  return (
    <details className="evidence">
      <summary>
        Evidence and trace · {facts.length} facts · {sources.length} sources ·{" "}
        {usage.tool_calls ?? tools.length} tool calls
      </summary>
      {facts.length > 0 && (
        <>
          <h4>Facts (every amount in the answer is one of these)</h4>
          <table>
            <thead>
              <tr>
                <th>Fact</th>
                <th>Name</th>
                <th>Value</th>
                <th>Period</th>
                <th>Query</th>
              </tr>
            </thead>
            <tbody>
              {facts.map((fact) => (
                <tr key={fact.fact_id}>
                  <td>
                    <code>{fact.fact_id}</code>
                  </td>
                  <td>{fact.name}</td>
                  <td className="number">
                    {fact.unit ? `${fact.unit} ` : ""}
                    {fact.value}
                  </td>
                  <td>{fact.period ?? "—"}</td>
                  <td>
                    <code>{fact.query_id ?? "—"}</code>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
      {sources.length > 0 && (
        <>
          <h4>Documents</h4>
          <ul>
            {sources.map((source) => (
              <li key={`${source.citation}-${(source.section_path ?? []).join(">")}`}>
                <strong>{source.citation}</strong> — {source.title}
                {source.section_path?.length ? ` (${source.section_path.join(" › ")})` : ""}
              </li>
            ))}
          </ul>
        </>
      )}
      {tools.length > 0 && (
        <>
          <h4>Tool calls</h4>
          <ul className="compact">
            {tools.map((call) => (
              <li key={call.call_id}>
                {call.agent} → <code>{call.tool}</code>: {call.status}
                {call.requested_by !== "model" && (
                  <span className="muted"> (by {call.requested_by})</span>
                )}
              </li>
            ))}
          </ul>
        </>
      )}
      {models.length > 0 && (
        <>
          <h4>Model calls</h4>
          <ul className="compact">
            {models.map((call, index) => (
              <li key={index}>
                {call.node} [{call.role}] {call.model_id} · {call.input_tokens ?? 0} in /{" "}
                {call.output_tokens ?? 0} out · {call.elapsed_ms ?? 0} ms
              </li>
            ))}
          </ul>
        </>
      )}
      <p className="muted">
        request <code>{response.request_id}</code> · trace <code>{response.trace_id}</code> ·
        versions <code>{response.versions.bundle_id ?? "—"}</code>
      </p>
    </details>
  );
}
