// The API client. The UI holds no permissions: every call carries the user's
// bearer token and the API decides what that user may see.

import type { AuthConfig } from "./oidc";
import type {
  AgentResponse,
  Anomaly,
  Me,
  CostBasis,
  DemoUser,
  Memory,
  ProposalEdit,
  QualityReview,
  Session,
} from "./types";

export class ApiError extends Error {
  constructor(
    public status: number,
    public detail: string,
  ) {
    super(`${status}: ${detail}`);
  }
}

async function check<T>(response: Response): Promise<T> {
  if (!response.ok) {
    let detail = response.statusText || "The request failed.";
    try {
      const body = await response.json();
      if (typeof body.detail === "string") detail = body.detail;
      else if (body.detail) detail = "The request was not valid.";
    } catch {
      // not JSON: keep the status text
    }
    throw new ApiError(response.status, detail);
  }
  return (await response.json()) as T;
}

export interface ProgressEvent {
  node: string;
}

/** Reads a Server-Sent Events body: yields [event, data] pairs as they arrive. */
export async function* readEvents(
  body: ReadableStream<Uint8Array>,
): AsyncGenerator<[string, unknown]> {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (value) buffer += decoder.decode(value, { stream: true });
    let end = buffer.indexOf("\n\n");
    while (end >= 0) {
      const block = buffer.slice(0, end);
      buffer = buffer.slice(end + 2);
      let event = "message";
      const data: string[] = [];
      for (const line of block.split("\n")) {
        if (line.startsWith("event:")) event = line.slice(6).trim();
        else if (line.startsWith("data:")) data.push(line.slice(5).trim());
      }
      if (data.length) yield [event, JSON.parse(data.join("\n"))];
      end = buffer.indexOf("\n\n");
    }
    if (done) return;
  }
}

export class Api {
  constructor(
    private base = "",
    private fetcher: typeof fetch = (...args) => fetch(...args),
  ) {}

  private headers(token?: string, json = false): HeadersInit {
    const headers: Record<string, string> = {};
    if (token) headers.Authorization = `Bearer ${token}`;
    if (json) headers["Content-Type"] = "application/json";
    return headers;
  }

  async health(): Promise<boolean> {
    try {
      return (await this.fetcher(`${this.base}/healthz`)).ok;
    } catch {
      return false;
    }
  }

  /** How users sign in on this API: demo users, an identity provider, or neither. */
  async authConfig(): Promise<AuthConfig> {
    return check<AuthConfig>(await this.fetcher(`${this.base}/v1/auth/config`));
  }

  /** The preset demo users; empty when demo sign-in is switched off on the API. */
  async demoUsers(): Promise<DemoUser[]> {
    const response = await this.fetcher(`${this.base}/demo/users`);
    if (response.status === 404) return [];
    return check<DemoUser[]>(response);
  }

  async login(userId: string): Promise<Session> {
    return check<Session>(
      await this.fetcher(`${this.base}/demo/login`, {
        method: "POST",
        headers: this.headers(undefined, true),
        body: JSON.stringify({ user_id: userId }),
      }),
    );
  }

  /** Ask a question; ``onProgress`` sees each step as it finishes. */
  async ask(
    token: string,
    question: string,
    threadId: string | null,
    onProgress: (event: ProgressEvent) => void = () => {},
  ): Promise<AgentResponse> {
    const body: Record<string, string> = { question };
    if (threadId) body.thread_id = threadId;
    const response = await this.fetcher(`${this.base}/v1/questions/stream`, {
      method: "POST",
      headers: this.headers(token, true),
      body: JSON.stringify(body),
    });
    if (!response.ok || !response.body) await check(response);
    let result: AgentResponse | null = null;
    for await (const [event, data] of readEvents(response.body!)) {
      if (event === "progress") onProgress(data as ProgressEvent);
      else if (event === "result") result = data as AgentResponse;
    }
    if (!result) throw new ApiError(502, "The answer did not arrive. Please try again.");
    return result;
  }

  async reply(token: string, threadId: string, text: string): Promise<AgentResponse> {
    return check<AgentResponse>(
      await this.fetcher(`${this.base}/v1/threads/${encodeURIComponent(threadId)}/reply`, {
        method: "POST",
        headers: this.headers(token, true),
        body: JSON.stringify({ text }),
      }),
    );
  }

  async review(
    token: string,
    threadId: string,
    action: "submit" | "discard",
    proposalIds: string[],
    edits: Record<string, ProposalEdit> = {},
  ): Promise<AgentResponse> {
    return check<AgentResponse>(
      await this.fetcher(`${this.base}/v1/threads/${encodeURIComponent(threadId)}/review`, {
        method: "POST",
        headers: this.headers(token, true),
        body: JSON.stringify({ action, proposal_ids: proposalIds, edits }),
      }),
    );
  }

  /** Who the caller is to the API: role and data scope. */
  async me(token: string): Promise<Me> {
    return check<Me>(await this.fetcher(`${this.base}/v1/me`, { headers: this.headers(token) }));
  }

  /** Cost anomalies in the caller's data scope. */
  async anomalies(token: string, status: "open" | "acknowledged" | "all" = "open"): Promise<Anomaly[]> {
    return check<Anomaly[]>(
      await this.fetcher(`${this.base}/v1/anomalies?status=${status}`, { headers: this.headers(token) }),
    );
  }

  async acknowledge(token: string, anomalyId: string, note: string): Promise<void> {
    await check(
      await this.fetcher(`${this.base}/v1/anomalies/${encodeURIComponent(anomalyId)}/acknowledge`, {
        method: "POST",
        headers: this.headers(token, true),
        body: JSON.stringify({ note }),
      }),
    );
  }

  /** The quality review queue; ApiError 403 for anyone but an admin. */
  async reviews(token: string, status = "pending"): Promise<QualityReview[]> {
    return check<QualityReview[]>(
      await this.fetcher(`${this.base}/v1/admin/reviews?status=${encodeURIComponent(status)}`, {
        headers: this.headers(token),
      }),
    );
  }

  async grade(token: string, requestId: string, verdict: "correct" | "incorrect", note: string) {
    return check<{ request_id: string; verdict: string }>(
      await this.fetcher(`${this.base}/v1/admin/reviews/${encodeURIComponent(requestId)}`, {
        method: "POST",
        headers: this.headers(token, true),
        body: JSON.stringify({ verdict, note }),
      }),
    );
  }

  async memory(token: string): Promise<Memory> {
    return check<Memory>(
      await this.fetcher(`${this.base}/v1/memory`, { headers: this.headers(token) }),
    );
  }

  async setPreferences(
    token: string,
    defaultProjectId: string | null,
    defaultCostBasis: CostBasis | null,
  ): Promise<Memory> {
    return check<Memory>(
      await this.fetcher(`${this.base}/v1/memory/preferences`, {
        method: "PUT",
        headers: this.headers(token, true),
        body: JSON.stringify({
          default_project_id: defaultProjectId,
          default_cost_basis: defaultCostBasis,
        }),
      }),
    );
  }

  async forget(token: string): Promise<Memory> {
    return check<Memory>(
      await this.fetcher(`${this.base}/v1/memory`, {
        method: "DELETE",
        headers: this.headers(token),
      }),
    );
  }
}
