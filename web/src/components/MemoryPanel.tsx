import { useCallback, useEffect, useState } from "react";
import type { Api } from "../api";
import { BASIS_LABELS } from "../steps";
import type { CostBasis, Memory } from "../types";

interface Props {
  api: Api;
  token: string;
  /** Changes whenever a turn finishes, so the panel reloads after the user acts. */
  refreshKey: number;
}

/** What the agent remembers about the signed-in user, and the controls to change it. */
export function MemoryPanel({ api, token, refreshKey }: Props) {
  const [memory, setMemory] = useState<Memory | null>(null);
  const [project, setProject] = useState("");
  const [basis, setBasis] = useState<CostBasis | "">("");
  const [message, setMessage] = useState<string | null>(null);
  const [unavailable, setUnavailable] = useState(false);

  const show = useCallback((loaded: Memory) => {
    setMemory(loaded);
    setProject(loaded.preferences.default_project_id ?? "");
    setBasis(loaded.preferences.default_cost_basis ?? "");
  }, []);

  useEffect(() => {
    api
      .memory(token)
      .then(show)
      .catch(() => setUnavailable(true));
  }, [api, token, refreshKey, show]);

  async function save(event: React.FormEvent) {
    event.preventDefault();
    setMessage(null);
    try {
      show(await api.setPreferences(token, project.trim() || null, basis || null));
      setMessage("Saved.");
    } catch (caught) {
      setMessage(caught instanceof Error ? caught.message.replace(/^\d+: /, "") : "Not saved.");
    }
  }

  async function forget() {
    show(await api.forget(token));
    setMessage("Everything remembered about you was deleted.");
  }

  if (unavailable) return <p className="muted">Memory is not enabled on this API.</p>;
  if (!memory) return null;
  const topics = memory.frequent_topics?.topics ?? [];
  return (
    <section className="memory" aria-label="Memory">
      <h3>What the agent remembers</h3>
      {topics.length ? (
        <ul>
          {topics.map((topic) => (
            <li key={`${topic.topic}-${topic.project_id}`}>
              {topic.topic}
              {topic.project_id && <> · {topic.project_id}</>}
              <span className="muted"> (last {topic.last_asked_at})</span>
            </li>
          ))}
        </ul>
      ) : (
        <p className="muted">No frequent topics yet. They are summarised once a day.</p>
      )}
      <p className="muted">
        Memory only suggests: you confirm before it is used. It never holds an amount.
      </p>
      <form onSubmit={save}>
        <label htmlFor="default-project">Default project</label>
        <input
          id="default-project"
          value={project}
          placeholder="e.g. PRJ-0102"
          onChange={(event) => setProject(event.target.value)}
        />
        <label htmlFor="default-basis">Default cost basis</label>
        <select
          id="default-basis"
          value={basis}
          onChange={(event) => setBasis(event.target.value as CostBasis | "")}
        >
          <option value="">No default (by wording and role)</option>
          {Object.entries(BASIS_LABELS).map(([value, label]) => (
            <option key={value} value={value}>
              {label}
            </option>
          ))}
        </select>
        <button type="submit">Save preferences</button>
      </form>
      <button className="link" onClick={forget}>
        Delete everything remembered about me
      </button>
      {message && <p role="status">{message}</p>}
    </section>
  );
}
