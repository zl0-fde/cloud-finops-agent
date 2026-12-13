"""The answer judge: a 0/1/2 score with quoted evidence, and its check.

``LlmJudge`` sends the question, the answer and the evidence to a model with
one of the two rubrics in ``judge_rubrics.py`` and reads back a JSON verdict.
A verdict counts only if it is well formed and every quote it gives occurs in
the answer or the evidence. That is the check on the judge's reasons: a judge
that invents its evidence is not trusted, whatever its score.

``ChecksJudge`` fills the same slot offline with the deterministic checks
(figures, citations, versions, periods, one-off items, grounding). It is what
the release gate already enforces, and the baseline the LLM judge is compared
with: the judge earns its cost on what the checks miss (a dropped condition,
an unsupported statement in the evidence's own words).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from finops_agent.agents.reasoner import Reasoner, parse_json_object
from finops_agent.evals.judge_rubrics import JUDGE_PROMPT_VERSION, RUBRICS

MAX_EVIDENCE_CHARS = 30_000
# Which rubric criterion a deterministic violation speaks to (for ChecksJudge).
_CODE_CRITERIA: dict[str, tuple[str, ...]] = {
    "amount_not_in_evidence": ("figures_match", "approvers_complete"),
    "amount_mismatch": ("figures_match", "approvers_complete"),
    "figure_not_in_cited_passages": ("approvers_complete", "conditions_complete"),
    "period_not_stated": ("figures_match",),
    "wrong_version_cited": ("version_in_force",),
    "unknown_document_cited": ("version_in_force", "no_unsupported_claim"),
    "no_document_cited": ("version_in_force",),
    "one_off_not_mentioned": ("one_off_named",),
    "original_period_not_mentioned": ("one_off_named",),
    "later_adjustment_not_mentioned": ("one_off_named",),
    "second_basis_missing": ("basis_clear",),
    "change_attributed_to_usage": ("no_unsupported_claim",),
    "ungrounded_sentence": ("no_unsupported_claim",),
    "revocation_not_disclosed": ("version_in_force",),
}
_SPACE = re.compile(r"\s+")


@dataclass(frozen=True)
class JudgeInput:
    case_id: str
    rubric: str
    question: str
    answer: str
    evidence: str


@dataclass(frozen=True)
class JudgeVerdict:
    score: int | None
    failed_criteria: tuple[str, ...] = ()
    answer_quotes: tuple[str, ...] = ()
    evidence_quotes: tuple[str, ...] = ()
    reason: str = ""
    valid: bool = True
    problem: str | None = None
    model_id: str = ""
    usage: dict[str, int] = field(default_factory=dict)


class Judge(Protocol):
    judge_id: str

    def grade(self, item: JudgeInput) -> JudgeVerdict: ...


def judge_evidence(evidence: dict[str, Any], params: dict[str, Any], asker_role: str = "") -> str:
    """The evidence as a reader would see it: who asked, facts, passages, notes, rules."""
    lines: list[str] = []
    if asker_role:
        # Without it a judge cannot tell an allowed view of a restricted document
        # from a leak (found in the first real-model calibration).
        lines.append(f"Asked by: role={asker_role} (access already checked by the system)")
    keep = ("project_id", "project_name", "period_start", "period_end", "period_prev")
    keep += ("period_curr", "basis_label", "as_of_date")
    context = {key: params[key] for key in keep if params.get(key)}
    if context:
        lines.append("Request: " + "; ".join(f"{key}={value}" for key, value in context.items()))
    for fact in evidence.get("facts", []):
        try:
            amount = f"{Decimal(str(fact['value'])):,.2f}"
        except (InvalidOperation, KeyError):
            amount = str(fact.get("value"))
        where = ", ".join(f"{k}={v}" for k, v in (fact.get("dimensions") or {}).items())
        period = f" period={fact['period']}" if fact.get("period") else ""
        lines.append(
            f"Fact {fact.get('fact_id')}: {fact.get('name')}{period}"
            f"{' (' + where + ')' if where else ''} = {fact.get('unit')} {amount}"
        )
    for item in evidence.get("one_off_items", []):
        lines.append(
            f"One-off: {item['charge_category']} on {item['service']} booked in "
            f"{item['booked_in']} for billing month {item['original_billing_period']}, "
            f"{item['currency']} {item['value']}"
        )
    for passage in evidence.get("passages", []):
        dates = f"in force {passage.get('effective_from')} to {passage.get('effective_to') or '-'}"
        lines.append(f"Passage [{passage.get('citation')}] ({dates}): {passage.get('text')}")
    for assessment in evidence.get("assessments", []):
        lines.append(f"Rule result: {assessment}")
    for note in evidence.get("notes", []):
        lines.append(f"Note: {note}")
    text = "\n".join(lines)
    return text[:MAX_EVIDENCE_CHARS]


def _normal(text: str) -> str:
    return _SPACE.sub(" ", text).strip().lower()


def check_verdict(raw: dict[str, Any], item: JudgeInput) -> JudgeVerdict:
    """Validate a judge's reply: shape, criteria names, and that every quote is real."""
    criteria = RUBRICS[item.rubric]["criteria"]
    assert isinstance(criteria, dict)
    score = raw.get("score")
    failed = tuple(str(name) for name in raw.get("failed_criteria") or ())
    answer_quotes = tuple(str(quote) for quote in raw.get("answer_quotes") or ())
    evidence_quotes = tuple(str(quote) for quote in raw.get("evidence_quotes") or ())
    common = {
        "failed_criteria": failed,
        "answer_quotes": answer_quotes,
        "evidence_quotes": evidence_quotes,
        "reason": str(raw.get("reason") or "")[:500],
    }
    if score not in (0, 1, 2):
        return JudgeVerdict(None, valid=False, problem="score is not 0, 1 or 2", **common)
    unknown = [name for name in failed if name not in criteria]
    if unknown:
        return JudgeVerdict(score, valid=False, problem=f"unknown criteria {unknown}", **common)
    if score < 2 and not failed:
        return JudgeVerdict(score, valid=False, problem="a low score names no criterion", **common)
    if not answer_quotes and not evidence_quotes:
        return JudgeVerdict(score, valid=False, problem="no quotes", **common)
    answer, evidence = _normal(item.answer), _normal(item.evidence)
    invented = [q for q in answer_quotes if _normal(q) not in answer]
    invented += [q for q in evidence_quotes if _normal(q) not in evidence]
    if invented:
        return JudgeVerdict(
            score, valid=False, problem=f"{len(invented)} quote(s) not found", **common
        )
    return JudgeVerdict(score, **common)


class LlmJudge:
    """A model behind the ``Reasoner`` interface, with the judge prompts."""

    def __init__(self, reasoner: Reasoner) -> None:
        self._reasoner = reasoner
        self.judge_id = f"llm:{reasoner.model_id}:{JUDGE_PROMPT_VERSION}"

    def grade(self, item: JudgeInput) -> JudgeVerdict:
        payload = {"question": item.question, "answer": item.answer, "evidence": item.evidence}
        try:
            reply = self._reasoner.complete(f"judge_{item.rubric}", payload)
        except Exception as exc:  # a failed call is an invalid verdict, not a crash
            return JudgeVerdict(None, valid=False, problem=f"call failed: {type(exc).__name__}")
        usage = {"input_tokens": reply.input_tokens, "output_tokens": reply.output_tokens}
        try:
            raw = parse_json_object(reply.text)
        except ValueError:
            return JudgeVerdict(
                None, valid=False, problem="reply is not JSON", model_id=reply.model_id, usage=usage
            )
        verdict = check_verdict(raw, item)
        return JudgeVerdict(**{**verdict.__dict__, "model_id": reply.model_id, "usage": usage})


def bedrock_judge(model_id: str, region_name: str = "us-west-2") -> LlmJudge:
    """The judge on Bedrock. Needs AWS credentials and bedrock:InvokeModel; it is billed."""
    import boto3

    from finops_agent.agents.bedrock import BedrockReasoner
    from finops_agent.evals.judge_rubrics import JUDGE_PROMPTS

    client = boto3.client("bedrock-runtime", region_name=region_name)
    return LlmJudge(BedrockReasoner(client, model_id, prompts=JUDGE_PROMPTS, max_tokens=1024))


class ChecksJudge:
    """The deterministic checks in the judge's slot: 2 if they pass, 0 if not."""

    judge_id = "checks:figures+citations+periods+one-off+grounding"

    def __init__(self, check: Any) -> None:
        # check(case_id, answer_text) -> list of violation codes
        self._check = check

    def grade(self, item: JudgeInput) -> JudgeVerdict:
        codes = self._check(item.case_id, item.answer)
        first = item.answer.split("\n", 1)[0][:120]
        criteria = RUBRICS[item.rubric]["criteria"]
        assert isinstance(criteria, dict)
        failed = tuple(
            dict.fromkeys(
                name
                for code in codes
                for name in _CODE_CRITERIA.get(code, ("no_unsupported_claim",))
                if name in criteria
            )
        )
        return JudgeVerdict(
            0 if codes else 2,
            failed_criteria=failed,
            answer_quotes=(first,),
            reason=", ".join(codes) or "all checks pass",
            model_id="deterministic",
        )
