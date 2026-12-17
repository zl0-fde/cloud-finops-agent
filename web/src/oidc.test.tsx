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
