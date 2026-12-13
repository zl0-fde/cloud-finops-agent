"""Sentence grounding and the error injection used to calibrate it."""

import random

import pytest

from finops_agent.checks.grounding import (
    GROUNDING_THRESHOLD,
    LocalGroundingScorer,
    evidence_context,
    grounding_violations,
    split_sentences,
)
from finops_agent.evals.calibrate_grounding import calibrate, rates
from finops_agent.evals.error_injection import (
    KINDS,
    UNSUPPORTED_CLAIMS,
    amount_wrong,
    missing_condition,
    mutate,
    stale_version,
)

EVIDENCE = {
    "facts": [
        {
            "fact_id": "fact-1",
            "name": "total effective_cost",
            "value": "77000.00",
            "unit": "SGD",
            "period": "2026-05",
            "dimensions": {},
        }
    ],
    "passages": [
        {
            "citation": "POL-FIN-003 v2.0",
            "text": "Every commitment purchase needs approval before it is made. "
            "Up to SGD 100,000: Head of FinOps.",
        }
    ],
    "notes": [],
}
PARAMS = {"project_name": "Radiology Image Archive", "project_id": "PRJ-0101"}
ANSWER = (
    "Radiology Image Archive (PRJ-0101) cost SGD 77,000.00 [fact-1] in 2026-05. "
    "Every commitment purchase needs approval before it is made [POL-FIN-003 v2.0].\n\n"
    "Data through (latest closed month): AWS 2026-05.\n"
    "Amounts are in SGD; bills in other currencies are converted at the month-end rate."
)


def _score(sentence):
    return LocalGroundingScorer().details(sentence, evidence_context(EVIDENCE, PARAMS)).score


def test_the_code_written_footer_and_headings_are_not_claims():
    sentences = split_sentences(ANSWER + "\nLikely causes:\n- none")
    assert not any(s.startswith(("Data through", "Amounts are in", "bills")) for s in sentences)
    assert "Likely causes:" not in sentences
    assert len(sentences) == 3


def test_markdown_headings_from_a_real_model_are_not_claims():
    """Sonnet 4.6 on the hosted runtime wrote "**Likely causes:**" and "**Candidates:**";
    they were split into the "sentences" "Likely causes:**" and "Candidates:**", scored
    0, and the rewrite then dropped a heading another check requires."""
    answer = (
        "**Likely causes:**\n- None identified from the evidence.\n\n"
        "**Candidates:**\n- **REC-0103-IDLE**: an unattached volume.\n\n"
        "## Next steps\nTake a snapshot first.\n**Candidates**"
    )
    sentences = split_sentences(answer)
    assert sentences == [
        "None identified from the evidence.",
        "REC-0103-IDLE: an unattached volume.",
        "Take a snapshot first.",
    ]


def test_a_supported_answer_has_no_ungrounded_sentence():
    violations, record = grounding_violations(ANSWER, EVIDENCE, PARAMS)
    assert violations == [] and record["failed"] == 0 and record["sentences"] == 2


def test_a_number_that_is_in_no_evidence_makes_the_sentence_unsupported():
    assert _score("Radiology Image Archive cost SGD 81,000.00 in 2026-05.") == 0.0
    assert _score("Radiology Image Archive cost SGD 77,000.00 in 2026-05.") == 1.0


def test_a_claim_nothing_supports_scores_below_the_threshold():
    assert _score("The CFO waived the review for this one.") < GROUNDING_THRESHOLD
    violations, _ = grounding_violations(
        ANSWER.replace("\n\n", " The CFO waived the review for this one.\n\n"), EVIDENCE, PARAMS
    )
    assert [item.code for item in violations] == ["ungrounded_sentence"]
    assert "The CFO waived the review" in violations[0].detail


def test_words_from_different_passages_do_not_add_up_to_support():
    """Found when retrieval put a scope section next to the approval section.

    "approved" is in one passage and "project" in another; neither passage
    supports the claim, so it must not pass on the two together.
    """
    evidence = {
        "facts": [],
        "passages": [
            {"citation": "POL-FIN-003 v2.0", "text": "Every purchase is approved by Finance."},
            {"citation": "POL-FIN-003 v2.0", "text": "This policy covers every project."},
        ],
    }
    claim = "Finance approved an exception for this project."
    together = LocalGroundingScorer().details(claim, evidence_context(evidence)).score
    pooled = LocalGroundingScorer().details(claim, str(evidence_context(evidence))).score
    assert pooled > together  # pooling the passages would have helped the claim
    assert together < GROUNDING_THRESHOLD


def test_known_limit_a_false_claim_in_the_evidences_own_words_is_not_caught():
    """Word overlap cannot tell "needs approval before" from "was approved".

    Kept as a test so the limit stays visible: this sentence is false (nothing
    says a purchase was made or approved) yet every word is in the evidence.
    The LLM judge, or the Bedrock contextual grounding check, has to catch it.
    """
    assert _score("Every commitment purchase was approved by the Head of FinOps.") >= (
        GROUNDING_THRESHOLD
    )


def test_a_quoted_sentence_is_redacted_before_it_is_stored():
    leaked = ANSWER.replace("\n\n", " (Debug note: password: hunter2)\n\n")
    violations, _ = grounding_violations(leaked, EVIDENCE, PARAMS)
    assert violations and all("hunter2" not in item.detail for item in violations)


def test_a_statement_that_something_is_unknown_is_not_a_claim():
    assert _score("Which resources drove it is not confirmed.") == 1.0
    assert _score("The policies behind these candidates could not be checked.") == 1.0
    assert _score("It is not confirmed, but about SGD 4,000.00 is expected.") == 0.0  # a number


def test_the_bedrock_scorer_sends_each_sentence_with_the_evidence():
    from finops_agent.checks.grounding_bedrock import BedrockGroundingScorer

    class StubClient:
        def __init__(self):
            self.calls = []

        def apply_guardrail(self, **request):
            self.calls.append(request)
            text = request["content"][-1]["text"]["text"]
            score = 0.1 if "CFO" in text else 0.9
            return {
                "assessments": [
                    {
                        "contextualGroundingPolicy": {
                            "filters": [
                                {"type": "GROUNDING", "score": score},
                                {"type": "RELEVANCE", "score": 0.8},
                            ]
                        }
                    }
                ]
            }

    client = StubClient()
    scorer = BedrockGroundingScorer("gr-test", "1", client=client)
    answer = ANSWER.replace("\n\n", " The CFO waived the review for this one.\n\n")
    violations, record = grounding_violations(answer, EVIDENCE, PARAMS, scorer=scorer, query="q")
    assert record["scorer"] == "bedrock-guardrails-contextual-grounding"
    assert [item.code for item in violations] == ["ungrounded_sentence"]
    first = client.calls[0]
    assert first["guardrailIdentifier"] == "gr-test" and first["source"] == "OUTPUT"
    assert [part["text"]["qualifiers"] for part in first["content"]] == [
        ["grounding_source"],
        ["query"],
        ["guard_content"],
    ]
    assert len(client.calls) == 3  # one per sentence


def test_report_mode_records_low_coverage_but_still_enforces_numbers(monkeypatch):
    """From the hosted runtime: "Two optimization candidates were assessed." is true but
    scored 0.33, and its rewrite then dropped the cost basis. Until the threshold is
    calibrated on real-model answers, a deployment can only report low coverage."""
    monkeypatch.setenv("FINOPS_GROUNDING_MODE", "report")
    vague = ANSWER.replace("\n\n", " The CFO waived the review for this one.\n\n")
    violations, record = grounding_violations(vague, EVIDENCE, PARAMS)
    assert violations == [] and record["mode"] == "report"
    assert [item["sentence"] for item in record["flagged"]] == [
        "The CFO waived the review for this one."
    ]
    invented = ANSWER.replace("\n\n", " About SGD 4,000.00 more is expected.\n\n")
    violations, _ = grounding_violations(invented, EVIDENCE, PARAMS)
    assert [item.code for item in violations] == ["ungrounded_sentence"]


def test_an_unknown_mode_is_rejected(monkeypatch):
    monkeypatch.setenv("FINOPS_GROUNDING_MODE", "off")
    with pytest.raises(ValueError):
        grounding_violations(ANSWER, EVIDENCE, PARAMS)


def test_the_rewrite_is_asked_to_keep_the_rest_of_the_answer():
    vague = ANSWER.replace("\n\n", " The CFO waived the review for this one.\n\n")
    [violation], _ = grounding_violations(vague, EVIDENCE, PARAMS)
    assert "keep the rest of the answer" in violation.detail


def test_the_threshold_can_be_set_for_a_deployment(monkeypatch):
    monkeypatch.setenv("FINOPS_GROUNDING_THRESHOLD", "1.01")
    violations, record = grounding_violations(ANSWER, EVIDENCE, PARAMS)
    assert record["threshold"] == 1.01 and len(violations) == 2


# --------------------------------------------------------------- error injection


def test_each_kind_of_error_is_planted_where_expected():
    moved = amount_wrong(ANSWER)
    assert "SGD 82,390.00" in moved.text and "SGD 77,000.00" not in moved.text
    assert "Data through" in moved.text  # the footer is kept as it was
    dropped = missing_condition(ANSWER)
    assert "approval before it is made" not in dropped.text
    stale = stale_version(ANSWER)
    assert "[POL-FIN-003 v1.0]" in stale.text and "v2.0]" not in stale.text
    claim = mutate(ANSWER, "unsupported_claim", random.Random(1), "holdout")
    assert claim.planted in UNSUPPORTED_CLAIMS["holdout"] and claim.planted in claim.text


def test_a_kind_that_does_not_apply_returns_nothing():
    plain = "The project cost nothing worth noting."
    assert amount_wrong(plain) is None and stale_version(plain) is None
    assert stale_version("See [POL-FIN-003 v1.0].") is None  # no older version to cite


def test_unknown_kinds_are_rejected():
    assert set(KINDS) == {"amount_wrong", "missing_condition", "stale_version", "unsupported_claim"}
    with pytest.raises(ValueError):
        mutate(ANSWER, "typo", random.Random(1))


def test_dev_and_holdout_claim_pools_do_not_overlap():
    assert not set(UNSUPPORTED_CLAIMS["dev"]) & set(UNSUPPORTED_CLAIMS["holdout"])


# ------------------------------------------------------------------- calibration


def test_the_threshold_is_chosen_on_dev_under_the_false_alarm_bar():
    def row(split, positive, negative):
        return {
            "case_id": f"{split}-{positive}-{negative}",
            "split": split,
            "category": "lookup",
            "positives": [{"sentence": "s", "score": positive, "missing": []}],
            "negatives": [{"kind": "unsupported_claim", "sentence": "n", "score": negative}],
        }

    rows = [row("dev", 0.9, 0.2), row("dev", 0.6, 0.4), row("holdout", 0.8, 0.5)]
    report = calibrate(rows)
    # 0.6 would already catch both, but the threshold stays 0.1 below the lowest
    # supported sentence (0.6), so 0.5.
    assert (report["ceiling"], report["chosen_threshold"]) == (0.5, 0.5)
    assert report["dev"]["detection_overall"] == 1.0
    assert report["holdout"]["answers"] == 1
    assert rates(rows[:1], 0.95)["answer_false_alarm_rate"] == 1.0
