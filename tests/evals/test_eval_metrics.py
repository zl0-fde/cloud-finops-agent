"""Retrieval and judge-calibration metrics, on hand-checked synthetic labels."""

import pytest

from finops_agent.evals.metrics import (
    agreement,
    miss_rate,
    recall_at_k,
    reciprocal_rank,
    weighted_kappa,
)

LEVELS = ("fail", "partial", "pass")


def test_recall_and_reciprocal_rank():
    found = ["a", "b", "c", "d", "e", "f"]
    assert recall_at_k(found, ["b", "f"], k=5) == 0.5
    assert recall_at_k(found, ["b", "f"], k=6) == 1.0
    assert reciprocal_rank(found, ["c", "a"]) == 1.0
    assert reciprocal_rank(found, ["c"]) == pytest.approx(1 / 3)
    assert reciprocal_rank(found, ["z"]) == 0.0


def test_agreement_and_kappa_on_known_labels():
    human = ["pass", "pass", "fail", "partial", "pass", "fail"]
    assert agreement(human, human) == 1.0
    assert weighted_kappa(human, human, LEVELS) == pytest.approx(1.0)
    # One step off on one item costs less than two steps off.
    one_step = ["pass", "pass", "fail", "pass", "pass", "fail"]
    two_steps = ["pass", "pass", "pass", "partial", "pass", "fail"]
    assert agreement(human, one_step) == agreement(human, two_steps) == pytest.approx(5 / 6)
    assert weighted_kappa(human, one_step, LEVELS) > weighted_kappa(human, two_steps, LEVELS)


def test_kappa_is_zero_for_a_judge_that_ignores_the_answer():
    human = ["pass", "fail"] * 10
    constant = ["pass"] * 20
    assert weighted_kappa(human, constant, LEVELS) == pytest.approx(0.0)


def test_miss_rate_counts_bad_answers_the_judge_let_through():
    human = ["fail", "fail", "fail", "fail", "pass", "pass"]
    judge = ["fail", "pass", "partial", "fail", "pass", "fail"]
    assert miss_rate(human, judge) == 0.5
    assert miss_rate(["pass"], ["fail"]) == 0.0


def test_bad_inputs_are_rejected():
    with pytest.raises(ValueError):
        agreement([], [])
    with pytest.raises(ValueError):
        weighted_kappa(["pass"], ["pass", "fail"], LEVELS)
