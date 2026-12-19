import { Fragment, useCallback, useEffect, useState } from "react";
import type { Api } from "../api";
import type { Anomaly } from "../types";

function Breakdown({ anomaly }: { anomaly: Anomaly }) {
  const parts = anomaly.explanation.decomposition ?? [];
  if (!parts.length) return null;
  return (
    <table>
      <thead>
        <tr>
          <th>Against {anomaly.explanation.compared_with}</th>
          <th className="number">Change</th>
        </tr>
      </thead>
      <tbody>
        {parts.map((part) => (
          <Fragment key={part.currency}>
            <tr>
              <td>Usage</td>
              <td className="number">{part.currency} {part.usage_change}</td>
            </tr>
            <tr>
              <td>Unit price and discounts</td>
              <td className="number">{part.currency} {part.rate_change}</td>
            </tr>
            <tr>
              <td>Credits and adjustments</td>
              <td className="number">{part.currency} {part.credit_adjustment_change}</td>
            </tr>
            <tr>
              <td>Other charges</td>
              <td className="number">{part.currency} {part.other_change}</td>
            </tr>
          </Fragment>
        ))}
      </tbody>
    </table>
  );
}

/**
 * Cost anomalies in the user's data scope: a month well above its recent normal,
 * found by a daily job and explained by code. The user can acknowledge one.
 */
export function Anomalies({ api, token, onCount }: { api: Api; token: string; onCount?: (n: number) => void }) {
  const [items, setItems] = useState<Anomaly[] | null>(null);
  const [notes, setNotes] = useState<Record<string, string>>({});
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => {
    api
      .anomalies(token)
      .then((found) => {
        setItems(found);
        onCount?.(found.length);
      })
      .catch((caught) => setError(caught instanceof Error ? caught.message : "Not available."));
  }, [api, token, onCount]);

  useEffect(load, [load]);

  async function acknowledge(anomaly: Anomaly) {
    await api.acknowledge(token, anomaly.anomaly_id, notes[anomaly.anomaly_id] ?? "");
    load();
  }

  if (error) return <p className="error">{error.replace(/^\d+: /, "")}</p>;
  if (items === null) return <p className="muted">Loading…</p>;
  return (
    <section aria-label="Anomalies">
      <h2>Cost anomalies</h2>
      <p className="muted">
        A closed month at least 20% and 1,000 above the median of the three months before it,
        on the amortized basis. The breakdown is computed from the cost data, not by a model.
      </p>
      {items.length === 0 && <p>No open anomalies in the projects you can see.</p>}
      {items.map((anomaly) => (
        <article key={anomaly.anomaly_id} className="card">
          <header>
            <strong>{anomaly.project_id}</strong> · {anomaly.service ?? "all services"} ·{" "}
            {anomaly.period}
          </header>
          <div className="metric">
            {anomaly.currency} {anomaly.actual}
          </div>
          <p className="muted">
            +{anomaly.currency} {anomaly.increase} (+{anomaly.increase_pct}%) above the baseline
            of {anomaly.currency} {anomaly.baseline}
          </p>
          {(anomaly.explanation.notes ?? []).map((note) => (
            <p key={note} className="warning">
              {note}
            </p>
          ))}
          <Breakdown anomaly={anomaly} />
          <label htmlFor={`ack-${anomaly.anomaly_id}`}>Note (optional)</label>
          <input
            id={`ack-${anomaly.anomaly_id}`}
            value={notes[anomaly.anomaly_id] ?? ""}
            onChange={(event) => setNotes({ ...notes, [anomaly.anomaly_id]: event.target.value })}
          />
          <div className="actions">
            <button onClick={() => void acknowledge(anomaly)}>Acknowledge</button>
          </div>
        </article>
      ))}
    </section>
  );
}
