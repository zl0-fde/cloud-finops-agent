import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Api, readEvents } from "./api";
import { App } from "./App";
import type { AgentResponse, Memory, Proposal } from "./types";

const EMPTY_MEMORY: Memory = {
  preferences: { default_project_id: null, default_cost_basis: null },
  frequent_topics: null,
};

function response(overrides: Partial<AgentResponse>): AgentResponse {
  return {
    request_id: "req-1",
    thread_id: "thread-1",
    status: "completed",
    outcome: "answered",
    intent: "simple_lookup",
    answer: null,
    clarification: null,
    params: {},
    facts: [],
    query_ids: [],
    data_through: {},
    sources: [],
    proposals: [],
    review: null,
    flags: [],
    tool_calls: [],
    model_calls: [],
    trace_id: "trace-1",
    versions: { bundle_id: "vb-test" },
    usage: {},
    ...overrides,
  };
}

const DRAFT: Proposal = {
  proposal_id: "PRO-1",
  recommendation_id: "REC-0103-IDLE",
  project_id: "PRJ-0103",
  project_name: "Genomics Research Sandbox",
  resource_id: "vol-gen-scratch",
  environment: "dev",
  criticality: "normal",
  current_configuration: "18 TB gp3, unattached for 45 days",
  proposed_action: "Delete the unattached scratch volume",
  scope: "vol-gen-scratch in project PRJ-0103",
  currency: "SGD",
  estimated_net_monthly_saving: "606.60",
  saving_basis: "amortized basis (effective cost)",
  assumptions: ["no commitment covers this service"],
  fact_ids: ["fact-1"],
  policy_references: [{ citation: "POL-OPS-005 v1.1", title: "Rightsizing", section: "5" }],
  approvers: ["project owner"],
  change_class: "non-production change",
  preconditions: ["take a snapshot first"],
  risks: ["data loss"],
  rollback: "restore from the snapshot",
  status: "draft",
};

function sse(...events: [string, unknown][]): Response {
  const body = events.map(([event, data]) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`).join("");
  return new Response(body, { headers: { "Content-Type": "text/event-stream" } });
}

function json(data: unknown, status = 200): Response {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

/** A fake API server: routes requests to handlers and records what was sent. */
function fakeApi(handlers: Record<string, (body: unknown) => Response>) {
  const calls: { route: string; body: unknown; auth: string | null }[] = [];
  const fetcher = (async (input: RequestInfo | URL, init?: RequestInit) => {
    const route = `${init?.method ?? "GET"} ${String(input)}`;
    const body = init?.body ? JSON.parse(String(init.body)) : undefined;
    const headers = new Headers(init?.headers);
    calls.push({ route, body, auth: headers.get("Authorization") });
    const handler = handlers[route];
    if (!handler) return json({ detail: "Not Found" }, 404);
    return handler(body);
  }) as typeof fetch;
  return { api: new Api("", fetcher), calls };
}

const BASE = {
  "GET /healthz": () => json({ status: "ok" }),
  "GET /v1/auth/config": () => json({ mode: "demo" }),
  "GET /demo/users": () => json([{ user_id: "ravi.kumar", note: "Cloud engineer" }]),
  "POST /demo/login": () =>
    json({ access_token: "tok-1", user_id: "ravi.kumar", note: "Cloud engineer", expires_in: 60 }),
  "GET /v1/memory": () => json(EMPTY_MEMORY),
  "GET /v1/me": () =>
    json({ user_id: "ravi.kumar", role: "cloud_engineer", is_admin: false,
           scope: { all_data: false, department_codes: ["RGH-CLIN"], project_ids: [] } }),
  "GET /v1/anomalies?status=open": () => json([]),
};

async function signIn() {
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Sign in" }));
  await screen.findByText(/Signed in as/);
  return user;
}

beforeEach(() => sessionStorage.clear());

test("asks a question, streams progress and shows the answer with its evidence", async () => {
  const { api, calls } = fakeApi({
    ...BASE,
    "POST /v1/questions/stream": () =>
      sse(
        ["progress", { node: "understand" }],
        [
          "result",
          response({
            answer: "PRJ-0102 cost SGD 84,000.00 [fact-1] in 2025-07.",
            facts: [{ fact_id: "fact-1", name: "total", value: "84000.00", unit: "SGD", period: "2025-07", query_id: "q-1" }],
          }),
        ],
      ),
  });
  render(<App api={api} />);
  const user = await signIn();

  await user.type(screen.getByLabelText("Message"), "How much did PRJ-0102 spend in July 2025?");
  await user.click(screen.getByRole("button", { name: "Send" }));

  expect(await screen.findByText(/SGD 84,000.00 \[fact-1\]/)).toBeInTheDocument();
  expect(screen.getByText(/Evidence and trace · 1 facts/)).toBeInTheDocument();
  const ask = calls.find((call) => call.route === "POST /v1/questions/stream")!;
  expect(ask.auth).toBe("Bearer tok-1");
  // The request names no user, role or scope: those come from the token.
  expect(ask.body).toEqual({ question: "How much did PRJ-0102 spend in July 2025?" });
});

test("a memory suggestion is answered by a click and sent as a reply in the same thread", async () => {
  const { api, calls } = fakeApi({
    ...BASE,
    "POST /v1/questions/stream": () =>
      sse([
        "result",
        response({
          status: "waiting_for_input",
          outcome: null,
          clarification: {
            field: "project",
            source: "memory",
            question: "You often ask about PRJ-0101 (Radiology Image Archive). Should I look at that project?",
            candidates: [{ project_id: "PRJ-0101", project_name: "Radiology Image Archive" }],
          },
        }),
      ]),
    "POST /v1/threads/thread-1/reply": () =>
      json(response({ answer: "Radiology Image Archive answer.", request_id: "req-2" })),
  });
  render(<App api={api} />);
  const user = await signIn();
  await user.type(screen.getByLabelText("Message"), "Why is it up again?");
  await user.click(screen.getByRole("button", { name: "Send" }));

  expect(await screen.findByText(/nothing is queried until you confirm/)).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: /PRJ-0101 · Radiology Image Archive/ }));

  expect(await screen.findByText("Radiology Image Archive answer.")).toBeInTheDocument();
  const reply = calls.find((call) => call.route === "POST /v1/threads/thread-1/reply")!;
  expect(reply.body).toEqual({ text: "PRJ-0101" });
});

test("a draft is reviewed with an edited scope and submitted, then the ticket is shown", async () => {
  const { api, calls } = fakeApi({
    ...BASE,
    "POST /v1/questions/stream": () =>
      sse(["result", response({ status: "waiting_for_review", answer: "Two candidates were checked.", proposals: [DRAFT] })]),
    "POST /v1/threads/thread-1/review": () =>
      json(
        response({
          answer: "PRO-1 was submitted.",
          proposals: [{ ...DRAFT, status: "submitted", ticket_key: "OPS-1" }],
          review: {
            action: "submit",
            results: [{ proposal_id: "PRO-1", status: "submitted", ticket_key: "OPS-1", assignee: "project owner" }],
          },
        }),
      ),
  });
  render(<App api={api} />);
  const user = await signIn();
  await user.type(screen.getByLabelText("Message"), "How can we save money on PRJ-0103?");
  await user.click(screen.getByRole("button", { name: "Send" }));

  const review = await screen.findByRole("region", { name: "Review" });
  // The amount and approvers are shown, not editable.
  expect(within(review).getByText("SGD 606.60")).toBeInTheDocument();
  expect(within(review).queryByDisplayValue("606.60")).toBeNull();
  const scope = within(review).getByLabelText("Scope");
  await user.clear(scope);
  await user.type(scope, "vol-gen-scratch only");
  await user.click(within(review).getByRole("button", { name: "Submit and raise the ticket" }));

  expect(await screen.findByText(/Ticket/)).toHaveTextContent("Ticket OPS-1 raised for PRO-1");
  expect(screen.queryByRole("region", { name: "Review" })).toBeNull();
  const sent = calls.find((call) => call.route === "POST /v1/threads/thread-1/review")!;
  expect(sent.body).toEqual({
    action: "submit",
    proposal_ids: ["PRO-1"],
    edits: { "PRO-1": { scope: "vol-gen-scratch only" } },
  });
});

test("an expired session signs the user out", async () => {
  const { api } = fakeApi({
    ...BASE,
    "POST /v1/questions/stream": () => json({ detail: "Invalid token: Token has expired" }, 401),
  });
  render(<App api={api} />);
  const user = await signIn();
  await user.type(screen.getByLabelText("Message"), "How much?");
  await user.click(screen.getByRole("button", { name: "Send" }));
  expect(await screen.findByText(/Your session has ended/)).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Sign in" })).toBeInTheDocument();
});

test("a preference the API refuses shows its reason", async () => {
  const { api } = fakeApi({
    ...BASE,
    "PUT /v1/memory/preferences": () =>
      json({ detail: "That project was not found among the projects you can see." }, 422),
  });
  render(<App api={api} />);
  const user = await signIn();
  await user.type(screen.getByLabelText("Default project"), "PRJ-0999");
  await user.click(screen.getByRole("button", { name: "Save preferences" }));
  await waitFor(() =>
    expect(screen.getByRole("status")).toHaveTextContent("not found among the projects you can see"),
  );
});

test("server-sent events split across chunks are read whole", async () => {
  const encoder = new TextEncoder();
  const parts = ['event: progress\ndata: {"no', 'de":"plan"}\n\nevent: result\n', 'data: {"ok":true}\n\n'];
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const part of parts) controller.enqueue(encoder.encode(part));
      controller.close();
    },
  });
  const events = [];
  for await (const event of readEvents(stream)) events.push(event);
  expect(events).toEqual([
    ["progress", { node: "plan" }],
    ["result", { ok: true }],
  ]);
});

test("an admin sees the review queue and grades an answer", async () => {
  const { api, calls } = fakeApi({
    ...BASE,
    "GET /v1/me": () =>
      json({ user_id: "ada.admin", role: "admin", is_admin: true,
             scope: { all_data: true, department_codes: [], project_ids: [] } }),
    "GET /v1/admin/reviews?status=pending": () =>
      json([
        {
          request_id: "req-9",
          user_id: "ravi.kumar",
          reason: "high_risk",
          selected_on: "2026-12-15",
          status: "pending",
          question: "How can we save money on PRJ-0104?",
          answer: "Line one.\nLine two.",
          intent: "optimization",
          proposals: [{ proposal_id: "PRO-9", status: "submitted", ticket_key: "OPS-3" }],
        },
      ]),
    "POST /v1/admin/reviews/req-9": () => json({ request_id: "req-9", verdict: "incorrect" }),
  });
  render(<App api={api} />);
  const user = await signIn();
  await user.click(await screen.findByRole("button", { name: "Quality review" }));
  expect(await screen.findByText("How can we save money on PRJ-0104?")).toBeInTheDocument();
  expect(screen.getByText(/PRO-9 \(submitted, OPS-3\)/)).toBeInTheDocument();
  await user.type(screen.getByLabelText(/Note/), "wrong approver");
  await user.click(screen.getByRole("button", { name: "Incorrect" }));
  expect(await screen.findByText("Nothing waiting for review.")).toBeInTheDocument();
  const sent = calls.find((call) => call.route === "POST /v1/admin/reviews/req-9")!;
  expect(sent.body).toEqual({ verdict: "incorrect", note: "wrong approver" });
});

test("a user who is not an admin is not offered the review queue", async () => {
  const { api, calls } = fakeApi(BASE);
  render(<App api={api} />);
  await signIn();
  await screen.findByText(/What the agent remembers/);
  expect(screen.queryByRole("button", { name: "Quality review" })).toBeNull();
  // Decided from /v1/me: no request that is expected to fail.
  expect(calls.some((call) => call.route.includes("/v1/admin/"))).toBe(false);
});

test("anomalies in the user's scope are listed with their breakdown and can be acknowledged", async () => {
  const anomaly = {
    anomaly_id: "PRJ-0105|*|2026-05|SGD", project_id: "PRJ-0105", department_code: "SMC-DATA",
    service: null, period: "2026-05", currency: "SGD", baseline: "22400.00", actual: "27200.00",
    increase: "4800.00", increase_pct: "21.4", fact_ids: ["f-1"], status: "open",
    acknowledged_by: null, note: null,
    explanation: {
      compared_with: "2026-02",
      notes: ["SGD: credits and adjustments make up 100.00% of the change."],
      decomposition: [{ currency: "SGD", total_prev: "22400.00", total_curr: "27200.00",
        total_change: "4800.00", usage_change: "0.00", rate_change: "0.00",
        credit_adjustment_change: "4800.00", other_change: "0.00" }],
    },
  };
  let open = [anomaly];
  const { api, calls } = fakeApi({
    ...BASE,
    "GET /v1/anomalies?status=open": () => json(open),
    "POST /v1/anomalies/PRJ-0105%7C*%7C2026-05%7CSGD/acknowledge": () => {
      open = [];
      return json({ status: "acknowledged" });
    },
  });
  render(<App api={api} />);
  const user = await signIn();
  await user.click(await screen.findByRole("button", { name: "Anomalies (1)" }));
  const panel = await screen.findByRole("region", { name: "Anomalies" });
  expect(within(panel).getByText("SGD 27200.00")).toBeInTheDocument();
  expect(within(panel).getByText(/credits and adjustments make up 100.00%/)).toBeInTheDocument();
  expect(within(panel).getByText("SGD 4800.00")).toBeInTheDocument(); // the credit/adjustment line
  await user.type(within(panel).getByLabelText(/Note/), "known adjustment");
  await user.click(within(panel).getByRole("button", { name: "Acknowledge" }));
  expect(await within(panel).findByText(/No open anomalies/)).toBeInTheDocument();
  const sent = calls.find((call) => call.route.endsWith("/acknowledge"))!;
  expect(sent.body).toEqual({ note: "known adjustment" });
});
