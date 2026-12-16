import { useState } from "react";
import type { Proposal, ProposalEdit } from "../types";

interface Props {
  drafts: Proposal[];
  busy: boolean;
  onDecide: (
    action: "submit" | "discard",
    proposalIds: string[],
    edits: Record<string, ProposalEdit>,
  ) => void;
}

interface Draft {
  action: string;
  scope: string;
  assumptions: string;
}

/**
 * Drafts waiting for review. Only the action, the scope and the assumptions can be
 * edited; amounts, approvers and policy conclusions are shown read-only, and the API
 * refuses edits to them anyway.
 */
export function ReviewPanel({ drafts, busy, onDecide }: Props) {
  const [edited, setEdited] = useState<Record<string, Draft>>(() =>
    Object.fromEntries(
      drafts.map((draft) => [
        draft.proposal_id,
        {
          action: draft.proposed_action,
          scope: draft.scope,
          assumptions: draft.assumptions.join("\n"),
        },
      ]),
    ),
  );

  function change(id: string, field: keyof Draft, value: string) {
    setEdited((current) => ({ ...current, [id]: { ...current[id], [field]: value } }));
  }

  function edits(): Record<string, ProposalEdit> {
    const result: Record<string, ProposalEdit> = {};
    for (const draft of drafts) {
      const now = edited[draft.proposal_id];
      const edit: ProposalEdit = {};
      if (now.action.trim() !== draft.proposed_action) edit.proposed_action = now.action.trim();
      if (now.scope.trim() !== draft.scope) edit.scope = now.scope.trim();
      const lines = now.assumptions
        .split("\n")
        .map((line) => line.trim())
        .filter(Boolean);
      if (lines.join("\n") !== draft.assumptions.join("\n")) edit.assumptions = lines;
      if (Object.keys(edit).length) result[draft.proposal_id] = edit;
    }
    return result;
  }

  const ids = drafts.map((draft) => draft.proposal_id);
  return (
    <section className="review" aria-label="Review">
      <h3>Drafts waiting for your review</h3>
      <p className="muted">
        Nothing has been raised yet. You may change the action, the scope and the assumptions.
        Amounts, approvers and policy conclusions cannot be changed.
      </p>
      {drafts.map((draft) => {
        const now = edited[draft.proposal_id];
        return (
          <article key={draft.proposal_id} className="card">
            <header>
              <strong>{draft.proposal_id}</strong> · {draft.project_id} {draft.project_name}
            </header>
            <div className="grid">
              <div>
                <div className="metric">
                  {draft.currency} {draft.estimated_net_monthly_saving}
                </div>
                <div className="muted">estimated net monthly saving · {draft.saving_basis}</div>
              </div>
              <dl>
                <dt>Approvers</dt>
                <dd>{draft.approvers.join(", ") || "—"}</dd>
                <dt>Change class</dt>
                <dd>{draft.change_class ?? "—"}</dd>
                <dt>Resource</dt>
                <dd>
                  {draft.resource_id} ({draft.environment}, {draft.criticality}) ·{" "}
                  {draft.current_configuration}
                </dd>
              </dl>
            </div>
            <label htmlFor={`action-${draft.proposal_id}`}>Proposed action</label>
            <textarea
              id={`action-${draft.proposal_id}`}
              value={now.action}
              onChange={(event) => change(draft.proposal_id, "action", event.target.value)}
            />
            <label htmlFor={`scope-${draft.proposal_id}`}>Scope</label>
            <input
              id={`scope-${draft.proposal_id}`}
              value={now.scope}
              onChange={(event) => change(draft.proposal_id, "scope", event.target.value)}
            />
            <label htmlFor={`assumptions-${draft.proposal_id}`}>
              Assumptions (one per line)
            </label>
            <textarea
              id={`assumptions-${draft.proposal_id}`}
              value={now.assumptions}
              onChange={(event) => change(draft.proposal_id, "assumptions", event.target.value)}
            />
            <dl>
              <dt>Policy</dt>
              <dd>
                {draft.policy_references
                  .map((ref) => `${ref.citation} (${ref.section})`)
                  .join("; ") || "—"}
              </dd>
              <dt>Preconditions</dt>
              <dd>{draft.preconditions.join("; ") || "—"}</dd>
              <dt>Risks</dt>
              <dd>{draft.risks.join("; ") || "—"}</dd>
              <dt>Rollback</dt>
              <dd>{draft.rollback}</dd>
              <dt>Evidence</dt>
              <dd>{draft.fact_ids.join(", ")}</dd>
            </dl>
          </article>
        );
      })}
      <div className="actions">
        <button className="primary" disabled={busy} onClick={() => onDecide("submit", ids, edits())}>
          Submit and raise the ticket
        </button>
        <button disabled={busy} onClick={() => onDecide("discard", ids, {})}>
          Discard
        </button>
      </div>
    </section>
  );
}
