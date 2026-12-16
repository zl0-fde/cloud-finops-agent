import { useEffect, useState } from "react";
import type { Api } from "../api";
import type { DemoUser, Session } from "../types";

interface Props {
  api: Api;
  onSignedIn: (session: Session) => void;
}

/** Demo sign-in: choose one of the preset synthetic users. No password. */
export function SignIn({ api, onSignedIn }: Props) {
  const [users, setUsers] = useState<DemoUser[] | null>(null);
  const [chosen, setChosen] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    api
      .demoUsers()
      .then((list) => {
        setUsers(list);
        if (list.length) setChosen(list[0].user_id);
      })
      .catch(() => setError("The API is not reachable."));
  }, [api]);

  async function signIn() {
    setBusy(true);
    setError(null);
    try {
      onSignedIn(await api.login(chosen));
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Sign-in failed.");
    } finally {
      setBusy(false);
    }
  }

  if (error && users === null) return <p className="error">{error}</p>;
  if (users === null) return <p className="muted">Connecting…</p>;
  if (users.length === 0)
    return (
      <p className="error">Demo sign-in is switched off on this API (FINOPS_DEMO_LOGIN).</p>
    );
  return (
    <div className="sign-in">
      <label htmlFor="demo-user">Demo user</label>
      <select id="demo-user" value={chosen} onChange={(event) => setChosen(event.target.value)}>
        {users.map((user) => (
          <option key={user.user_id} value={user.user_id}>
            {user.user_id} — {user.note}
          </option>
        ))}
      </select>
      <button className="primary" onClick={signIn} disabled={busy || !chosen}>
        Sign in
      </button>
      {error && <p className="error">{error}</p>}
      <p className="muted">Synthetic users and data. This is a demo sign-in, not a real one.</p>
    </div>
  );
}
