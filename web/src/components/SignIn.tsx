import { useEffect, useState } from "react";
import type { Api } from "../api";
import { type AuthConfig, type OidcConfig, displayName, finishSignIn, startSignIn } from "../oidc";
import type { DemoUser, Session } from "../types";

interface Props {
  api: Api;
  onSignedIn: (session: Session) => void;
  /** For tests: where the browser was sent, and the page's query string. */
  navigate?: (url: string) => void;
  search?: string;
  fetcher?: typeof fetch;
}

/**
 * Sign-in as the API is configured: through the organisation's identity provider
 * (authorization code + PKCE), or, in a demo, as one of the preset synthetic users.
 */
export function SignIn({ api, onSignedIn, navigate, search, fetcher }: Props) {
  const [config, setConfig] = useState<AuthConfig | null>(null);
  const [users, setUsers] = useState<DemoUser[]>([]);
  const [chosen, setChosen] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const found = await api.authConfig();
        if (cancelled) return;
        setConfig(found);
        if (found.mode === "demo") {
          const list = await api.demoUsers();
          if (cancelled) return;
          setUsers(list);
          if (list.length) setChosen(list[0].user_id);
        } else if (found.mode === "oidc") {
          // Coming back from the provider with ?code=...: finish signing in.
          const tokens = await finishSignIn(found as OidcConfig, search, fetcher);
          if (tokens && !cancelled) {
            window.history.replaceState(null, "", window.location.pathname);
            const provider = found as OidcConfig;
            onSignedIn({
              access_token: tokens.access_token,
              user_id: displayName(tokens.id_token ?? tokens.access_token),
              note: "",
              expires_in: tokens.expires_in ?? 3600,
              oidc: {
                issuer: provider.issuer,
                client_id: provider.client_id,
                scope: provider.scope,
                audience: provider.audience,
                refresh_token: tokens.refresh_token,
                id_token: tokens.id_token,
              },
            });
          }
        }
      } catch (caught) {
        if (!cancelled) setError(caught instanceof Error ? caught.message : "Sign-in failed.");
      }
    })();
    return () => {
      cancelled = true;
    };
    // onSignedIn and the test hooks are stable for the life of the page.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [api]);

  async function demoSignIn() {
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

  async function providerSignIn() {
    setBusy(true);
    setError(null);
    try {
      await startSignIn(config as OidcConfig, fetcher, navigate);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "Sign-in failed.");
      setBusy(false);
    }
  }

  if (config === null)
    return error ? <p className="error">The API is not reachable.</p> : <p className="muted">Connecting…</p>;
  if (config.mode === "oidc")
    return (
      <div className="sign-in">
        <button className="primary" onClick={providerSignIn} disabled={busy}>
          Sign in with your organisation
        </button>
        {error && <p className="error">{error}</p>}
      </div>
    );
  if (config.mode === "none" || users.length === 0)
    return <p className="error">Sign-in is not configured on this API.</p>;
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
      <button className="primary" onClick={demoSignIn} disabled={busy || !chosen}>
        Sign in
      </button>
      {error && <p className="error">{error}</p>}
      <p className="muted">Synthetic users and data. This is a demo sign-in, not a real one.</p>
    </div>
  );
}
