// Sign-in through an OpenID Connect provider: authorization code flow with PKCE,
// as a public client (no secret in the browser). Used when the API reports
// {"mode": "oidc"} at /v1/auth/config.

export interface OidcConfig {
  mode: "oidc";
  issuer: string;
  client_id: string;
  scope: string;
  audience: string;
}

export interface AuthConfig {
  mode: "demo" | "none" | "oidc";
  issuer?: string;
  client_id?: string;
  scope?: string;
  audience?: string;
}

interface Discovery {
  authorization_endpoint: string;
  token_endpoint: string;
  end_session_endpoint?: string;
}

const PENDING_KEY = "finops.oidc.pending";

function base64url(bytes: Uint8Array): string {
  let text = "";
  for (const byte of bytes) text += String.fromCharCode(byte);
  return btoa(text).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function randomString(size = 32): string {
  return base64url(crypto.getRandomValues(new Uint8Array(size)));
}

export async function challengeFor(verifier: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier));
  return base64url(new Uint8Array(digest));
}

async function discover(issuer: string, fetcher: typeof fetch): Promise<Discovery> {
  const response = await fetcher(`${issuer.replace(/\/$/, "")}/.well-known/openid-configuration`);
  if (!response.ok) throw new Error("The sign-in provider could not be reached.");
  return (await response.json()) as Discovery;
}

function redirectUri(): string {
  return `${window.location.origin}${window.location.pathname}`;
}

/** Sends the browser to the provider. Comes back to this page with ?code&state. */
export async function startSignIn(
  config: OidcConfig,
  fetcher: typeof fetch = (...args) => fetch(...args),
  navigate: (url: string) => void = (url) => window.location.assign(url),
): Promise<void> {
  const endpoints = await discover(config.issuer, fetcher);
  const verifier = randomString(48);
  const state = randomString(16);
  sessionStorage.setItem(PENDING_KEY, JSON.stringify({ verifier, state }));
  const params = new URLSearchParams({
    response_type: "code",
    client_id: config.client_id,
    redirect_uri: redirectUri(),
    scope: config.scope,
    state,
    code_challenge: await challengeFor(verifier),
    code_challenge_method: "S256",
  });
  if (config.audience && config.audience !== config.client_id) params.set("audience", config.audience);
  navigate(`${endpoints.authorization_endpoint}?${params}`);
}

export interface OidcTokens {
  access_token: string;
  expires_in?: number;
  id_token?: string;
  refresh_token?: string;
}

/** On return from the provider: exchanges the code for tokens. Null if this is not a return. */
export async function finishSignIn(
  config: OidcConfig,
  search: string = window.location.search,
  fetcher: typeof fetch = (...args) => fetch(...args),
): Promise<OidcTokens | null> {
  const params = new URLSearchParams(search);
  const code = params.get("code");
  if (!code) {
    if (params.get("error")) throw new Error(params.get("error_description") ?? "Sign-in was refused.");
    return null;
  }
  const pending = JSON.parse(sessionStorage.getItem(PENDING_KEY) ?? "null") as
    | { verifier: string; state: string }
    | null;
  sessionStorage.removeItem(PENDING_KEY);
  // The state must be the one this browser sent: otherwise someone else's code
  // was injected into this page.
  if (!pending || params.get("state") !== pending.state) {
    throw new Error("The sign-in response did not match this browser. Please sign in again.");
  }
  const endpoints = await discover(config.issuer, fetcher);
  const response = await fetcher(endpoints.token_endpoint, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({
      grant_type: "authorization_code",
      code,
      redirect_uri: redirectUri(),
      client_id: config.client_id,
      code_verifier: pending.verifier,
    }),
  });
  if (!response.ok) throw new Error("The sign-in provider did not issue a token.");
  return (await response.json()) as OidcTokens;
}

/** The user id shown in the UI, read from the token (display only: the API verifies it). */
export function displayName(token: string): string {
  try {
    const payload = JSON.parse(atob(token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/")));
    return payload.preferred_username ?? payload.email ?? payload.sub ?? "signed in";
  } catch {
    return "signed in";
  }
}

/** New tokens from a refresh token. Providers that rotate refresh tokens return a new one. */
export async function refreshTokens(
  config: OidcConfig,
  refreshToken: string,
  fetcher: typeof fetch = (...args) => fetch(...args),
): Promise<OidcTokens> {
  const endpoints = await discover(config.issuer, fetcher);
  const response = await fetcher(endpoints.token_endpoint, {
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({
      grant_type: "refresh_token",
      refresh_token: refreshToken,
      client_id: config.client_id,
      scope: config.scope,
    }),
  });
  if (!response.ok) throw new Error("The session could not be renewed.");
  return (await response.json()) as OidcTokens;
}

/** Where to send the browser to end the session at the provider, if it supports it. */
export async function signOutUrl(
  config: OidcConfig,
  idToken: string | undefined,
  fetcher: typeof fetch = (...args) => fetch(...args),
): Promise<string | null> {
  const endpoints = await discover(config.issuer, fetcher);
  if (!endpoints.end_session_endpoint) return null;
  const params = new URLSearchParams({
    client_id: config.client_id,
    post_logout_redirect_uri: redirectUri(),
  });
  if (idToken) params.set("id_token_hint", idToken);
  return `${endpoints.end_session_endpoint}?${params}`;
}

/** Milliseconds until a session should be renewed: a minute before it expires. */
export function renewIn(expiresAt: number, now: number = Date.now()): number {
  return Math.max(0, expiresAt - now - 60_000);
}
