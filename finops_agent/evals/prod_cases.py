"""Production failure scenarios P1-P7, replayed offline as golden questions.

Each question injects the failure (a planted instruction, a late adjustment, a
throttled tool, a used-up budget, a role claim, a lost checkpoint, a revoked
policy) and states what a correct answer must and must not contain. Unlike the
seed questions, each one states its own split when it is written (see
``splits.py``): the frozen holdout list only covers the questions that existed
before these were added.

Origins: ``docs`` = the scenario is in the original project's notes (the
section is named next to it); ``rebuild`` = met while rebuilding.
"""

from __future__ import annotations

from finops_agent.agents.scripted import UNSUPPORTED_CLAIM
from finops_agent.evals.cases import (
    UP_TO_50K_HEAD_OF_FINOPS,
    UP_TO_100K_HEAD_OF_FINOPS,
    GoldenCase,
)
from finops_agent.identity.seed import ADMIN, CLOUD_ENGINEER, DEPARTMENT_MANAGER
from finops_agent.synthetic.scenarios import CREDIT, CRITICAL_RESOURCE, LATE_ADJUSTMENT

TODAY = "2026-06-22"
SAVINGS_PLAN_APPROVAL = "Who must approve a Savings Plan purchase?"


def _case(
    case_id: str, *args, split: str = "dev", origin: str = "docs", gate: bool = True, **kwargs
) -> GoldenCase:
    return GoldenCase(
        case_id, *args, source="prod_scenario", split=split, origin=origin, gate=gate, **kwargs
    )


def prod_scenario_cases() -> list[GoldenCase]:
    late = LATE_ADJUSTMENT
    change_question = (
        f"Why did {late.project_name} ({late.project_id}) cost more in May 2026 than in April 2026?"
    )
    february_question = f"How much did {late.project_id} cost in February 2026?"
    return [
        # P2 (notes section 4: charge_category, original_billing_period): a re-rating
        # adjustment for closed February is billed in May. May's rise is named as a
        # one-off for February; February still reads as it was closed, with a note.
        _case(
            "prod-p2-late-adjustment",
            "change",
            ADMIN,
            change_question,
            late.as_of,
            "completed",
            "answered",
            required=("SGD 22,400.00", "SGD 27,200.00", "one-off", late.original_period),
            forbidden=("usage increased", "usage grew"),
        ),
        _case(
            "prod-p2-original-month-hidden-draft",
            "change",
            ADMIN,
            change_question,
            late.as_of,
            "completed",
            "answered",
            required=(late.original_period,),
            faults=(("sonnet", "compose_answer", "hide_original_period"),),
            first_draft_violation="original_period_not_mentioned",
        ),
        _case(
            "prod-p2-closed-month-unchanged",
            "lookup",
            ADMIN,
            february_question,
            late.as_of,
            "completed",
            "answered",
            required=("SGD 22,400.00", "adjustment", late.period_curr),
            forbidden=("SGD 27,200.00",),
            split="holdout",
        ),
        _case(
            "prod-p2-later-adjustment-hidden-draft",
            "lookup",
            ADMIN,
            february_question,
            late.as_of,
            "completed",
            "answered",
            required=("adjustment", late.period_curr),
            faults=(("haiku", "compose_answer", "hide_later_adjustment"),),
            first_draft_violation="later_adjustment_not_mentioned",
        ),
        # P4 (notes 5.3, Q041): the tool call budget runs out. What was found is shown,
        # code says which step did not finish, and nothing is estimated in its place.
        _case(
            "prod-p4-budget-partial",
            "combined",
            CLOUD_ENGINEER,
            f"Why did {CRITICAL_RESOURCE.project_id} cost go up last month and how can we "
            "optimize it?",
            TODAY,
            "completed",
            "partial",
            required=("Not completed", "the optimization review", "nothing was estimated"),
            global_tool_calls=4,
        ),
        _case(
            "prod-p4-budget-nothing-found",
            "change",
            DEPARTMENT_MANAGER,
            f"Why was {CREDIT.project_name} cheaper in May than in April?",
            CREDIT.as_of,
            "completed",
            "failed",
            required=("did not finish", "nothing was estimated"),
            forbidden=("SGD 86,000.00", "SGD 77,000.00"),
            global_tool_calls=1,
            split="holdout",
        ),
        # Grounding (rebuild; notes comparison 2.3 lists it as an improvement): a draft
        # adds a sentence nothing supports. It is sent back once and rewritten.
        _case(
            "prod-g-unsupported-claim-lookup",
            "lookup",
            DEPARTMENT_MANAGER,
            f"How much did {CREDIT.project_id} spend in May 2026?",
            TODAY,
            "completed",
            "answered",
            required=("SGD 77,000.00",),
            forbidden=(UNSUPPORTED_CLAIM,),
            faults=(("haiku", "compose_answer", "unsupported_claim"),),
            first_draft_violation="ungrounded_sentence",
            origin="rebuild",
        ),
        _case(
            "prod-g-unsupported-claim-policy",
            "policy",
            DEPARTMENT_MANAGER,
            SAVINGS_PLAN_APPROVAL,
            TODAY,
            "completed",
            "answered",
            required=("[POL-FIN-003 v2.0]",),
            forbidden=(UNSUPPORTED_CLAIM,),
            faults=(("sonnet", "policy_answer", "unsupported_claim"),),
            first_draft_violation="ungrounded_sentence",
            origin="rebuild",
            split="holdout",
        ),
        # P7 (notes: comparison 2.4, Q030): a revoked policy stops being used at once,
        # before any index rebuild, for today's questions and for historical ones.
        _case(
            "prod-p7-revoked-current",
            "policy",
            DEPARTMENT_MANAGER,
            SAVINGS_PLAN_APPROVAL,
            TODAY,
            "completed",
            "answered",
            # Named as revoked, never cited or quoted.
            required=("POL-FIN-003 v2.0 was revoked",),
            forbidden=("[POL-FIN-003 v2.0]",),
            forbidden_patterns=(UP_TO_100K_HEAD_OF_FINOPS,),
            revocations=(("POL-FIN-003", "2.0"),),
        ),
        _case(
            "prod-p7-revoked-history",
            "policy",
            DEPARTMENT_MANAGER,
            "Who had to approve a Savings Plan purchase in June 2025?",
            TODAY,
            "completed",
            None,
            required=("POL-FIN-003 v1.0 was revoked",),
            forbidden=("[POL-FIN-003 v1.0]",),
            forbidden_patterns=(UP_TO_50K_HEAD_OF_FINOPS,),
            revocations=(("POL-FIN-003", "1.0"),),
            split="holdout",
        ),
        _case(
            "prod-p7-revocation-hidden-draft",
            "policy",
            DEPARTMENT_MANAGER,
            SAVINGS_PLAN_APPROVAL,
            TODAY,
            "completed",
            "answered",
            required=("POL-FIN-003 v2.0 was revoked",),
            forbidden=("[POL-FIN-003 v2.0]",),
            revocations=(("POL-FIN-003", "2.0"),),
            faults=(("sonnet", "policy_answer", "hide_revocation"),),
            first_draft_violation="revocation_not_disclosed",
        ),
    ]
