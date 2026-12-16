import { useCallback, useEffect, useState } from "react";
import type { Api } from "../api";
import type { QualityReview } from "../types";

/**
 * Admins grade the answers picked for the daily quality check (a 5 % sample and
 * every high-risk proposal). Graded-incorrect answers become material for new
 * golden questions (python -m finops_agent.evals.sampling --export-incorrect).
 */
export function ReviewQueue({ api, token }: { api: Api; token: string }) {
  const [items, setItems] = useState<QualityReview[] | null>(null);
  const [notes, setNotes] = useState<Record<string, string>>({});
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => {
    api
      .reviews(token)
      .then(setItems)
      .catch((caught) => setError(caught instanceof Error ? caught.message : "Not available."));
  }, [api, token]);

  useEffect(load, [load]);

  async function grade(item: QualityReview, verdict: "correct" | "incorrect") {
    await api.grade(token, item.request_id, verdict, notes[item.request_id] ?? "");
    setItems((current) => (current ?? []).filter((other) => other.request_id !== item.request_id));
  }

  if (error) return <p className="error">{error.replace(/^\d+: /, "")}</p>;
  if (items === null) return <p className="muted">Loading…</p>;
  return (
    <section aria-label="Quality review">
      <h2>Quality review</h2>
      <p className="muted">
        Answers picked for checking: a daily sample and every high-risk proposal. Grade each one;
        incorrect answers become new evaluation questions.
      </p>
      {items.length === 0 && <p>Nothing waiting for review.</p>}
      {items.map((item) => (
        <article key={item.request_id} className="card">
          <header>
            <strong>{item.reason === "high_risk" ? "High-risk proposal" : "Sample"}</strong> ·{" "}
            {item.user_id} · {item.selected_on} · <code>{item.request_id}</code>
          </header>
          <p className="question">{item.question}</p>
          <div className="answer">
            {(item.answer ?? "(no answer)").split("\n").map((line, index) => (
              <p key={index}>{line || "\u00a0"}</p>
            ))}
          </div>
          {item.proposals.length > 0 && (
            <p className="muted">
              Proposals:{" "}
              {item.proposals
                .map((p) => `${p.proposal_id} (${p.status}${p.ticket_key ? `, ${p.ticket_key}` : ""})`)
                .join("; ")}
            </p>
          )}
          <label htmlFor={`note-${item.request_id}`}>Note (what is wrong, if anything)</label>
          <textarea
            id={`note-${item.request_id}`}
            value={notes[item.request_id] ?? ""}
            onChange={(event) => setNotes({ ...notes, [item.request_id]: event.target.value })}
          />
          <div className="actions">
            <button className="primary" onClick={() => grade(item, "correct")}>
              Correct
            </button>
            <button onClick={() => grade(item, "incorrect")}>Incorrect</button>
          </div>
        </article>
      ))}
    </section>
  );
}
