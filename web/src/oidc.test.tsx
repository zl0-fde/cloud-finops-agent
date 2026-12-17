import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Api } from "./api";
import { SignIn } from "./components/SignIn";
import { challengeFor, finishSignIn, type OidcConfig } from "./oidc";

const CONFIG: OidcConfig = {
  mode: "oidc",
  issuer: "https://idp.example",
  client_id: "finops-agent",
  scope: "openid profile email",
  audience: "finops-agent",
};

function json(data: unknown, status = 200) {
  return new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json" } });
}

function provider() {
  const calls: { url: string; body?: string }[] = [];
  const fetcher = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    calls.push({ url, body: init?.body ? String(init.body) : undefined });
    if (url === "/v1/auth/config") return json(CONFIG);
    if (url.endsWith("/.well-known/openid-configuration"))
      return json({
        authorization_endpoint: "https://idp.example/authorize",
        token_endpoint: "https://idp.example/token",
      });
    if (url === "https://idp.example/token")
      return json({ access_token: "header.eyJwcmVmZXJyZWRfdXNlcm5hbWUiOiJmaW9uYS50YW4ifQ.sig", expires_in: 600 });
    return json({ detail: "Not Found" }, 404);
  }) as typeof fetch;
  return { fetcher, calls };
}

beforeEach(() => sessionStorage.clear());

test("PKCE challenge is the unpadded base64url SHA-256 of the verifier", async () => {
  // Expected value computed independently with Python's hashlib.
  expect(await challengeFor("dBjftJeZ4CVP-mJ92K1QzhW8Gr9b4Q4Rb6E6ziwG5Lc")).toBe(
    "L86eKoirmYaSTFOjQQgNd7Ek1Wx4MBmP6_j7NprNQLA",
  );
});

test("sign-in goes to the provider, then the code comes back and is exchanged", async () => {
  const { fetcher, calls } = provider();
  const visited: string[] = [];
  const signedIn = vi.fn();
  const { unmount } = render(
    <SignIn api={new Api("", fetcher)} onSignedIn={signedIn} navigate={(url) => visited.push(url)} search="" fetcher={fetcher} />,
  );
  await userEvent.click(await screen.findByRole("button", { name: "Sign in with your organisation" }));
  await waitFor(() => expect(visited).toHaveLength(1));
  const sent = new URL(visited[0]);
  expect(sent.origin + sent.pathname).toBe("https://idp.example/authorize");
  expect(sent.searchParams.get("code_challenge_method")).toBe("S256");
  expect(sent.searchParams.get("client_id")).toBe("finops-agent");
  const state = sent.searchParams.get("state")!;
  unmount();

  // The provider redirects back with the code and the same state.
  render(<SignIn api={new Api("", fetcher)} onSignedIn={signedIn} search={`?code=abc&state=${state}`} fetcher={fetcher} />);
  await waitFor(() => expect(signedIn).toHaveBeenCalled());
  expect(signedIn.mock.calls[0][0].user_id).toBe("fiona.tan");
  const exchange = calls.find((call) => call.url === "https://idp.example/token")!;
  const form = new URLSearchParams(exchange.body);
  expect(form.get("code")).toBe("abc");
  expect(await challengeFor(form.get("code_verifier")!)).toBe(sent.searchParams.get("code_challenge"));
});

test("a code with a state this browser did not send is refused", async () => {
  const { fetcher } = provider();
  sessionStorage.setItem("finops.oidc.pending", JSON.stringify({ verifier: "v", state: "mine" }));
  await expect(finishSignIn(CONFIG, "?code=stolen&state=theirs", fetcher)).rejects.toThrow(
    /did not match this browser/,
  );
});

import { App } from "./App";

function providerApp(tokenResponse: () => Response) {
  const calls: { url: string; body?: string }[] = [];
  const fetcher = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    calls.push({ url, body: init?.body ? String(init.body) : undefined });
    if (url === "/v1/auth/config") return json(CONFIG);
    if (url.startsWith("/v1/admin/reviews")) return json({ detail: "Admins only." }, 403);
    if (url === "/v1/memory")
      return json({ preferences: { default_project_id: null, default_cost_basis: null }, frequent_topics: null });
    if (url.endsWith("/.well-known/openid-configuration"))
      return json({
        authorization_endpoint: "https://idp.example/authorize",
        token_endpoint: "https://idp.example/token",
        end_session_endpoint: "https://idp.example/logout",
      });
    if (url === "https://idp.example/token") return tokenResponse();
    return json({ detail: "Not Found" }, 404);
  }) as typeof fetch;
  return { fetcher, calls };
}

function storeSession(expiresAt: number) {
  sessionStorage.setItem(
    "finops.session",
    JSON.stringify({
      access_token: "old-access",
      user_id: "fiona.tan",
      note: "",
      expires_in: 60,
      expires_at: expiresAt,
      oidc: { ...CONFIG, refresh_token: "refresh-1", id_token: "id-1" },
    }),
  );
}

test("a provider session is renewed before it expires, keeping the rotated refresh token", async () => {
  storeSession(Date.now() + 30_000); // inside the last minute: renew now
  const { fetcher, calls } = providerApp(() =>
    json({ access_token: "new-access", expires_in: 3600, refresh_token: "refresh-2" }),
  );
  render(<App api={new Api("", fetcher)} fetcher={fetcher} navigate={() => {}} />);
  await waitFor(() =>
    expect(JSON.parse(sessionStorage.getItem("finops.session")!).access_token).toBe("new-access"),
  );
  const stored = JSON.parse(sessionStorage.getItem("finops.session")!);
  expect(stored.oidc.refresh_token).toBe("refresh-2");
  expect(stored.expires_at).toBeGreaterThan(Date.now() + 3_000_000);
  const form = new URLSearchParams(calls.find((c) => c.url === "https://idp.example/token")!.body);
  expect(form.get("grant_type")).toBe("refresh_token");
  expect(form.get("refresh_token")).toBe("refresh-1");
});

test("a renewal the provider refuses ends the session with a message", async () => {
  storeSession(Date.now() + 30_000);
  const { fetcher } = providerApp(() => json({ error: "invalid_grant" }, 400));
  render(<App api={new Api("", fetcher)} fetcher={fetcher} navigate={() => {}} />);
  expect(await screen.findByText(/Your session has ended/)).toBeInTheDocument();
  expect(sessionStorage.getItem("finops.session")).toBeNull();
});

test("signing out also ends the session at the provider", async () => {
  storeSession(Date.now() + 3_600_000);
  const { fetcher } = providerApp(() => json({}, 500));
  const visited: string[] = [];
  render(<App api={new Api("", fetcher)} fetcher={fetcher} navigate={(url) => visited.push(url)} />);
  await userEvent.click(await screen.findByRole("button", { name: "Sign out" }));
  await waitFor(() => expect(visited).toHaveLength(1));
  const url = new URL(visited[0]);
  expect(url.origin + url.pathname).toBe("https://idp.example/logout");
  expect(url.searchParams.get("id_token_hint")).toBe("id-1");
  expect(sessionStorage.getItem("finops.session")).toBeNull();
});
