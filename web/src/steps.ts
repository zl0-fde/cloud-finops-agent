// What each graph step is shown as while the answer is being prepared.
export const STEP_LABELS: Record<string, string> = {
  authenticate: "Checking who you are and what you may see",
  input_guardrail: "Checking the question",
  understand: "Reading the question",
  validate: "Resolving project, period and cost basis",
  clarify: "Waiting for your reply",
  plan: "Planning",
  execute_tools: "Querying cost data and policies",
  merge_evidence: "Collecting the evidence",
  analyze: "Writing the answer",
  validate_evidence: "Checking every figure against the evidence",
  risk_check: "Checking the business rules",
  response_guardrail: "Final checks",
  proposal: "Drafting a proposal",
  review: "Waiting for your review",
  audit: "Recording the audit trail",
};

export const EXAMPLES = [
  "How much did PRJ-0102 spend in July 2025?",
  "Why was Radiology Image Archive cheaper in May than in April?",
  "Who must approve a Savings Plan purchase?",
  "How can we save money on PRJ-0103?",
  "Why is it up again?",
];

export const BASIS_LABELS = {
  billed_cost: "Invoice basis (billed cost)",
  effective_cost: "Amortized basis (effective cost)",
  list_cost: "List price (on-demand rate)",
} as const;
