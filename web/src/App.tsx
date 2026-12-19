import { useEffect, useRef, useState } from "react";
import { type Api, ApiError } from "./api";
import { Anomalies } from "./components/Anomalies";
import { MemoryPanel } from "./components/MemoryPanel";
import { type ChatMessage, Message } from "./components/Message";
import { ReviewPanel } from "./components/ReviewPanel";
import { ReviewQueue } from "./components/ReviewQueue";
import { SignIn } from "./components/SignIn";
import { type OidcConfig, refreshTokens, renewIn, signOutUrl } from "./oidc";
import { EXAMPLES, STEP_LABELS } from "./steps";
import type { AgentResponse, ProposalEdit, Session } from "./types";

const SESSION_KEY = "finops.session";

function storedSession(): Session | null {
  try {
    const raw = sessionStorage.getItem(SESSION_KEY);
    return raw ? (JSON.parse(raw) as Session) : null;
  } catch {
    return null;
  }
}

function providerConfig(session: Session): OidcConfig {
  const { issuer, client_id, scope, audience } = session.oidc!;
  return { mode: "oidc", issuer, client_id, scope, audience };
}

interface AppProps {
  api: Api;
  /** For tests: the provider's endpoints and where the browser is sent. */
  fetcher?: typeof fetch;
  navigate?: (url: string) => void;
}

/** Sign in, ask, answer follow-ups, review a draft, see the ticket. */
export function App({ api, fetcher, navigate = (url) => window.location.assign(url) }: AppProps) {
  const [session, setSession] = useState<Session | null>(storedSession);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [threadId, setThreadId] = useState<string | null>(null);
  const [pending, setPending] = useState<AgentResponse | null>(null);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [step, setStep] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [turns, setTurns] = useState(0);
  const [isAdmin, setIsAdmin] = useState(false);
  const [view, setView] = useState<"chat" | "reviews" | "anomalies">("chat");
  const [openAnomalies, setOpenAnomalies] = useState<number | null>(null);
  const bottom = useRef<HTMLDivElement>(null);

  useEffect(() => {
    bottom.current?.scrollIntoView?.({ behavior: "smooth" });
  }, [messages, pending]);

  // Who the user is to the API: the review queue is offered to admins only.
  useEffect(() => {
    setIsAdmin(false);
    setView("chat");
    setOpenAnomalies(null);
    if (!session) return;
    api
      .me(session.access_token)
      .then((me) => setIsAdmin(me.is_admin))
      .catch(() => setIsAdmin(false));
    api
      .anomalies(session.access_token)
      .then((found) => setOpenAnomalies(found.length))
      .catch(() => setOpenAnomalies(null));
  }, [api, session]);

  function store(next: Session) {
    const stamped = { ...next, expires_at: next.expires_at ?? Date.now() + next.expires_in * 1000 };
    sessionStorage.setItem(SESSION_KEY, JSON.stringify(stamped));
    setSession(stamped);
  }

  function signedIn(next: Session) {
    store(next);
    newConversation();
  }

  function forget() {
    sessionStorage.removeItem(SESSION_KEY);
    setSession(null);
    newConversation();
  }

  /** Ends the session here, and at the provider when signed in through one. */
  async function signOut() {
    const current = session;
    forget();
    if (current?.oidc) {
      try {
        const url = await signOutUrl(providerConfig(current), current.oidc.id_token, fetcher);
        if (url) navigate(url);
      } catch {
        // The local session is gone either way.
      }
    }
  }

  // Renew a provider session a minute before it expires; if that fails, sign out.
  useEffect(() => {
    if (!session?.oidc?.refresh_token || !session.expires_at) return;
    const timer = window.setTimeout(async () => {
      try {
        const tokens = await refreshTokens(
          providerConfig(session),
          session.oidc!.refresh_token!,
          fetcher,
        );
        store({
          ...session,
          access_token: tokens.access_token,
          expires_in: tokens.expires_in ?? 3600,
          expires_at: undefined,
          oidc: {
            ...session.oidc!,
            refresh_token: tokens.refresh_token ?? session.oidc!.refresh_token,
            id_token: tokens.id_token ?? session.oidc!.id_token,
          },
        });
      } catch {
        forget();
        setError("Your session has ended. Please sign in again.");
      }
    }, renewIn(session.expires_at));
    return () => window.clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [session, fetcher]);

  function newConversation() {
    setMessages([]);
    setThreadId(null);
    setPending(null);
    setError(null);
  }

  function record(response: AgentResponse) {
    setMessages((current) => [...current, { role: "assistant", response }]);
    setThreadId(response.thread_id);
    const waiting = ["waiting_for_input", "waiting_for_review"].includes(response.status);
    setPending(waiting ? response : null);
    setTurns((count) => count + 1);
  }

  async function run(action: () => Promise<AgentResponse>) {
    setBusy(true);
    setError(null);
    try {
      record(await action());
    } catch (caught) {
      if (caught instanceof ApiError && caught.status === 401) {
        forget();
        setError("Your session has ended. Please sign in again.");
      } else {
        setError(caught instanceof ApiError ? caught.detail : "Something went wrong.");
      }
    } finally {
      setBusy(false);
      setStep(null);
    }
  }

  /** A reply if the thread waits for one; otherwise a question in the same thread. */
  async function send(input: string) {
    const value = input.trim();
    if (!value || !session || busy) return;
    setText("");
    setMessages((current) => [...current, { role: "user", text: value }]);
    const token = session.access_token;
    if (pending?.status === "waiting_for_input" && threadId) {
      await run(() => api.reply(token, threadId, value));
    } else {
      await run(() =>
        api.ask(token, value, threadId, (event) => setStep(STEP_LABELS[event.node] ?? event.node)),
      );
    }
  }

  async function decide(
    action: "submit" | "discard",
    proposalIds: string[],
    edits: Record<string, ProposalEdit>,
  ) {
    if (!session || !threadId) return;
    const verb = action === "submit" ? "Submit" : "Discard";
    setMessages((current) => [...current, { role: "user", text: `${verb} ${proposalIds.join(", ")}` }]);
    await run(() => api.review(session.access_token, threadId, action, proposalIds, edits));
  }

  const clarification = pending?.status === "waiting_for_input" ? pending.clarification : null;
  const drafts =
    pending?.status === "waiting_for_review"
      ? pending.proposals.filter((proposal) => proposal.status === "draft")
      : [];

  return (
    <div className="layout">
      <aside>
        <h1>FinOps Agent</h1>
        {session ? (
          <>
            <p className="signed-in">
              Signed in as <strong>{session.user_id}</strong>
              <br />
              <span className="muted">{session.note}</span>
            </p>
            <div className="actions">
              <button onClick={newConversation}>New conversation</button>
              <button onClick={() => void signOut()}>Sign out</button>
              {view !== "chat" && (
                <button onClick={() => setView("chat")}>Back to questions</button>
              )}
              {view !== "anomalies" && (
                <button onClick={() => setView("anomalies")}>
                  Anomalies{openAnomalies ? ` (${openAnomalies})` : ""}
                </button>
              )}
              {isAdmin && view !== "reviews" && (
                <button onClick={() => setView("reviews")}>Quality review</button>
              )}
            </div>
            <MemoryPanel api={api} token={session.access_token} refreshKey={turns} />
          </>
        ) : (
          <SignIn api={api} onSignedIn={signedIn} />
        )}
      </aside>
      <main>
        <h2>Cloud cost questions, with evidence</h2>
        {!session && (
          <>
            {error && <p className="error">{error}</p>}
            <p className="muted">
              Choose a demo user and sign in. All data, policies and people here are synthetic.
            </p>
          </>
        )}
        {session && view === "reviews" && <ReviewQueue api={api} token={session.access_token} />}
        {session && view === "anomalies" && (
          <Anomalies api={api} token={session.access_token} onCount={setOpenAnomalies} />
        )}
        {session && view === "chat" && (
          <>
            <div className="messages" aria-live="polite">
              {messages.map((message, index) => (
                <Message key={index} message={message} />
              ))}
              {busy && <p className="progress">{step ?? "Working…"}</p>}
              <div ref={bottom} />
            </div>
            {clarification && clarification.candidates.length > 0 && !busy && (
              <div className="candidates">
                <p className="muted">
                  {clarification.source === "memory"
                    ? "From your memory: nothing is queried until you confirm."
                    : "Pick one, or type another project below."}
                </p>
                {clarification.candidates.map((candidate) => (
                  <button key={candidate.project_id} onClick={() => send(candidate.project_id)}>
                    {candidate.project_id} · {candidate.project_name}
                    {candidate.institution_name ? ` · ${candidate.institution_name}` : ""}
                  </button>
                ))}
                {clarification.source === "memory" && (
                  <button onClick={() => send("no")}>No, none of these</button>
                )}
              </div>
            )}
            {drafts.length > 0 && (
              <ReviewPanel
                key={pending!.request_id}
                drafts={drafts}
                busy={busy}
                onDecide={decide}
              />
            )}
            {messages.length === 0 && (
              <div className="examples">
                <p className="muted">Try one of these:</p>
                {EXAMPLES.map((example) => (
                  <button key={example} onClick={() => send(example)}>
                    {example}
                  </button>
                ))}
              </div>
            )}
            {error && <p className="error">{error}</p>}
            {drafts.length === 0 && (
            <form
              className="composer"
              onSubmit={(event) => {
                event.preventDefault();
                void send(text);
              }}
            >
              <input
                aria-label="Message"
                value={text}
                disabled={busy}
                placeholder={
                  clarification
                    ? "Type your reply…"
                    : "Ask about a cost, a change, a policy or how to save…"
                }
                onChange={(event) => setText(event.target.value)}
              />
              <button className="primary" type="submit" disabled={busy || !text.trim()}>
                Send
              </button>
            </form>
            )}
          </>
        )}
      </main>
    </div>
  );
}
