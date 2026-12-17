"""Golden-set metadata, the frozen holdout split and the pass->fail baseline gate."""

from collections import Counter, defaultdict

import pytest

from finops_agent.evals.baseline import compare, outcomes
from finops_agent.evals.cases import (
    change_matrix_cases,
    matrix_cases,
    retrieval_cases,
    seed_cases,
)
from finops_agent.evals.reference import Reference
from finops_agent.evals.splits import (
    HOLDOUT_GOLDEN,
    HOLDOUT_RETRIEVAL,
    ORIGINS,
    SOURCES,
    draw_holdout,
)


@pytest.fixture(scope="module")
def golden(gold_path):
    reference = Reference(gold_path)
    try:
        return seed_cases() + matrix_cases(reference) + change_matrix_cases(reference)
    finally:
        reference.close()


def test_every_question_has_valid_metadata(golden):
    for case in golden:
        assert case.source in SOURCES, case.case_id
        assert case.origin in ORIGINS, case.case_id
        assert case.split in ("dev", "holdout"), case.case_id
        assert case.created_by and case.version
    for case in retrieval_cases():
        assert case.question_source in SOURCES and case.origin in ORIGINS
        assert case.split in ("dev", "holdout")


def test_case_ids_are_unique(golden):
    assert not [k for k, n in Counter(c.case_id for c in golden).items() if n > 1]
    assert not [k for k, n in Counter(c.case_id for c in retrieval_cases()).items() if n > 1]


def test_every_frozen_holdout_id_still_exists(golden):
    assert HOLDOUT_GOLDEN <= {case.case_id for case in golden}
    assert HOLDOUT_RETRIEVAL <= {case.case_id for case in retrieval_cases()}


def test_the_split_on_each_question_matches_the_frozen_list(golden):
    for case in golden:
        assert (case.split == "holdout") == (case.case_id in HOLDOUT_GOLDEN)
    for case in retrieval_cases():
        assert (case.split == "holdout") == (case.case_id in HOLDOUT_RETRIEVAL)


def test_the_holdout_is_about_a_fifth_of_each_large_group(golden):
    groups = defaultdict(list)
    for case in golden:
        groups[case.category].append(case)
    for name, cases in groups.items():
        if len(cases) >= 10:
            share = sum(1 for case in cases if case.split == "holdout") / len(cases)
            assert 0.1 <= share <= 0.3, (name, share)


def test_drawing_the_holdout_is_reproducible():
    items = [(f"g{i % 3}", f"id-{i}") for i in range(30)]
    first = draw_holdout(items, lambda item: item[0], lambda item: item[1])
    again = draw_holdout(reversed(items), lambda item: item[0], lambda item: item[1])
    assert first == again and len(first) == 6


def test_stories_from_the_project_notes_are_marked_as_such(golden):
    by_id = {case.case_id: case for case in golden}
    assert by_id["story-credit"].origin == "docs"
    assert by_id["out-of-scope"].origin == "rebuild"
    assert {case.source for case in golden} >= {"seed_handwritten", "matrix_generated"}


# ------------------------------------------------------------------ baseline


def _report(golden=(), security=(), retrieval=()):
    return {
        "versions": {"bundle_id": "b-test"},
        "golden": {"cases": [{"case_id": c, "passed": ok} for c, ok in golden]},
        "security": {"cases": [{"case_id": c, "passed": ok} for c, ok in security]},
        "retrieval": {
            "cases": [{"case_id": c, "rrf_rerank": {"recall_at_5": r}} for c, r in retrieval]
        },
    }


def test_a_question_that_passed_before_and_fails_now_is_a_regression():
    before = {"outcomes": outcomes(_report([("a", True), ("b", False)], [("s1", True)]))}
    now = _report([("a", False), ("b", True), ("c", True)], [("s1", True)])
    result = compare(now, before)
    assert result["regressions"] == ["golden:a"]
    assert result["fixed"] == ["golden:b"]
    assert result["new"] == ["golden:c"]


def test_an_unreviewed_question_that_breaks_is_reported_but_does_not_block():
    report = _report([("v-1", True)])
    report["golden"]["cases"][0]["reviewed"] = False
    before = {"outcomes": outcomes(report)}
    assert list(before["outcomes"]) == ["unreviewed:v-1"]
    report["golden"]["cases"][0]["passed"] = False
    result = compare(report, before)
    assert result["regressions"] == [] and result["unreviewed_regressions"] == ["unreviewed:v-1"]


def test_variants_are_unreviewed_and_have_valid_metadata():
    from finops_agent.evals.variant_cases import REVIEWED_BY, variant_cases

    variants = variant_cases()
    assert len(variants) >= 40
    assert {case.source for case in variants} == {"variant_generated"}
    assert all(case.created_by == "claude-generated" for case in variants)
    assert all(case.reviewed == (case.case_id in REVIEWED_BY) for case in variants)
    assert all(case.split in ("dev", "holdout") and case.origin in ORIGINS for case in variants)
    holdout = sum(1 for case in variants if case.split == "holdout")
    assert 0.1 <= holdout / len(variants) <= 0.3


def test_a_question_not_run_this_time_is_not_a_regression():
    before = {"outcomes": outcomes(_report([("a", True), ("m-1", True)]))}
    result = compare(_report([("a", True)]), before)
    assert result["regressions"] == [] and result["not_run"] == ["golden:m-1"]


def test_a_retrieval_question_passes_only_when_every_label_is_in_the_top_five():
    report = _report(retrieval=[("r1", 1.0), ("r2", 0.5)])
    assert outcomes(report) == {"retrieval:r1": True, "retrieval:r2": False}
    before = {"outcomes": outcomes(_report(retrieval=[("r1", 1.0)]))}
    assert compare(_report(retrieval=[("r1", 0.5)]), before)["regressions"] == ["retrieval:r1"]
