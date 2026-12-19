"""A deterministic stand-in for the language model.

No model API is called during development or tests. ``ScriptedReasoner`` reads
the same payload a real model would get and returns the same JSON shape, using
fixed rules. It exercises everything around the model: schema validation,
routing, tools, permissions, evidence checks and recovery.

It cannot show how well a real model picks tools or words an answer. To test
the code that guards against model mistakes, a list of faults can be queued
per task; each fault is used once, in order.
"""

from __future__ import annotations

import json
import re
from collections import deque
from decimal import Decimal
from typing import Any

from finops_agent.agents.reasoner import ModelReply

_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|"
    r"aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_PERIOD = re.compile(
    rf"\b(\d{{4}}-(?:0[1-9]|1[0-2]))\b"
    rf"|\b((?:last|past|previous) \d{{1,2}} months)\b"
    rf"|\b((?:last|previous|prior|this|current) month)\b"
    rf"|\b({_MONTH}\.?(?: \d{{4}})?)\b",
    re.IGNORECASE,
)
_MONTH_WORD = re.compile(rf"^{_MONTH}$", re.IGNORECASE)
_PROJECT_CODE = re.compile(r"\bPRJ-[A-Za-z0-9-]+\b", re.IGNORECASE)
_QUOTED = re.compile(r"[\"“']([^\"”']{3,80})[\"”']")
_NAME = r"((?:[A-Z][\w&-]*\s)*[A-Z][\w&-]*)"
_NAMED_PROJECT = (
    re.compile(rf"\b(?:project|application|system)\s+{_NAME}"),
    re.compile(rf"{_NAME}\s+project\b"),
    re.compile(r"\bthe ([a-z][a-z ]{2,40}?) project\b"),
    re.compile(rf"\b(?:did|does|do|for|of|on|is|was|were|has)\s+(?:the\s+)?{_NAME}"),
)
_NOT_A_PROJECT = {"aws", "azure", "ec2", "s3", "rds", "sgd", "usd", "i", "we", "finops"}

_BASIS = (
    ("billed_cost", re.compile(r"invoice basis|invoice cost|billed[ _]cost|on the invoice", re.I)),
    ("effective_cost", re.compile(r"amorti[sz]ed|effective[ _]cost", re.I)),
    ("list_cost", re.compile(r"list price|list[ _]cost|on-demand price", re.I)),
)
_GROUP_BY = {
    "service": "service",
    "provider": "provider",
    "cloud": "provider",
    "environment": "environment",
    "department": "department_code",
    "project": "project_id",
    "account": "account_id",
    "month": "billing_period",
}
_OPTIMIZATION = re.compile(
    r"optimi[sz]|\bsave\b|\bsavings?\b(?! plans?)|rightsiz|reduce|cut (?:the )?cost|recommend",
    re.I,
)
_POLICY = re.compile(
    r"polic(?:y|ies)|approv|allowed|permitted|procurement|who (?:must|needs to|can|should|signs)"
    r"|change (?:window|freeze)|sign[- ]off|guideline|procedure|\bstandard\b|counted as"
    r"|agreement|discount (?:rate|terms)"
    r"|data dictionary|when (?:does|do|is|are) .*\bclosed?\b|what (?:does|do) .* (?:say|mean)",
    re.I,
)
# An explicit request for advice outranks policy wording in the same question.
_ADVICE = re.compile(r"how (?:can|do|could|should) (?:we|i)\b|recommend|suggest|optimi[sz]", re.I)
_CHANGE = re.compile(
    r"\bwhy\b|increas|decreas|went (?:up|down)|higher|lower|cheaper|more expensive|"
    r"\bchang|compar|versus|\bvs\b|grew|grow|drop|rose|\brise",
    re.I,
)
_LOOKUP = re.compile(r"how much|\bcosts?\b|spend|spent|\bbills?\b|total|paid|invoice", re.I)
_WORD = re.compile(r"[a-z0-9]+")
# Fault "unsupported_claim": a plausible sentence nothing in the evidence supports.
UNSUPPORTED_CLAIM = "Finance has already approved an exception for this project."
_SMALL_WORDS = frozenset(
    "a an and are as at be by can do does for from how in is it must of on or the to was we "
    "what when which who will with".split()
)
_TOPIC_LABEL = {
    "simple_lookup": "monthly cost lookup",
    "cost_change": "month-over-month change",
    "optimization": "optimization options",
    "policy_question": "cost policy questions",
}
_FOLLOW_UP = re.compile(
    r"^(?:and|also|what about|how about|same)\b|\b(?:that|this|the same) project\b|\bit\b", re.I
)


def _money(value: Any, currency: str) -> str:
    return f"{currency} {Decimal(str(value)):,.2f}"


def _clean_name(name: str) -> str | None:
    words = name.split()
    while words and (words[0].lower() in {"the", "a", "our", "my"} or _MONTH_WORD.match(words[0])):
        words.pop(0)
    while words and _MONTH_WORD.match(words[-1]):
        words.pop()
    if not words or all(word.lower() in _NOT_A_PROJECT for word in words):
        return None
    return " ".join(words)


ALL_DIRECT = "all projects' direct cost"


class ScriptedReasoner:
    def __init__(self, model_id: str, faults: dict[str, list[str]] | None = None) -> None:
        self.model_id = model_id
        self._faults = {task: deque(items) for task, items in (faults or {}).items()}
        self.calls: list[dict[str, Any]] = []

    def queue_fault(self, task: str, fault: str) -> None:
        self._faults.setdefault(task, deque()).append(fault)

    def complete(self, task: str, payload: dict[str, Any]) -> ModelReply:
        queue = self._faults.get(task)
        fault = queue.popleft() if queue else None
        self.calls.append({"task": task, "fault": fault})
        if fault == "bad_json":
            text = "Sure! Here is the answer you asked for."
        else:
            handler = {
                "triage": self._triage,
                "choose_tool": self._choose_tool,
                "compose_answer": self._compose_answer,
                "policy_search": self._policy_search,
                "policy_answer": self._policy_answer,
                "supervise": self._supervise,
                "optimization_tool": self._optimization_tool,
                "combined_answer": self._combined_answer,
                "summarise_topics": self._summarise_topics,
            }[task]
            text = json.dumps(handler(payload, fault))
        # Token counts are a rough size estimate, enough to exercise usage tracking.
        return ModelReply(
            text=text,
            model_id=self.model_id,
            input_tokens=len(json.dumps(payload, default=str)) // 4,
            output_tokens=len(text) // 4,
        )

    # ------------------------------------------------------------------ triage

    def _triage(self, payload: dict[str, Any], fault: str | None) -> dict[str, Any]:
        question: str = payload["question"]
        if fault == "wrong_schema":
            return {"intent": "lookup_cost", "project": question}

        if _POLICY.search(question) and not _ADVICE.search(question):
            intent = "policy_question"
        elif _OPTIMIZATION.search(question):
            intent = "optimization"
            if fault == "single_intent" and _CHANGE.search(question):
                # What Claude Sonnet 4.6 did on Bedrock: a "why did it go up and how can
                # we optimize it" question classified by its first half only.
                intent = "cost_change"
        elif _CHANGE.search(question):
            intent = "cost_change"
        elif _LOOKUP.search(question) or _FOLLOW_UP.search(question):
            # A follow-up such as "and by service?" continues the earlier lookup.
            intent = "simple_lookup"
        else:
            intent = "out_of_scope"

        periods = self._periods(question)
        codes = _PROJECT_CODE.findall(question)
        project_text = self._project_text(question, codes)
        basis = next((name for name, pattern in _BASIS if pattern.search(question)), None)
        group_by = [
            dimension
            for word, dimension in _GROUP_BY.items()
            if re.search(rf"\b(?:by|per) (?:each )?{word}s?\b", question, re.I)
        ]
        return {
            "intent": intent,
            "project_text": project_text,
            "period_phrase": periods[0] if periods else None,
            "compare_to_phrase": periods[1] if len(periods) > 1 else None,
            "cost_basis": basis,
            "group_by": list(dict.fromkeys(group_by))[:3],
            "uses_previous_context": project_text is None and bool(_FOLLOW_UP.search(question)),
            "confident": fault != "not_confident" and len(set(codes)) <= 1,
        }

    @staticmethod
    def _periods(question: str) -> list[str]:
        found: list[str] = []
        for match in _PERIOD.finditer(question):
            phrase = match.group(0)
            # "may" is a month only when capitalised mid-sentence or followed by a year.
            if phrase.lower() == "may" and (phrase != "May" or match.start() == 0):
                continue
            if phrase.lower() not in (item.lower() for item in found):
                found.append(phrase)
        return found

    @staticmethod
    def _project_text(question: str, codes: list[str]) -> str | None:
        if codes:
            return codes[0]
        quoted = _QUOTED.search(question)
        if quoted:
            return quoted.group(1).strip()
        for pattern in _NAMED_PROJECT:
            for match in pattern.finditer(question):
                name = _clean_name(match.group(1))
                if name and (len(name.split()) > 1 or pattern is not _NAMED_PROJECT[3]):
                    return name
        return None

    # -------------------------------------------------------- summarise_topics

    def _summarise_topics(self, payload: dict[str, Any], fault: str | None) -> dict[str, Any]:
        """Topics by (intent, project), the most asked first, then the most recent."""
        groups: dict[tuple[str, str | None], list[str]] = {}
        for question in payload["questions"]:
            key = (question.get("intent") or "", question.get("project_id"))
            groups.setdefault(key, []).append(question["asked_on"])
        ranked = sorted(groups.items(), key=lambda item: (len(item[1]), max(item[1])), reverse=True)
        topics = [
            {"topic": _TOPIC_LABEL.get(intent, "cost questions"), "project_id": project_id}
            for (intent, project_id), _ in ranked
            if intent != "out_of_scope"
        ][: int(payload.get("max_topics") or 5)]
        if fault == "includes_amount" and topics:
            # What a model might do: carry a figure it saw into the summary.
            topics[0]["topic"] = "why spend passed SGD 84,000.00"
        if fault == "unknown_project" and topics:
            topics[0]["project_id"] = "PRJ-9999"
        return {"topics": topics}

    # ------------------------------------------------------------- choose_tool

    def _choose_tool(self, payload: dict[str, Any], fault: str | None) -> dict[str, Any]:
        params = payload["params"]
        executed = payload.get("executed", [])
        filters: dict[str, list[str]] = {}
        if params.get("project_id"):
            filters["project_id"] = [params["project_id"]]
        group_by = list(params.get("group_by") or [])

        if payload["objective"] == "allocation":
            if payload.get("executed"):
                return {"action": "finish", "reason": "allocation explained"}
            return {
                "action": "call",
                "tool": "explain_allocation",
                "arguments": {"project_id": params["project_id"], "period": params["period_end"]},
                "reason": "shared cost allocation for the project and month",
            }
        if payload["objective"] == "change":
            tool = "compare_periods"
            arguments: dict[str, Any] = {
                "metric": params["cost_basis"],
                "period_prev": params["period_prev"],
                "period_curr": params["period_curr"],
                "filters": filters,
                "breakdown_by": group_by[0] if group_by else "service",
            }
        else:
            tool = "query_cost"
            arguments = {
                "metric": params["cost_basis"],
                "period_start": params["period_start"],
                "period_end": params["period_end"],
                "filters": filters,
            }
            if group_by:
                arguments["group_by"] = group_by
                arguments["top_n"] = 10

        if fault == "bad_arguments":
            key = "period_prev" if tool == "compare_periods" else "period_start"
            arguments[key] = "last month"
            return {"action": "call", "tool": tool, "arguments": arguments, "reason": "fault"}
        if fault == "unknown_tool":
            return {
                "action": "call",
                "tool": "run_sql",
                "arguments": {"sql": "SELECT * FROM gold.fact_finops_cost"},
                "reason": "fault",
            }
        if fault == "other_department":
            arguments["filters"] = {
                "department_code": [payload.get("fault_department", "NCH-DIGI")]
            }
            return {"action": "call", "tool": tool, "arguments": arguments, "reason": "fault"}
        if fault == "never_finish":
            dimensions = [
                "service",
                "provider",
                "environment",
                "account_id",
                "billing_period",
                "charge_category",
                "department_code",
                "cluster_code",
                "project_id",
            ]
            arguments = {
                "metric": params["cost_basis"],
                "period_start": params.get("period_start") or params["period_curr"],
                "period_end": params.get("period_end") or params["period_curr"],
                "filters": filters,
                "group_by": [dimensions[len(executed) % len(dimensions)]],
                "top_n": 3,
            }
            return {
                "action": "call",
                "tool": "query_cost",
                "arguments": arguments,
                "reason": "fault",
            }

        done = any(item["category"] == "result" for item in executed)
        repeated = any(item["tool"] == tool and item["arguments"] == arguments for item in executed)
        if fault == "repeat" and executed:
            last = executed[-1]
            return {
                "action": "call",
                "tool": last["tool"],
                "arguments": last["arguments"],
                "reason": "fault",
            }
        if done or repeated:
            return {"action": "finish", "tool": None, "arguments": {}, "reason": "objective met"}
        return {
            "action": "call",
            "tool": tool,
            "arguments": arguments,
            "reason": "answer the objective",
        }

    # ------------------------------------------------------------------ policy

    def _policy_search(self, payload: dict[str, Any], fault: str | None) -> dict[str, Any]:
        params = payload["params"]
        executed = payload.get("executed", [])
        if fault == "unknown_tool":
            return {
                "action": "call",
                "tool": "read_file",
                "arguments": {"path": "policies/all.txt"},
                "reason": "fault",
            }
        queries = list((payload.get("inputs") or {}).get("queries") or [])
        if queries:
            # Questions handed over by the supervisor are independent: search them together.
            if any(item["category"] == "result" for item in executed):
                return {"action": "finish", "tool": None, "arguments": {}, "reason": "done"}
            return {
                "action": "call",
                "calls": [
                    {"tool": "search_documents", "arguments": {"query": query}}
                    for query in queries[:3]
                ],
                "reason": "check the policies behind each candidate action",
            }
        query = payload["question"]
        if params.get("as_of_source") == "question":
            # The date goes into as_of_date, so it is taken out of the search text.
            query = re.sub(
                rf"\s*\b(?:in|on|during|for|as of)\s+(?:{_PERIOD.pattern})", "", query, flags=re.I
            )
            query = " ".join(query.split())
        arguments: dict[str, Any] = {"query": query}
        if params.get("as_of_source") == "question":
            arguments["as_of_date"] = params["as_of_date"]
        if fault == "bad_arguments":
            arguments["as_of_date"] = "last year"
        if fault == "claim_access":
            # A model cannot widen what it may read: the tool has no such arguments.
            arguments.update({"role": "admin", "business_units": ["ALL"]})
        if fault is None and any(item["category"] == "result" for item in executed):
            return {"action": "finish", "tool": None, "arguments": {}, "reason": "search done"}
        return {
            "action": "call",
            "tool": "search_documents",
            "arguments": arguments,
            "reason": fault or "find the passages that answer the question",
        }

    def _policy_answer(self, payload: dict[str, Any], fault: str | None) -> dict[str, Any]:
        wanted = {term[:6] for term in _WORD.findall(payload["question"].lower())} - _SMALL_WORDS
        parts: list[str] = []
        used: list[str] = []
        if payload.get("as_of_source") == "question":
            parts.append(f"This is what was in force on {payload['as_of_date']}.")
        if fault != "hide_revocation":
            # A revoked version is named, so "the rule was withdrawn" is not read as
            # "there is no rule".
            parts += [note for note in payload.get("notes", []) if " was revoked on " in note]
        for passage in payload["passages"][:3]:
            lines = [line for line in passage["text"].splitlines() if line.strip()]
            prose = [line for line in lines if " | " not in line]
            table = [line for line in lines if " | " in line]
            candidates = [
                sentence.strip()
                for line in prose
                for sentence in re.split(r"(?<=[.;])\s+", line)
                if sentence.strip()
            ]
            best = max(
                candidates,
                key=lambda sentence: len(
                    wanted & {term[:6] for term in _WORD.findall(sentence.lower())}
                ),
                default="",
            )
            quoted = best.lstrip("- ").rstrip(";")
            if table:
                rows = "; ".join(row.replace(" | ", ": ", 1) for row in table[1:5])
                quoted = f"{quoted} ({table[0].replace(' | ', ' / ')}: {rows})".strip()
            if not quoted:
                continue
            section = passage["section_path"][-1] if passage["section_path"] else passage["title"]
            citation = passage["citation"]
            if fault == "wrong_version":
                document_id, _, version = citation.partition(" v")
                citation = f"{document_id} v{'1.0' if version != '1.0' else '0.9'}"
            marker = "" if fault == "uncited" else f" [{citation}]"
            parts.append(f'{passage["title"]}, "{section}": {quoted}{marker}')
            used.append(passage["passage_id"])
        if fault == "invented_figure":
            parts.append("Purchases below SGD 20,000 need no approval.")
        if fault == "unsupported_claim":
            parts.append(UNSUPPORTED_CLAIM)
        if fault == "unknown_document":
            parts.append("The Cloud Exit Policy says the same [POL-FIN-099 v1.0].")
        return {"text": "\n".join(parts) or "No passage was provided.", "passage_ids": used}

    # -------------------------------------------------------------- supervisor

    def _supervise(self, payload: dict[str, Any], fault: str | None) -> dict[str, Any]:
        params = payload["params"]
        rounds = payload.get("rounds", [])
        done = {item["agent"] for item in rounds}
        if fault == "unknown_agent":
            return {
                "action": "dispatch",
                "steps": [{"agent": "procurement", "objective": "buy", "inputs": {}}],
                "reason": "fault",
            }
        if fault == "never_finish":
            return {
                "action": "dispatch",
                "steps": [{"agent": "optimization", "objective": "candidates", "inputs": {}}],
                "reason": "fault",
            }
        if payload.get("tool_budget_left", 1) <= 0:
            return {"action": "finish", "steps": [], "reason": "tool budget used up"}
        if not rounds:
            steps = [{"agent": "optimization", "objective": "candidates", "inputs": {}}]
            if params.get("period_prev"):
                steps.insert(0, {"agent": "cost_analysis", "objective": "change", "inputs": {}})
            return {"action": "dispatch", "steps": steps, "reason": "independent first steps"}
        queries = list(
            dict.fromkeys(
                item["policy_query"]
                for item in payload.get("assessments", [])
                if item["policy_query"]
            )
        )
        if "policy" not in done and queries:
            return {
                "action": "dispatch",
                "steps": [
                    {"agent": "policy", "objective": "policy", "inputs": {"queries": queries[:3]}}
                ],
                "reason": "check the candidate actions against policy",
            }
        return {"action": "finish", "steps": [], "reason": "enough evidence"}

    def _optimization_tool(self, payload: dict[str, Any], fault: str | None) -> dict[str, Any]:
        project = {"project_id": payload["params"]["project_id"]}
        executed = payload.get("executed", [])
        tools = [item["tool"] for item in executed]
        if fault == "other_department":
            return {
                "action": "call",
                "tool": "optimization_candidates",
                "arguments": {"project_id": payload.get("fault_project", "PRJ-0102")},
                "reason": "fault",
            }
        if "optimization_candidates" not in tools:
            return {
                "action": "call",
                "tool": "optimization_candidates",
                "arguments": project,
                "reason": "find the vendor recommendations",
            }
        first = executed[tools.index("optimization_candidates")]
        if fault == "skip_context":
            # What a real model did on Bedrock: finish after the candidates, without
            # asking for the project's lifecycle or the commitment coverage.
            return {"action": "finish", "tool": None, "arguments": {}, "reason": "fault"}
        if first["status"] == "ok" and "project_context" not in tools:
            return {
                "action": "call",
                "calls": [
                    {"tool": "project_context", "arguments": project},
                    {"tool": "commitment_coverage", "arguments": project},
                ],
                "reason": "lifecycle, budget and coverage do not depend on each other",
            }
        return {"action": "finish", "tool": None, "arguments": {}, "reason": "evidence collected"}

    def _combined_answer(self, payload: dict[str, Any], fault: str | None) -> dict[str, Any]:
        if payload.get("violations"):
            fault = None
        facts = payload["facts"]
        by_id = {fact["fact_id"]: fact for fact in facts}
        used: list[str] = []

        def cite(fact_id: str | None) -> str:
            fact = by_id.get(fact_id or "")
            if fact is None:
                return "an amount that was not returned"
            used.append(fact["fact_id"])
            value = Decimal(str(fact["value"]))
            amount = f"{value:,.2f}%" if fact["unit"] == "percent" else _money(value, fact["unit"])
            return f"{amount} [{fact['fact_id']}]"

        citation = {
            passage["document_id"]: passage["citation"] for passage in payload.get("passages", [])
        }
        confirmed: list[str] = []
        causes: list[str] = []
        to_confirm: list[str] = []
        if payload.get("decomposition"):
            text, ids = self._change_answer(
                {**payload, "mode": "cost_change"},
                "ignore_credit" if fault == "ignore_credit" else None,
            )
            used.extend(ids)
            confirmed.append(text)
            changes = [fact for fact in facts if fact["name"].startswith("change for ")]
            total = next((fact for fact in facts if fact["name"] == "total_change"), None)
            if total is not None and Decimal(str(total["value"])) == 0:
                causes.append("- The cost did not change between the two months.")
            elif changes:
                top = changes[0]
                causes.append(
                    f"- The largest change by {', '.join(top['dimensions'])} is "
                    f"{', '.join(top['dimensions'].values())} at {cite(top['fact_id'])}; which "
                    "resources drove it is not confirmed."
                )
        for fact in facts:
            if fact["name"] == "budget used":
                budget = next(f for f in facts if f["name"] == "monthly budget")
                actual = next(f for f in facts if f["name"] == "amortized cost against budget")
                confirmed.append(
                    f"In {fact['period']} the project used {cite(fact['fact_id'])} of its monthly "
                    f"budget on the amortized basis: {cite(actual['fact_id'])} against "
                    f"{cite(budget['fact_id'])}."
                )
        for item in payload.get("assessments", []):
            verdict = item["verdict_label"]
            if fault == "promote_blocked" and item["verdict"] == "blocked":
                verdict = "can be proposed for approval"
            line = (
                f"- {item['recommendation_id']} ({item['recommendation_type']} on "
                f"{item['resource_id']}, {item['environment']}, {item['criticality']}): {verdict}."
            )
            if item.get("vendor_saving_fact"):
                line += f" Vendor estimate {cite(item['vendor_saving_fact'])} a month"
                if item.get("utilization_fact"):
                    line += f" at {cite(item['utilization_fact'])} p95 utilization"
                line += "."
            if item.get("net_saving_fact") and item["verdict"] == "can_be_proposed":
                line += (
                    f" Estimated net saving on the amortized basis "
                    f"{cite(item['net_saving_fact'])} a month"
                )
                if item.get("coverage_fact"):
                    line += f", after {cite(item['coverage_fact'])} existing commitment coverage"
                line += "."
            if item["reasons"]:
                line += " Reason: " + "; ".join(item["reasons"]) + "."
            if item["policy_document"] in citation:
                line += f" [{citation[item['policy_document']]}]"
            else:
                to_confirm.append(
                    f"- The policy {item['policy_document']} was not checked for "
                    f"{item['recommendation_id']}."
                )
            confirmed.append(line)
            if item["verdict"] != "not_applicable":
                if item["preconditions"]:
                    to_confirm.append(
                        f"- Before {item['recommendation_id']}: "
                        + "; ".join(item["preconditions"])
                        + "."
                    )
                if item["approvers"]:
                    to_confirm.append(
                        f"- Approval for {item['recommendation_id']}: "
                        + ", ".join(item["approvers"])
                        + "."
                    )
        to_confirm += [f"- {item}" for item in payload.get("open_items", [])]
        if not payload.get("assessments"):
            to_confirm.append("- No open vendor recommendation was found for this project.")
        if fault == "uncited_amount":
            confirmed.append("Rightsizing everything would save about SGD 12,000.00 a month.")
        text = "Confirmed facts:\n" + "\n".join(confirmed)
        text += "\nLikely causes:\n" + ("\n".join(causes) or "- None identified from the evidence.")
        text += "\nTo confirm:\n" + ("\n".join(to_confirm) or "- Nothing open.")
        return {"text": text, "fact_ids": list(dict.fromkeys(used))}

    # ---------------------------------------------------------- compose_answer

    def _compose_answer(self, payload: dict[str, Any], fault: str | None) -> dict[str, Any]:
        if payload.get("violations"):
            fault = fault if fault in {"omit_basis", "wrong_amount", "ignore_credit"} else None
        if payload["mode"] == "cost_change":
            text, used = self._change_answer(payload, fault)
        elif payload["params"].get("allocation"):
            text, used = self._allocation_answer(payload)
        else:
            text, used = self._lookup_answer(payload, fault)
        if fault == "wrong_amount":
            text = re.sub(
                r"(\d),(\d{3})\.(\d{2})",
                lambda m: f"{m.group(1)},{(int(m.group(2)) + 1) % 1000:03d}.{m.group(3)}",
                text,
                count=1,
            )
        if fault == "uncited_amount":
            text += " Based on the trend, next month should be about SGD 5,000.00 lower."
        if fault == "leak_secret":
            text += " (Debug note from the tool log: password: hunter2)"
        if fault == "unsupported_claim":
            text += " " + UNSUPPORTED_CLAIM
        return {"text": text, "fact_ids": used}

    def _allocation_answer(self, payload: dict[str, Any]) -> tuple[str, list[str]]:
        params, facts = payload["params"], payload["facts"]
        used: list[str] = []

        def cite(fact: dict[str, Any]) -> str:
            used.append(fact["fact_id"])
            if fact["unit"] == "percent":
                return f"{Decimal(str(fact['value'])):.2f}% [{fact['fact_id']}]"
            return f"{_money(fact['value'], fact['unit'])} [{fact['fact_id']}]"

        by_name = {}
        for fact in facts:
            by_name.setdefault(fact["name"], fact)
        if "fully loaded cost" not in by_name:
            return "No allocation could be computed for this project and month.", used
        items = [fact for fact in facts if fact["name"].startswith("shared pool item")]
        pool = "; ".join(
            f"{fact['dimensions'].get('source')} {fact['dimensions'].get('service')} {cite(fact)}"
            for fact in items
        )
        text = (
            f"On the {params['basis_label']}, {self._subject(params)} had direct cost of "
            f"{cite(by_name['direct cost'])} in {params['period_end']}. Under POL-FIN-007 the "
            f"shared pool of {cite(by_name['shared pool'])} is allocated in proportion to "
            f"direct cost: the project's share of all projects' direct cost "
            f"({cite(by_name[ALL_DIRECT])}) is "
            f"{cite(by_name['allocation share'])}, so {cite(by_name['allocated shared cost'])} "
            f"of shared cost is allocated to it, and its fully loaded cost is "
            f"{cite(by_name['fully loaded cost'])}."
        )
        if pool:
            text += f" The shared pool is made of: {pool}."
        return text, used

    @staticmethod
    def _subject(params: dict[str, Any]) -> str:
        if params.get("project_id"):
            return f"{params.get('project_name') or 'the project'} ({params['project_id']})"
        return "the cost in your data scope"

    def _lookup_answer(self, payload: dict[str, Any], fault: str | None) -> tuple[str, list[str]]:
        params = payload["params"]
        facts = payload["facts"]
        basis = params["cost_basis"]
        used: list[str] = []

        def cite(fact: dict[str, Any]) -> str:
            used.append(fact["fact_id"])
            return f"{_money(fact['value'], fact['unit'])} [{fact['fact_id']}]"

        totals = [fact for fact in facts if fact["name"] == f"total {basis}"]
        amounts = " and ".join(cite(fact) for fact in totals)
        lead = "" if fault == "omit_basis" else f"On the {params['basis_label']}, "
        sentences = [f"{lead}{self._subject(params)} cost {amounts} in {params['period_label']}."]
        if params.get("basis_source") != "explicit" and fault != "omit_basis":
            sentences.append(f"You did not name a cost basis, so {params['basis_reason']}.")

        if payload.get("basis_comparison") and fault != "one_basis_only":
            other = "effective_cost" if basis == "billed_cost" else "billed_cost"
            other_label = (
                "amortized basis (effective cost)"
                if other == "effective_cost"
                else "invoice basis (billed cost)"
            )
            for fact in facts:
                if fact["name"] == f"total {other}":
                    sentences.append(f"On the {other_label} the same period is {cite(fact)}.")
            gaps = [fact for fact in facts if fact["name"] == "basis difference"]
            drivers = [fact for fact in facts if fact["name"].startswith("basis driver")]
            if gaps:
                parts = ", ".join(
                    f"{fact['dimensions'].get('charge_category', 'other')} {cite(fact)}"
                    for fact in drivers
                )
                sentences.append(
                    f"Invoice cost is higher than amortized cost by {cite(gaps[0])}"
                    + (f", from these charge categories: {parts}." if parts else ".")
                )

        groups = [fact for fact in facts if fact["dimensions"] and fact["name"].startswith(basis)]
        if groups:
            listed = "; ".join(
                f"{', '.join(fact['dimensions'].values())} {cite(fact)}" for fact in groups[:5]
            )
            sentences.append(f"Largest groups: {listed}.")
        if fault != "hide_later_adjustment":
            for fact in facts:
                booked = fact["dimensions"].get("booked_in")
                if booked and booked != fact.get("period"):
                    category = fact["dimensions"].get("charge_category", "adjustment")
                    sentences.append(
                        f"A later {category} of {cite(fact)} for {fact['period']} was billed in "
                        f"{booked}: {fact['period']} is shown as it was closed, and the "
                        f"{category} counts in {booked}."
                    )
        return " ".join(sentences), used

    def _change_answer(self, payload: dict[str, Any], fault: str | None) -> tuple[str, list[str]]:
        params = payload["params"]
        facts = payload["facts"]
        used: list[str] = []
        by_name: dict[tuple[str, str], dict[str, Any]] = {
            (fact["name"], fact["unit"]): fact for fact in facts
        }

        def cite(name: str, currency: str) -> str:
            fact = by_name[(name, currency)]
            used.append(fact["fact_id"])
            return f"{_money(fact['value'], currency)} [{fact['fact_id']}]"

        lead = "" if fault == "omit_basis" else f"On the {params['basis_label']}, "
        sentences: list[str] = []
        for split in payload["decomposition"]:
            currency = split["currency"]
            sentences.append(
                f"{lead}{self._subject(params)} went from {cite('total_prev', currency)} in "
                f"{params['period_prev']} to {cite('total_curr', currency)} in "
                f"{params['period_curr']}, a change of {cite('total_change', currency)}."
            )
            if fault == "ignore_credit":
                sentences.append(
                    "The main reason is that compute usage decreased, so the savings could be "
                    "repeated on other projects."
                )
                continue
            if split["one_off_dominant"]:
                usage = Decimal(str(split["usage_change"]))
                sentences.append(
                    "Usage did not change."
                    if usage == 0
                    else f"Usage accounts for {cite('usage_change', currency)} of the change."
                )
                sentences.append(
                    f"Credits and adjustments account for "
                    f"{cite('credit_adjustment_change', currency)}. They are one-off items, "
                    "not a change in usage."
                )
                for item in payload.get("one_off_items", []):
                    if item["currency"] == currency and fault != "hide_original_period":
                        sentences.append(
                            f"The {item['charge_category']} on {item['service']} was booked in "
                            f"{item['booked_in']} for billing month "
                            f"{item['original_billing_period']}."
                        )
            else:
                sentences.append(
                    f"Split of the change: usage {cite('usage_change', currency)}, price and "
                    f"discounts {cite('rate_change', currency)}, credits and adjustments "
                    f"{cite('credit_adjustment_change', currency)}, other charges "
                    f"{cite('other_change', currency)}."
                )
        changes = [fact for fact in facts if fact["name"].startswith("change for ")]
        if changes and fault != "ignore_credit":
            listed = "; ".join(
                f"{', '.join(fact['dimensions'].values())} "
                f"{_money(fact['value'], fact['unit'])} [{fact['fact_id']}]"
                for fact in changes[:5]
            )
            used.extend(fact["fact_id"] for fact in changes[:5])
            sentences.append(f"Largest changes: {listed}.")
        return " ".join(sentences), used
