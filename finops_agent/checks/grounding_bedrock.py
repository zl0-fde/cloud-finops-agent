"""Sentence grounding scores from Bedrock Guardrails (contextual grounding check).

For comparison with ``LocalGroundingScorer``: the same sentences, scored by the
managed check, called on its own through ``ApplyGuardrail`` (no model call is
wrapped). Each sentence is sent as ``guard_content`` with the evidence as
``grounding_source`` and the question as ``query``; the grounding score of the
response is the sentence's score.

Needs a guardrail with a contextual grounding policy (create it once in the
account; its id and version are passed in) and ``bedrock:ApplyGuardrail``.
Billed per text unit; see the plan for the cost of a calibration run. Not used
in tests or in the release gate, which must run offline.
"""

from __future__ import annotations

from typing import Any

# The check limits the grounding source; longer evidence is cut, and the record
# says so.
MAX_SOURCE_CHARS = 100_000


class BedrockGroundingScorer:
    scorer_id = "bedrock-guardrails-contextual-grounding"

    def __init__(
        self,
        guardrail_id: str,
        guardrail_version: str,
        *,
        client: Any = None,
        region_name: str = "us-west-2",
    ) -> None:
        if client is None:
            import boto3

            client = boto3.client("bedrock-runtime", region_name=region_name)
        self._client = client
        self._guardrail_id = guardrail_id
        self._guardrail_version = guardrail_version
        self.truncated = False

    def score(self, sentences: list[str], context: Any, query: str = "") -> list[float]:
        text = str(context)
        source = text[:MAX_SOURCE_CHARS]
        self.truncated = len(text) > MAX_SOURCE_CHARS
        return [self._score_one(sentence, source, query) for sentence in sentences]

    def _score_one(self, sentence: str, source: str, query: str) -> float:
        content = [{"text": {"text": source, "qualifiers": ["grounding_source"]}}]
        if query:
            content.append({"text": {"text": query, "qualifiers": ["query"]}})
        content.append({"text": {"text": sentence, "qualifiers": ["guard_content"]}})
        response = self._client.apply_guardrail(
            guardrailIdentifier=self._guardrail_id,
            guardrailVersion=self._guardrail_version,
            source="OUTPUT",
            content=content,
        )
        return grounding_score(response)


def grounding_score(response: dict[str, Any]) -> float:
    """The GROUNDING filter score in an ApplyGuardrail response (0 if absent)."""
    for assessment in response.get("assessments", []):
        policy = assessment.get("contextualGroundingPolicy") or {}
        for item in policy.get("filters", []):
            if item.get("type") == "GROUNDING":
                return float(item.get("score", 0.0))
    return 0.0
