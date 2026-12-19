// The shapes the API returns (finops_agent/runtime/service.py: AgentResponse).

export type Status =
  | "completed"
  | "waiting_for_input"
  | "waiting_for_review"
  | "denied"
  | "failed"
  | "rejected"
  | "expired";

export interface Candidate {
  project_id: string;
  project_name: string;
  department_code?: string;
  institution_name?: string;
  remembered_as?: string;
}

export interface Clarification {
  field: "project" | "period";
  question: string;
  candidates: Candidate[];
  source?: "memory";
}

export interface Fact {
  fact_id: string;
  name: string;
  value: string;
  unit?: string | null;
  period?: string | null;
  query_id?: string | null;
}

export interface Source {
  citation: string;
  title: string;
  section_path?: string[];
  document_id: string;
  version: string;
}

export interface PolicyReference {
  citation: string;
  title: string;
  section: string;
}

export interface Proposal {
  proposal_id: string;
  recommendation_id: string;
  project_id: string;
  project_name?: string | null;
  resource_id: string;
  environment: string;
  criticality: string;
  current_configuration: string;
  proposed_action: string;
  scope: string;
  currency: string;
  estimated_net_monthly_saving: string;
  saving_basis: string;
  assumptions: string[];
  fact_ids: string[];
  policy_references: PolicyReference[];
  approvers: string[];
  change_class?: string | null;
  preconditions: string[];
  risks: string[];
  rollback: string;
  status: "draft" | "submitted" | "discarded" | "failed" | "expired";
  ticket_key?: string | null;
}

export interface ReviewResult {
  proposal_id: string;
  status: string;
  ticket_key?: string | null;
  assignee?: string | null;
}

export interface ToolCallRecord {
  call_id: string;
  agent: string;
  tool: string;
  status: string;
  category?: string | null;
  requested_by: string;
}

export interface ModelCallRecord {
  node: string;
  role: string;
  model_id: string;
  task: string;
  ok: boolean;
  input_tokens?: number;
  output_tokens?: number;
  elapsed_ms?: number;
}

export interface AgentResponse {
  request_id: string;
  thread_id: string;
  status: Status;
  outcome: string | null;
  intent: string | null;
  answer: string | null;
  clarification: Clarification | null;
  params: Record<string, unknown>;
  facts: Fact[];
  query_ids: string[];
  data_through: Record<string, string>;
  sources: Source[];
  proposals: Proposal[];
  review: { action: string; results?: ReviewResult[] } | null;
  flags: string[];
  tool_calls: ToolCallRecord[];
  model_calls: ModelCallRecord[];
  trace_id: string;
  versions: { bundle_id?: string } & Record<string, unknown>;
  usage: { input_tokens?: number; output_tokens?: number; tool_calls?: number; model_calls?: number };
}

export interface DemoUser {
  user_id: string;
  note: string;
}

export interface Session {
  access_token: string;
  user_id: string;
  note: string;
  expires_in: number;
  /** Milliseconds since the epoch; set when the session is stored. */
  expires_at?: number;
  /** Signed in through an identity provider: how to renew and end the session. */
  oidc?: {
    issuer: string;
    client_id: string;
    scope: string;
    audience: string;
    refresh_token?: string;
    id_token?: string;
  };
}

export type CostBasis = "billed_cost" | "effective_cost" | "list_cost";

export interface Memory {
  preferences: { default_project_id: string | null; default_cost_basis: CostBasis | null };
  frequent_topics: {
    topics: { topic: string; project_id: string | null; last_asked_at: string }[];
    summarised_until: string;
  } | null;
}

export interface ProposalEdit {
  proposed_action?: string;
  scope?: string;
  assumptions?: string[];
}

export interface QualityReview {
  request_id: string;
  user_id: string;
  reason: "sample" | "high_risk";
  selected_on: string;
  status: "pending" | "correct" | "incorrect";
  question: string | null;
  answer: string | null;
  intent: string | null;
  proposals: { proposal_id: string; status: string; ticket_key: string | null }[];
}

export interface Me {
  user_id: string;
  role: string;
  is_admin: boolean;
  scope: { all_data: boolean; department_codes: string[]; project_ids: string[] };
}

export interface Decomposition {
  currency: string;
  total_prev: string;
  total_curr: string;
  total_change: string;
  usage_change: string;
  rate_change: string;
  credit_adjustment_change: string;
  other_change: string;
  one_off_dominant?: boolean;
}

export interface Anomaly {
  anomaly_id: string;
  project_id: string;
  department_code: string | null;
  service: string | null;
  period: string;
  currency: string;
  baseline: string;
  actual: string;
  increase: string;
  increase_pct: string;
  explanation: {
    compared_with?: string;
    decomposition?: Decomposition[];
    notes?: string[];
    top_changes?: { name: string; value: string; fact_id: string }[];
  };
  fact_ids: string[];
  status: "open" | "acknowledged";
  acknowledged_by: string | null;
  note: string | null;
}
