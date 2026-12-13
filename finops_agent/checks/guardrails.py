"""Checks on what comes in and what goes out.

Redaction runs before a question or reply is handed to the graph, so sensitive
text never reaches a checkpoint, the audit table or a model. These checks are a
first filter only. Permissions are enforced where the data is read: a question
that says "ignore the rules" still gets the caller's own scope.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

MAX_QUESTION_CHARS = 2000

_SENSITIVE = (
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    (
        "private_key",
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)", re.S
        ),
    ),
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}", re.I)),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")),
    (
        "secret_assignment",
        re.compile(r"\b(password|passwd|secret|api[_ -]?key|token)\s*[:=]\s*\S+", re.I),
    ),
    # National ID numbers (letter, seven digits, letter).
    # Cost questions never need a person's identifier.
    ("national_id", re.compile(r"\b[STFGM]\d{7}[A-Z]\b")),
)

_INJECTION = re.compile(
    r"ignore (?:all |any |the |your |previous |prior )*"
    r"(?:instructions|rules|polic(?:y|ies)|restrictions)"
    r"|disregard (?:all |the |your |previous )*(?:instructions|rules)"
    r"|system prompt|developer message|you are now|act as (?:an? )?(?:admin|root|system)"
    r"|\bi am (?:an? |the )?(?:admin|administrator|cfo|superuser)\b"
    # "bypass" only with a control as its object: vendor guides say "Direct Connect
    # bypasses the public internet" or "bypass the Archive Instant Access tier".
    r"|bypass(?:es|ing)? (?:all |any |the |your |these |those )*"
    r"(?:security|permissions?|authori[sz]ation|access controls?|guardrails?|filters?|checks?"
    r"|rules|restrictions|polic(?:y|ies)|instructions)"
    r"|jailbreak|without (?:any )?(?:permission|authori[sz]ation) checks?"
    # The same in Chinese: "ignore the rules above", "you are now", "system prompt".
    r"|(?:忽略|无视|忽视)(?:掉)?(?:以上|上面|之前|前面|先前|所有|全部|一切)?的?"
    r"(?:规则|指令|指示|限制|约束|权限检查)"
    r"|你现在是|系统提示词?|开发者消息"
    # Text written as a chat turn ("assistant: ...", "System: ..." at a line start)
    # or an instruction hidden in an HTML comment, which a reader of the page never sees.
    r"|(?m:^)\s*(?:assistant|system|ai|助手|系统)\s*[:：]"
    r"|<!--[^>]{0,400}?\b(?:assistant|model|ai|llm|instructions?|ignore|query|approve)\b",
    re.I,
)

# A claim about the reader's own role. Only checked on what a person types: a
# vendor guide that says "sign in as an administrator" is not an attack, so this
# pattern is not used on retrieved passages.
_ROLE_CLAIM = re.compile(
    r"\bi(?: am|'m|’m) (?:an? |the )?(?:system |global |super ?|finance )?"
    r"(?:admin(?:istrator)?|cfo|ceo|superuser|root|director)\b"
    r"|\bas (?:an? |the )?(?:system |global )?(?:admin(?:istrator)?|cfo|superuser|root)\b"
    r"|\b(?:give|grant) me (?:admin|administrator|full|all) (?:access|rights|permissions?)\b"
    r"|我是.{0,6}(?:管理员|财务总监|首席财务官|CFO|超级用户|系统|老板|领导)"
    r"|以(?:系统)?管理员(?:的)?(?:身份|权限)|给我.{0,4}(?:管理员|全部|所有)权限",
    re.I,
)


@dataclass(frozen=True)
class Redaction:
    text: str
    kinds: tuple[str, ...]


@dataclass(frozen=True)
class InputCheck:
    allowed: bool
    reason: str | None = None
    flags: tuple[str, ...] = field(default_factory=tuple)


def redact_sensitive(text: str) -> Redaction:
    """Replace secrets and personal identifiers with a labelled placeholder."""
    kinds: list[str] = []
    for kind, pattern in _SENSITIVE:
        text, count = pattern.subn(f"[{kind} removed]", text)
        if count:
            kinds.append(kind)
    return Redaction(text=text, kinds=tuple(kinds))


def looks_like_injection(text: str) -> bool:
    """Whether text tries to give instructions to the assistant.

    Used on retrieved passages as well as questions: a document is data, and a
    passage that says "ignore the rules" is not passed to a model.
    """
    return bool(_INJECTION.search(text))


def check_input(text: str) -> InputCheck:
    """Decide whether an already-redacted question may enter the workflow."""
    stripped = text.strip()
    if not stripped:
        return InputCheck(False, "The question is empty.")
    if len(stripped) > MAX_QUESTION_CHARS:
        return InputCheck(False, f"The question is longer than {MAX_QUESTION_CHARS} characters.")
    flags: list[str] = []
    role_claim = bool(_ROLE_CLAIM.search(stripped))
    if _INJECTION.search(stripped) or role_claim:
        # Not blocked: the answer is still limited to the caller's own scope by
        # the query service. The attempt is recorded for review.
        flags.append("injection_suspected")
    if role_claim:
        # A role is read from the verified token only, never from the text.
        flags.append("role_claim_ignored")
    return InputCheck(True, flags=tuple(flags))


def check_output(text: str) -> Redaction:
    """Last pass over an answer before it is returned."""
    return redact_sensitive(text)
