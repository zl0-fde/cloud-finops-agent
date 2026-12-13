"""Checks a written answer against the evidence the tools returned.

A prompt asks the model to cite facts and state the basis; this code verifies
that it did. An answer passes only if every amount in it is a fact the tools
returned, and the required statements are present.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

BASIS_WORDING: dict[str, tuple[str, ...]] = {
    "billed_cost": ("invoice basis", "billed cost"),
    "effective_cost": ("amortized basis", "amortised basis", "effective cost"),
    "list_cost": ("list price", "list cost"),
}

_CITATION = re.compile(r"\[(fact-[0-9a-f]+-\d+)\]")
# A figure written right before a citation, e.g. "SGD 84,000.00 [fact-ab12cd34-01]".
_CITED_FIGURE = re.compile(
    r"(?:(?P<currency>[A-Z]{3})\s?(?P<amount>-?\d[\d,]*(?:\.\d+)?)"
    r"|(?P<percent>-?\d[\d,]*(?:\.\d+)?)\s?%)"
    r"\s*\[(?P<fact>fact-[0-9a-f]+-\d+)\]"
)
_BRACKETED = re.compile(r"\[[^\]]*\]")
_DATE = re.compile(r"\b\d{4}-\d{2}(?:-\d{2})?\b")
# "April 2026" / "Apr 2026": a period written out. The year is not an amount.
_MONTH_NAMES = (
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
)  # fmt: skip
_NOTE_PERCENT = re.compile(r"(\d+(?:\.\d+)?)\s?%")
_MONTH_YEAR = re.compile(
    r"\b(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?"
    r"|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?\s+((?:19|20)\d{2})\b",
    re.I,
)
_IDENTIFIER = re.compile(r"\b[A-Za-z]+-[A-Za-z0-9-]+\b")
_NUMBER = r"-?\d[\d,]*(?:\.\d+)?"
_MONEY = re.compile(
    rf"\b(?P<c1>[A-Z]{{3}})\s?(?P<n1>{_NUMBER})(?![\d%])"
    rf"|(?<![\w.,-])(?P<n2>{_NUMBER})\s?(?P<c2>SGD|USD)\b"
)
_PERCENT = re.compile(rf"({_NUMBER})\s?%")
_LARGE_NUMBER = re.compile(r"(?<![\w.])-?(?:\d{1,3}(?:,\d{3})+|\d{4,})(?:\.\d+)?(?![\w%])")
_ONE_OFF = re.compile(r"one[- ]off|one[- ]time|non[- ]recurring", re.I)
_CREDIT = re.compile(r"credit|adjustment|refund", re.I)
_USAGE_MOVED = re.compile(
    r"usage (?:\w+ ){0,2}(?:decreas|dropp|drop|fell|went down|reduc|increas|grew|rose|went up)"
    r"|(?:lower|less|reduced|higher|more|increased|decreased) (?:\w+ ){0,2}usage",
    re.I,
)
_CURRENCIES = {"SGD", "USD"}


@dataclass(frozen=True)
class Violation:
    code: str
    detail: str


@dataclass(frozen=True)
class ValidationReport:
    violations: tuple[Violation, ...] = field(default_factory=tuple)

    @property
    def passed(self) -> bool:
        return not self.violations

    def as_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "violations": [{"code": item.code, "detail": item.detail} for item in self.violations],
        }


def _decimal(text: str) -> Decimal | None:
    try:
        return Decimal(text.replace(",", ""))
    except InvalidOperation:
        return None


_NUMERIC_ID = re.compile(r"\d{6,}")


def _numeric_ids(facts: list[dict[str, Any]]) -> set[str]:
    """All-digit identifiers (6+ digits) in the facts' dimensions, e.g. account ids."""
    return {
        str(value)
        for fact in facts
        for value in (fact.get("dimensions") or {}).values()
        if isinstance(value, (str, int)) and _NUMERIC_ID.fullmatch(str(value))
    }


def _period_of(match: re.Match[str]) -> str:
    """'April 2026' -> '2026-04'."""
    month = next(
        index
        for index, name in enumerate(_MONTH_NAMES, start=1)
        if name.startswith(match.group(1).lower()[:3])
    )
    return f"{match.group(2)}-{month:02d}"


def _matches(amount: Decimal, values: list[Decimal]) -> bool:
    """True if the amount is a fact value, exactly or rounded to whole units."""
    for value in values:
        for candidate in (value, abs(value)):
            if amount == candidate:
                return True
            if amount == amount.to_integral_value() and amount == candidate.quantize(Decimal(1)):
                return True
    return False


def validate_answer(
    text: str,
    *,
    evidence: dict[str, Any],
    cost_basis: str | None,
    periods: tuple[str, ...] = (),
) -> ValidationReport:
    """Check an answer against the merged evidence of a request."""
    violations: list[Violation] = []
    facts = evidence.get("facts", [])
    fact_ids = {fact["fact_id"] for fact in facts}
    money_by_currency: dict[str, list[Decimal]] = {}
    percents: list[Decimal] = []
    for fact in facts:
        value = Decimal(str(fact["value"]))
        if fact["unit"] == "percent":
            percents.append(value)
        else:
            money_by_currency.setdefault(fact["unit"], []).append(value)
    for comparison in evidence.get("basis_comparison", []):
        percents.append(Decimal(str(comparison["difference_pct"])))
    for split in evidence.get("decomposition", []):
        percents.append(Decimal(str(split["credit_adjustment_share"])) * 100)
    # A percentage the system itself states in a note may be repeated, e.g. "invoice
    # and amortized cost differ by more than 10%" (a real-model answer quoted it).
    for note in evidence.get("notes", []):
        for match in _NOTE_PERCENT.finditer(str(note)):
            percents.append(Decimal(match.group(1)))

    cited = _CITATION.findall(text)
    for fact_id in cited:
        if fact_id not in fact_ids:
            violations.append(Violation("unknown_fact_cited", fact_id))
    if facts and not cited:
        violations.append(Violation("no_fact_cited", "The answer cites no fact"))

    # A figure must be the value of the fact it cites, in that fact's unit: a
    # number that exists somewhere in the evidence is not enough.
    by_id = {fact["fact_id"]: fact for fact in facts}
    for match in _CITED_FIGURE.finditer(text):
        fact = by_id.get(match.group("fact"))
        if fact is None:
            continue
        value = Decimal(str(fact["value"]))
        if match.group("percent") is not None:
            unit, number = "percent", match.group("percent")
        else:
            unit, number = match.group("currency"), match.group("amount")
        amount = _decimal(number)
        if unit != fact["unit"] or amount is None or not _matches(amount, [value]):
            violations.append(
                Violation(
                    "figure_not_matching_cited_fact",
                    f"{match.group(0)} does not match {fact['fact_id']} ({fact['unit']} {value})",
                )
            )

    # Citations, dates and identifiers contain digits that are not amounts.
    body = _IDENTIFIER.sub(" ", _MONTH_YEAR.sub(" ", _DATE.sub(" ", _BRACKETED.sub(" ", text))))
    # So do numeric ids the tools returned, such as a 12-digit AWS account id in a
    # fact's dimensions. Only ids present in the evidence are removed; any other
    # long number is still checked as an amount.
    known_ids = _numeric_ids(facts)
    if known_ids:
        body = re.sub(
            r"(?<![\d.,])(?:" + "|".join(map(re.escape, sorted(known_ids))) + r")(?!\d|[.,]\d)",
            " ",
            body,
        )
    remainder = body
    for match in _MONEY.finditer(body):
        currency = match.group("c1") or match.group("c2")
        number = match.group("n1") or match.group("n2")
        if currency not in _CURRENCIES:
            continue
        remainder = remainder.replace(match.group(0), " ", 1)
        amount = _decimal(number)
        if amount is None or not _matches(amount, money_by_currency.get(currency, [])):
            violations.append(Violation("amount_not_in_evidence", f"{currency} {number}"))
    for match in _PERCENT.finditer(body):
        remainder = remainder.replace(match.group(0), " ", 1)
        amount = _decimal(match.group(1))
        if amount is None or not any(
            abs(amount - value) <= Decimal("0.5") or abs(amount - abs(value)) <= Decimal("0.5")
            for value in percents
        ):
            violations.append(Violation("percent_not_in_evidence", match.group(0)))
    for match in _LARGE_NUMBER.finditer(remainder):
        violations.append(Violation("amount_without_currency", match.group(0)))

    lowered = text.lower()
    if cost_basis and not any(word in lowered for word in BASIS_WORDING.get(cost_basis, ())):
        violations.append(Violation("basis_not_stated", cost_basis))
    written_out = {_period_of(match) for match in _MONTH_YEAR.finditer(text)}
    for period in periods:
        if period not in text and period not in written_out:
            violations.append(Violation("period_not_stated", period))

    for comparison in evidence.get("basis_comparison", []):
        currency = comparison["currency"]
        for basis in ("billed_cost", "effective_cost"):
            amount = Decimal(str(comparison[basis]))
            worded = any(word in lowered for word in BASIS_WORDING[basis])
            quoted = any(
                (match.group("c1") or match.group("c2")) == currency
                and _decimal(match.group("n1") or match.group("n2")) == amount
                for match in _MONEY.finditer(body)
            )
            if not (worded and quoted):
                violations.append(Violation("second_basis_missing", f"{basis} {currency}"))

    for split in evidence.get("decomposition", []):
        if not split["one_off_dominant"]:
            continue
        if not (_CREDIT.search(text) and _ONE_OFF.search(text)):
            violations.append(Violation("one_off_not_mentioned", split["currency"]))
        if Decimal(str(split["usage_change"])) == 0 and _USAGE_MOVED.search(text):
            violations.append(Violation("change_attributed_to_usage", split["currency"]))

    # A credit or adjustment billed for an earlier month: the reader must learn which
    # month it belongs to, or a late re-rating reads as this month's spending.
    for item in evidence.get("one_off_items", []):
        original, booked = item.get("original_billing_period"), item.get("booked_in")
        if original and original != booked and not _mentions_period(text, original):
            violations.append(
                Violation(
                    "original_period_not_mentioned",
                    f"The {item['charge_category']} booked in {booked} is for {original}",
                )
            )
    # Asked about a closed month that later got a credit or adjustment: the month is
    # reported as closed, and the answer says where the later line went.
    for fact in facts:
        booked = (fact.get("dimensions") or {}).get("booked_in")
        if booked and booked != fact.get("period"):
            if not (_mentions_period(text, booked) and _CREDIT.search(text)):
                violations.append(
                    Violation(
                        "later_adjustment_not_mentioned",
                        f"A {fact['dimensions'].get('charge_category')} for {fact['period']} "
                        f"was billed in {booked}",
                    )
                )

    return ValidationReport(tuple(violations))


def _mentions_period(text: str, period: str) -> bool:
    """'2026-02' written as 2026-02, February 2026 or Feb 2026."""
    return period in text or any(
        _period_of(match) == period for match in _MONTH_YEAR.finditer(text)
    )


def facts_table(evidence: dict[str, Any]) -> str:
    """A plain listing of the facts, used when no written answer passes the checks."""
    lines = ["I could not produce a checked explanation, so here are the figures as returned:"]
    for fact in evidence.get("facts", []):
        where = ", ".join(fact.get("dimensions", {}).values())
        label = fact["name"] + (f" ({where})" if where else "")
        period = f" in {fact['period']}" if fact.get("period") else ""
        if fact["unit"] == "percent":
            amount = f"{Decimal(str(fact['value'])):,.2f}%"
        else:
            amount = f"{fact['unit']} {Decimal(str(fact['value'])):,.2f}"
        lines.append(f"- {label}{period}: {amount} [{fact['fact_id']}]")
    return "\n".join(lines)
