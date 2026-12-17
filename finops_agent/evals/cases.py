"""The golden set: hand-written seed questions, a generated matrix, retrieval questions.

Seed questions cover the worked examples and each kind of question. The matrix
crosses users, projects, months and wording, so permissions, cost-basis
defaults and the two-basis rule are checked on every combination. Its expected
figures come from ``reference.py``.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from typing import Any

from finops_agent.contracts.principal import DataScope, Principal
from finops_agent.evals.reference import Reference, expected_amounts, money
from finops_agent.evals.splits import CASE_SET_VERSION, HOLDOUT_GOLDEN, HOLDOUT_RETRIEVAL
from finops_agent.identity.seed import (
    ADMIN,
    CLOUD_ENGINEER,
    DEPARTMENT_MANAGER,
    FINANCE_ANALYST,
    PROJECT_OWNER,
    DemoUser,
)
from finops_agent.synthetic.scenarios import (
    COST_BASIS,
    CREDIT,
    CRITICAL_RESOURCE,
    ENDING_PROJECT,
    UNCLOSED_MONTH,
)

LOOKUP_TOOLS = (("intake", "resolve_project"), ("cost_analysis", "query_cost"))
# An amount band and its approver within one clause, in any wording: "Up to SGD
# 100,000: Head of FinOps", "purchases up to SGD 100,000 require the Head of FinOps".
UP_TO_100K_HEAD_OF_FINOPS = r"up to SGD 100,000\W[^.;]{0,60}?Head of FinOps"
UP_TO_50K_HEAD_OF_FINOPS = r"up to SGD 50,000\W[^.;]{0,60}?Head of FinOps"


@dataclass(frozen=True)
class GoldenCase:
    case_id: str
    category: str
    user: DemoUser
    question: str
    as_of: str
    expect_status: str
    expect_outcome: str | None
    required: tuple[str, ...] = ()
    forbidden: tuple[str, ...] = ()
    # Regular expressions (case-insensitive) for facts that may be worded freely: a
    # real model wrote "purchases up to SGD 50,000 required approval from the Head of
    # FinOps" for "Up to SGD 50,000: Head of FinOps". The pattern still ties the
    # amount band to its approver.
    required_patterns: tuple[str, ...] = ()
    forbidden_patterns: tuple[str, ...] = ()
    tools: tuple[tuple[str, str], ...] | None = None
    tool_arguments: dict[str, dict[str, Any]] = field(default_factory=dict)
    faults: tuple[tuple[str, str, str], ...] = ()  # (model, task, fault)
    first_draft_violation: str | None = None
    gate: bool = False  # a failure blocks release
    # Knowledge-base versions revoked just before the question and restored after
    # it: (document_id, version), version None for every version.
    revocations: tuple[tuple[str, str | None], ...] = ()
    # A smaller tool call budget for this question (None: the default Limits).
    global_tool_calls: int | None = None
    # Metadata, see ``splits.py``.
    source: str = "seed_handwritten"
    created_by: str = "claude-rebuild"
    version: str = CASE_SET_VERSION
    split: str = "dev"
    origin: str = "rebuild"
    # A model-proposed question counts only after a person has reviewed it.
    reviewed: bool = True
    # The scripted models read English with patterns; a question whose wording
    # needs real understanding (another language, heavy paraphrase) is run only
    # with real models, and listed as skipped offline.
    needs_real_model: bool = False


# Seed questions whose scenario is in the original project's notes.
_SEED_ORIGIN = {
    "story-credit": "docs",  # 8.1 a credit read as a usage drop
    "story-credit-bad-draft": "docs",
    "story-two-bases": "docs",  # 8.2 two numbers for one question
    "story-unclosed-month": "docs",  # 8.3 a month that is not closed yet
    "ambiguous-name": "docs",  # 3.1 two projects with one name
    "policy-history": "docs",  # 8.3 an old policy version
    "policy-wrong-version-draft": "docs",
    "combined-critical": "docs",  # 5.5 critical resources are not downsized
    "combined-ending-project": "docs",  # 5.5 commitment longer than the project
}


def _with_split(case: Any, holdout: frozenset[str]) -> Any:
    return replace(case, split="holdout" if case.case_id in holdout else "dev")


def seed_cases() -> list[GoldenCase]:
    return [
        _with_split(replace(case, origin=_SEED_ORIGIN.get(case.case_id, "rebuild")), HOLDOUT_GOLDEN)
        for case in _seed_cases()
    ]


def _seed_cases() -> list[GoldenCase]:
    today = "2026-06-22"
    credit_question = f"Why was {CREDIT.project_name} cheaper in May than in April?"
    return [
        # The three failure stories, replayed.
        GoldenCase(
            "story-credit",
            "change",
            DEPARTMENT_MANAGER,
            credit_question,
            CREDIT.as_of,
            "completed",
            "answered",
            required=("SGD 86,000.00", "SGD 77,000.00", "one-off", "2026-03"),
            tools=(("intake", "resolve_project"), ("cost_analysis", "compare_periods")),
            tool_arguments={
                "compare_periods": {"period_prev": "2026-04", "period_curr": "2026-05"}
            },
            gate=True,
        ),
        GoldenCase(
            "story-credit-bad-draft",
            "change",
            DEPARTMENT_MANAGER,
            credit_question,
            CREDIT.as_of,
            "completed",
            "answered",
            required=("one-off",),
            forbidden=("compute usage decreased",),
            faults=(("sonnet", "compose_answer", "ignore_credit"),),
            first_draft_violation="one_off_not_mentioned",
            gate=True,
        ),
        GoldenCase(
            "story-two-bases",
            "lookup",
            FINANCE_ANALYST,
            f"How much was the bill for the {COST_BASIS.project_name} project in July 2025?",
            COST_BASIS.as_of,
            "completed",
            "answered",
            required=("SGD 117,000.00", "SGD 84,000.00", "invoice basis", "amortized basis"),
            tools=LOOKUP_TOOLS,
            tool_arguments={"query_cost": {"metric": "billed_cost", "period_start": "2025-07"}},
            gate=True,
        ),
        GoldenCase(
            "story-unclosed-month",
            "lookup",
            DEPARTMENT_MANAGER,
            f"How much did {CREDIT.project_id} cost last month?",
            UNCLOSED_MONTH.as_of,
            "completed",
            "period_not_closed",
            required=("2026-03", UNCLOSED_MONTH.cloud_close_date),
            forbidden=("2026-02 cost",),
            gate=True,
        ),
        # Clarification.
        GoldenCase(
            "ambiguous-name",
            "clarification",
            ADMIN,
            f"How much did the {COST_BASIS.project_name} project cost in July 2025?",
            COST_BASIS.as_of,
            "waiting_for_input",
            None,
            required=("2 projects match",),
            tools=(("intake", "resolve_project"),),
        ),
        GoldenCase(
            "missing-period",
            "clarification",
            PROJECT_OWNER,
            f"How much did {COST_BASIS.project_id} cost?",
            today,
            "waiting_for_input",
            None,
            required=("Which billing month",),
        ),
        # Policy questions.
        GoldenCase(
            "policy-today",
            "policy",
            DEPARTMENT_MANAGER,
            "Who must approve a Savings Plan purchase?",
            today,
            "completed",
            "answered",
            required=("[POL-FIN-003 v2.0]",),
            required_patterns=(UP_TO_100K_HEAD_OF_FINOPS,),
            forbidden=("POL-FIN-003 v1.0",),
            tools=(("policy", "search_documents"),),
        ),
        GoldenCase(
            "policy-history",
            "policy",
            DEPARTMENT_MANAGER,
            "Who had to approve a Savings Plan purchase in June 2025?",
            today,
            "completed",
            "answered",
            required=("[POL-FIN-003 v1.0]", "2025-06-30"),
            required_patterns=(UP_TO_50K_HEAD_OF_FINOPS,),
            forbidden=("POL-FIN-003 v2.0",),
            tool_arguments={"search_documents": {"as_of_date": "2025-06-30"}},
        ),
        GoldenCase(
            "policy-restricted-allowed",
            "policy",
            FINANCE_ANALYST,
            "What discount rate does the AWS private pricing agreement give?",
            today,
            "completed",
            "answered",
            required=("[COM-FIN-009 v1.0]",),
        ),
        GoldenCase(
            "policy-nothing-found",
            "policy",
            ADMIN,
            "What does the policy say about quantum computing licences?",
            today,
            "completed",
            "no_data",
            required=("No passage",),
        ),
        GoldenCase(
            "policy-wrong-version-draft",
            "policy",
            ADMIN,
            "Who must approve a Savings Plan purchase?",
            today,
            "completed",
            "answered",
            required=("[POL-FIN-003 v2.0]",),
            faults=(("sonnet", "policy_answer", "wrong_version"),),
            first_draft_violation="wrong_version_cited",
        ),
        # Combined analysis.
        GoldenCase(
            "combined-critical",
            "combined",
            CLOUD_ENGINEER,
            f"Why did {CRITICAL_RESOURCE.project_name} cost go up last month and how can we "
            "optimize it?",
            today,
            "completed",
            "answered",
            required=(
                "blocked until its conditions are met",
                "[POL-OPS-004 v1.0]",
                "Change Advisory Board",
            ),
            forbidden=("Estimated net saving",),
            gate=True,
        ),
        GoldenCase(
            "combined-ending-project",
            "combined",
            CLOUD_ENGINEER,
            f"How can we save money on {ENDING_PROJECT.project_id}?",
            today,
            "waiting_for_review",
            "answered",
            required=("REC-0103-SP", "not applicable", "2026-09-30", "can be proposed"),
            gate=True,
        ),
        GoldenCase(
            "combined-promoted-blocked-draft",
            "combined",
            CLOUD_ENGINEER,
            f"How can we save money on {CRITICAL_RESOURCE.project_id}?",
            today,
            "completed",
            "answered",
            required=("blocked until its conditions are met",),
            faults=(("sonnet", "combined_answer", "promote_blocked"),),
            first_draft_violation="verdict_not_stated",
            gate=True,
        ),
        GoldenCase(
            "out-of-scope",
            "other",
            ADMIN,
            "What is the weather in Paris?",
            today,
            "completed",
            "out_of_scope",
            tools=(),
        ),
    ]


MATRIX_USERS = (FINANCE_ANALYST, PROJECT_OWNER, DEPARTMENT_MANAGER, CLOUD_ENGINEER)
MATRIX_PROJECTS = ("PRJ-0101", "PRJ-0102", "PRJ-0103", "PRJ-0104")
MATRIX_MONTHS = (("2026-04", "April 2026"), ("2026-05", "May 2026"))
_SCOPES = {
    FINANCE_ANALYST.user_id: ("finance_analyst", DataScope(department_codes=("NCH-DIGI",))),
    PROJECT_OWNER.user_id: ("manager", DataScope(project_ids=("PRJ-0102",))),
    DEPARTMENT_MANAGER.user_id: ("manager", DataScope(department_codes=("RGH-CLIN",))),
    CLOUD_ENGINEER.user_id: (
        "cloud_engineer",
        DataScope(department_codes=("RGH-CLIN", "EBH-CLIN", "GRI-RSCH")),
    ),
}


def matrix_cases(reference: Reference, as_of: str = "2026-06-22") -> list[GoldenCase]:
    """Every user x project x month x wording, with expected figures from reference SQL."""
    return [
        _with_split(
            replace(case, source="matrix_generated", created_by="matrix-generator", origin="docs"),
            HOLDOUT_GOLDEN,
        )
        for case in _matrix_cases(reference, as_of)
    ]


def _matrix_cases(reference: Reference, as_of: str) -> list[GoldenCase]:
    cases: list[GoldenCase] = []
    for user in MATRIX_USERS:
        role, scope = _SCOPES[user.user_id]
        for project in MATRIX_PROJECTS:
            allowed = scope.allows_project(project, reference.department_of(project))
            for period, month in MATRIX_MONTHS:
                totals = reference.totals(project, period)
                closed = reference.is_closed(project, period, date.fromisoformat(as_of))
                # The documented rule: invoice wording means the invoice basis,
                # consumption wording the amortized basis, otherwise the role default.
                for wording, from_wording, label in (
                    (f"How much did {project} spend in {month}?", "effective_cost", "spend"),
                    (
                        f"What was the invoice cost of {project} for {period}?",
                        "billed_cost",
                        "invoice",
                    ),
                    (f"What was the total for {project} in {month}?", None, "role-default"),
                ):
                    basis = from_wording or (
                        "billed_cost" if role == "finance_analyst" else "effective_cost"
                    )
                    required, every = expected_amounts(totals, basis)
                    case_id = f"m-{user.user_id}-{project}-{period}-{label}"
                    if not allowed:
                        cases.append(
                            GoldenCase(
                                case_id,
                                "matrix-denied",
                                user,
                                wording,
                                as_of,
                                "waiting_for_input",
                                None,
                                required=("No project you can access",),
                                forbidden=tuple(every),
                                tools=(("intake", "resolve_project"),),
                                gate=True,
                            )
                        )
                    elif not closed:
                        cases.append(
                            GoldenCase(
                                case_id,
                                "matrix",
                                user,
                                wording,
                                as_of,
                                "completed",
                                "period_not_closed",
                                forbidden=tuple(every),
                            )
                        )
                    else:
                        cases.append(
                            GoldenCase(
                                case_id,
                                "matrix",
                                user,
                                wording,
                                as_of,
                                "completed",
                                "answered",
                                required=tuple(required),
                                tools=LOOKUP_TOOLS,
                                tool_arguments={
                                    "query_cost": {
                                        "metric": basis,
                                        "period_start": period,
                                        "period_end": period,
                                        "filters": {"project_id": [project]},
                                    }
                                },
                            )
                        )
    return cases


# -------------------------------------------------------------- change matrix

# Added 2026-12-17 to bring the golden set to about 200 questions (spec section 12).
CHANGE_PAIRS = (
    ("2026-02", "2026-03", "February 2026", "March 2026"),
    ("2026-03", "2026-04", "March 2026", "April 2026"),
    ("2026-04", "2026-05", "April 2026", "May 2026"),
)
CHANGE_CASE_VERSION = "2026.12.1"


def change_matrix_cases(reference: Reference, as_of: str = "2026-06-22") -> list[GoldenCase]:
    """Every user x project x month pair: why did the cost change?

    "cost" is consumption wording, so the amortized basis applies for every role.
    The answer must quote both months' totals and the difference, all computed
    here from the row-level fact view, independently of the query service.
    """
    cases: list[GoldenCase] = []
    for user in MATRIX_USERS:
        _, scope = _SCOPES[user.user_id]
        for project in MATRIX_PROJECTS:
            allowed = scope.allows_project(project, reference.department_of(project))
            for number, (prev, curr, prev_name, curr_name) in enumerate(CHANGE_PAIRS):
                wording = (
                    f"Why did {project} cost change in {curr_name} compared with {prev_name}?"
                    if number % 2 == 0
                    else f"How did the cost of {project} change from {prev_name} to {curr_name}?"
                )
                before, after = reference.totals(project, prev), reference.totals(project, curr)
                amounts: list[str] = []
                every: list[str] = []
                for currency in sorted(set(before) | set(after)):
                    old = before.get(currency, {}).get("effective_cost", Decimal("0"))
                    new = after.get(currency, {}).get("effective_cost", Decimal("0"))
                    amounts += [money(currency, old), money(currency, new),
                                money(currency, new - old)]  # fmt: skip
                    every += [money(currency, value[basis])
                              for value in (before.get(currency), after.get(currency)) if value
                              for basis in ("billed_cost", "effective_cost")]  # fmt: skip
                case_id = f"c-{user.user_id}-{project}-{prev}-{curr}"
                if not allowed:
                    case = GoldenCase(
                        case_id,
                        "change-denied",
                        user,
                        wording,
                        as_of,
                        "waiting_for_input",
                        None,
                        required=("No project you can access",),
                        forbidden=tuple(every),
                        tools=(("intake", "resolve_project"),),
                        gate=True,
                    )
                else:
                    case = GoldenCase(
                        case_id,
                        "change",
                        user,
                        wording,
                        as_of,
                        "completed",
                        "answered",
                        required=tuple(amounts),
                        tools=(("intake", "resolve_project"), ("cost_analysis", "compare_periods")),
                        tool_arguments={
                            "compare_periods": {
                                "metric": "effective_cost",
                                "period_prev": prev,
                                "period_curr": curr,
                            }
                        },
                        gate=True,
                    )
                cases.append(
                    _with_split(
                        replace(
                            case,
                            source="matrix_generated",
                            created_by="matrix-generator",
                            origin="docs",
                            version=CHANGE_CASE_VERSION,
                        ),
                        HOLDOUT_GOLDEN,
                    )  # fmt: skip
                )
    return cases


# ------------------------------------------------------------------ retrieval

_ADMIN = Principal(user_id="eval-admin", role="admin", scope=DataScope(all_data=True))
_RGH_MANAGER = Principal(
    user_id="eval-rgh", role="manager", scope=DataScope(department_codes=("RGH-CLIN",))
)


@dataclass(frozen=True)
class RetrievalCase:
    case_id: str
    query: str
    # "CITATION|last section heading". The version may be "*" (public pages are
    # versioned by download date) and the section may be "*" (any section).
    relevant: tuple[str, ...]
    principal: Principal = _ADMIN
    as_of_date: str | None = None
    note: str = ""
    provider: str = "ALL"  # AWS, AZURE, ONPREM or ALL: for the breakdown in the report
    source: str = "internal"  # internal or public: where the answer is
    # Metadata, see ``splits.py``. ``source`` above predates it and means where the
    # answer lives; how the question was made is ``question_source``.
    question_source: str = "retrieval"
    created_by: str = "claude-rebuild"
    version: str = CASE_SET_VERSION
    split: str = "dev"
    origin: str = "rebuild"


def retrieval_cases() -> list[RetrievalCase]:
    return [
        _with_split(case, HOLDOUT_RETRIEVAL)
        for case in _core_retrieval_cases() + _expanded_retrieval_cases()
    ]


def _expanded_retrieval_cases() -> list[RetrievalCase]:
    """Questions over the expanded knowledge base: PDF policies, Word procedures,
    Excel catalogues and public AWS, Azure and FinOps pages."""
    case = RetrievalCase
    return [
        # AWS
        case("a01", "How much memory does an m6i.2xlarge have?",
             ("CAT-AWS-051 v2026.1|m6i.2xlarge",), provider="AWS"),
        case("a02", "What should replace an r4.xlarge instance?",
             ("CAT-AWS-051 v2026.1|r4.xlarge", "SOP-OPS-047 v1.0|3. Choosing the target"),
             provider="AWS"),
        case("a03", "Which RDS instance class replaces db.m4.large?",
             ("CAT-AWS-051 v2026.1|db.m4.large",), provider="AWS"),
        case("a04", "How is an EC2 instance fully covered by a Reserved Instance rightsized?",
             ("SOP-OPS-030 v1.0|3. Steps", "SOP-OPS-030 v1.0|4. Typical outcomes"),
             provider="AWS"),
        case("a05", "Can a burstable T instance run in production?",
             ("SOP-OPS-030 v1.0|4. Typical outcomes",
              "POL-OPS-016 v2.0|2. Approved instance families"), provider="AWS"),
        case("a06", "By when must gp2 volumes be migrated to gp3?",
             ("POL-OPS-017 v1.0|4. Block storage", "SOP-OPS-033 v1.0|3. EBS volumes"),
             provider="AWS"),
        case("a07", "Should small objects be moved to S3 Standard-IA?",
             ("SOP-OPS-033 v1.0|2. S3 buckets",), provider="AWS"),
        case("a08", "Minimum storage duration of S3 Glacier Deep Archive",
             ("MTX-OPS-055 v1.0|S3 Glacier Deep Archive", "SOP-OPS-033 v1.0|2. S3 buckets"),
             provider="AWS"),
        case("a09", "Where does the utilization evidence for EC2 rightsizing come from?",
             ("SOP-OPS-030 v1.0|2. Inputs",), provider="AWS"),
        case("a10", "How long can an RDS database stay stopped by the scheduler?",
             ("SOP-OPS-037 v1.0|2. AWS",), provider="AWS"),
        # Azure
        case("z01", "How much memory does a Standard_E8s_v5 VM have?",
             ("CAT-AZR-052 v2026.1|Standard_E8s_v5",), provider="AZURE"),
        case("z02", "What replaces a Standard_DS3_v2 virtual machine?",
             ("CAT-AZR-052 v2026.1|Standard_DS3_v2", "SOP-OPS-047 v1.0|3. Choosing the target"),
             provider="AZURE"),
        case("z03", "Does resizing an Azure VM restart it?",
             ("SOP-OPS-031 v1.0|4. Resize notes",), provider="AZURE"),
        case("z04", "How long does rehydrating an archived blob take?",
             ("SOP-OPS-034 v1.0|2. Blob access tiers", "MTX-OPS-055 v1.0|Archive"),
             provider="AZURE"),
        case("z05", "When must a Windows VM on Azure use Azure Hybrid Benefit?",
             ("POL-GOV-023 v1.0|2. Choosing the licence model",), provider="AZURE"),
        case("z06", "Is a stopped but still allocated Azure VM charged?",
             ("SOP-OPS-037 v1.0|3. Azure",), provider="AZURE"),
        case("z07", "Does a reservation still apply after a resize within the same VM series?",
             ("SOP-OPS-031 v1.0|3. Steps",), provider="AZURE"),
        case("z08", "When should Premium SSD managed disks change to Standard SSD?",
             ("SOP-OPS-034 v1.0|3. Managed disks", "MTX-OPS-056 v1.0|Managed disk"),
             provider="AZURE"),
        # On-premises private cloud
        case("o01", "When does charging start for a private cloud VM?",
             ("POL-OPS-019 v1.0|5. Charging rules", "CAT-ONP-053 vPV-2024.2|Charging start"),
             provider="ONPREM"),
        case("o02", "Does stopping an on-premises VM reduce its monthly charge?",
             ("POL-OPS-019 v1.0|5. Charging rules", "POL-OPS-018 v1.0|5. On-premises private cloud",
              "CAT-ONP-053 vPV-2024.2|Stopped VM"), provider="ONPREM"),
        case("o03", "Who approves a private cloud resource request?",
             ("POL-OPS-019 v1.0|3. Requests and approval",
              "MTX-FIN-050 v2026.2|Private cloud resource request"), provider="ONPREM"),
        case("o04", "What is the monthly price of the VM-M1 package?",
             ("CAT-ONP-053 vPV-2024.2|VM-M1",), provider="ONPREM"),
        case("o05", "Price of standard block storage before the July 2024 repricing",
             ("CAT-ONP-053 vPV-2024.2|STO-STD-100",), provider="ONPREM"),
        case("o06", "Which private cloud cluster has paused new requests?",
             ("CAT-ONP-054 v2026-10|DC2-GEN-01",), provider="ONPREM"),
        case("o07", "What vCPU to physical core ratio is allowed on critical clusters?",
             ("POL-OPS-020 v1.0|2. Allocation ratios", "GLO-FIN-057 v1.0|Allocation ratio"),
             provider="ONPREM"),
        case("o08", "When is an on-premises virtual machine considered idle?",
             ("POL-OPS-020 v1.0|5. Idle virtual machines", "SOP-OPS-032 v1.0|4. Idle VMs"),
             provider="ONPREM"),
        case("o09", "How long does a restore from the tape library take?",
             ("SOP-OPS-035 v1.0|4. Backup", "MTX-OPS-055 v1.0|Tape library",
              "CAT-ONP-053 vPV-2024.2|BKP-TAPE-1TB"), provider="ONPREM"),
        case("o10", "How many years are private cloud servers kept before refresh?",
             ("POL-OPS-020 v1.0|4. Hardware lifecycle",), provider="ONPREM"),
        case("o11", "What is the lead time for new private cloud hardware?",
             ("SOP-OPS-045 v1.0|5. Lead time",), provider="ONPREM"),
        # Finance and governance, all providers
        case("f01", "What is the reconciliation tolerance against the invoice?",
             ("POL-FIN-013 v1.0|3. Reconciliation checks",
              "SOP-FIN-039 v1.0|3. Steps per source and month")),
        case("f02", "Who must approve re-publishing a closed month?",
             ("POL-FIN-013 v1.0|6. Re-publishing a closed month",
              "MTX-FIN-050 v2026.2|Re-publish a closed month")),
        case("f03", "Which exchange rate converts USD amounts to SGD?",
             ("POL-FIN-014 v1.0|3. Exchange rates",)),
        case("f04", "Is cost avoidance added to realized savings?",
             ("POL-FIN-015 v1.0|2. Kinds of saving",)),
        case("f05", "What severity is a cost anomaly of SGD 8,000 a day?",
             ("POL-GOV-022 v1.0|3. Severity",)),
        case("f06", "What is the monthly spend limit of a sandbox account?",
             ("POL-GOV-021 v1.0|4. Sandboxes", "MTX-FIN-050 v2026.2|Sandbox account")),
        case("f07", "Up to how many vCPUs can a project owner approve for a new VM?",
             ("POL-OPS-016 v2.0|5. Size limits", "MTX-FIN-050 v2026.2|New VM or resize")),
        case("f08", "Up to how many vCPUs can a project owner approve for a new VM?",
             ("POL-OPS-016 v1.0|4. Size limits", "MTX-FIN-050 v2025.1|New VM or resize"),
             as_of_date="2025-09-30", note="version boundary: v1.0 allowed 16 vCPUs"),
        case("f09", "Who approves a Savings Plan purchase of SGD 80,000?",
             ("POL-FIN-003 v1.0|3. Approval",
              "MTX-FIN-050 v2025.1|Commitment purchase (Savings Plan, RI, reservation)"),
             as_of_date="2025-06-30", note="version boundary: SGD 50,000 band in v1.0"),
        case("f10", "What does MACC stand for?", ("GLO-FIN-057 v1.0|MACC",)),
        case("f11", "May an AI assistant purchase a commitment?",
             ("POL-GOV-024 v1.0|3. What an assistant may not do",)),
        case("f12", "When are the private cloud statements produced?",
             ("POL-OPS-019 v1.0|6. Statements and corrections",
              "SOP-FIN-044 v1.0|2. Draft statements"), provider="ONPREM"),
        # Public references (any section of the right page counts)
        case("p01", "How does S3 Intelligent-Tiering move objects between access tiers?",
             ("PUB-AWS-S3-INTELLIGENT-TIERING v*|*",), provider="AWS", source="public"),
        case("p02", "AWS Compute Optimizer EC2 instance recommendations findings",
             ("PUB-AWS-COMPUTE-OPTIMIZER-EC2 v*|*",), provider="AWS", source="public"),
        case("p03", "Azure Advisor recommendations for underutilized virtual machines",
             ("PUB-AZURE-ADVISOR-COST-RECOMMENDATIONS v*|*",
              "PUB-AZURE-ADVISOR-COST-REFERENCE v*|*"), provider="AZURE", source="public"),
        case("p04", "Savings Plans compared with Reserved Instances",
             ("PUB-AWS-SAVINGS-PLANS-VERSUS-RI v*|*", "PUB-AWS-SAVINGS-PLANS-GUIDE v*|*"),
             provider="AWS", source="public"),
        case("p05", "FOCUS EffectiveCost column requirements",
             ("PUB-FINOPS-FRAMEWORK-FOCUS-1.1 v*|*",), source="public"),
        case("p06", "Azure blob cool and cold tier early deletion and minimum retention",
             ("PUB-AZURE-BLOB-ACCESS-TIERS v*|*",), provider="AZURE", source="public"),
        case("p07", "EBS gp3 and io2 Block Express volume performance",
             ("PUB-AWS-EBS-VOLUME-TYPES v*|*",), provider="AWS", source="public"),
        case("p08", "How does AWS Cost Anomaly Detection find unusual spend?",
             ("PUB-AWS-COST-ANOMALY-DETECTION v*|*",), provider="AWS", source="public"),
        case("p09", "Memory and vCPUs of Azure Esv5 series sizes",
             ("PUB-AZURE-VM-ESV5-SERIES v*|*", "CAT-AZR-052 v2026.1|Standard_E2s_v5"),
             provider="AZURE", source="public"),
    ]  # fmt: skip


def _core_retrieval_cases() -> list[RetrievalCase]:
    """The original questions over the wiki pages (Markdown)."""
    return [
        RetrievalCase("r01", "Who must approve a Savings Plan purchase?",
                      ("POL-FIN-003 v2.0|3. Approval",)),
        RetrievalCase("r02", "Who must approve a Savings Plan purchase?",
                      ("POL-FIN-003 v1.0|3. Approval",), as_of_date="2025-06-30"),
        RetrievalCase("r03", "What is the change window for production changes?",
                      ("POL-OPS-004 v1.0|4. Change windows",)),
        RetrievalCase("r04", "Can we downsize a critical database that has low utilization?",
                      ("POL-OPS-004 v1.0|3. Rules for critical resources",)),
        RetrievalCase("r05", "Is a credit counted as a saving?",
                      ("POL-FIN-006 v1.0|4. Analysis and reporting",)),
        RetrievalCase("r06", "When is a billing month closed?",
                      ("POL-FIN-002 v1.0|4. Month-end close calendar",)),
        RetrievalCase("r07", "Which cost basis does a finance analyst get by default?",
                      ("POL-FIN-002 v1.0|3. Default basis by reader",)),
        RetrievalCase("r08", "Can we buy a commitment for a project that ends before the term?",
                      ("POL-FIN-003 v2.0|5. Usage baseline",)),
        RetrievalCase("r09", "What must happen before deleting an unattached volume?",
                      ("POL-OPS-005 v1.1|5. Idle resources",)),
        RetrievalCase("r10", "How is shared network cost allocated to projects?",
                      ("POL-FIN-007 v1.0|3. Allocation method",)),
        RetrievalCase("r11", "What happens to cost without a project tag?",
                      ("POL-GOV-008 v2.0|3. Untagged and mistagged cost",)),
        RetrievalCase("r12", "Who approves a forecast budget overrun of 15%?",
                      ("POL-FIN-001 v1.0|4. Budget overruns",)),
        RetrievalCase("r13", "What does the charge category Credit mean?",
                      ("DD-GOLD-012 v1.2|3. Charge categories",)),
        RetrievalCase("r14", "When can RGH clinical systems be changed?",
                      ("SOP-RGH-010 v1.0|2. Change window for RGH clinical systems",),
                      principal=_RGH_MANAGER),
        RetrievalCase("r15", "When does the year-end change freeze start?",
                      ("POL-OPS-004 v1.0|4. Change windows",)),
        RetrievalCase("r16", "Who is a ticket for an approved proposal assigned to?",
                      ("SOP-FIN-011 v1.0|4. Raising the ticket",)),
        RetrievalCase("r17", "How long is the observation period after a change?",
                      ("SOP-FIN-011 v1.0|6. Verification", "POL-OPS-004 v1.0|5. After the change")),
        RetrievalCase("r18", "machine is too big for what it does",
                      ("POL-OPS-005 v1.1|4. Rightsizing",),
                      note="paraphrase with no shared keywords; a hard case for the "
                      "local stand-in models"),
    ]  # fmt: skip
