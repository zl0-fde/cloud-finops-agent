"""Retrieval metrics and judge-calibration metrics."""

from __future__ import annotations

from collections.abc import Sequence


def recall_at_k(found: Sequence[str], relevant: Sequence[str], k: int = 5) -> float:
    """Share of the relevant items that appear in the first ``k`` results."""
    if not relevant:
        return 0.0
    top = set(found[:k])
    return sum(1 for item in set(relevant) if item in top) / len(set(relevant))


def reciprocal_rank(found: Sequence[str], relevant: Sequence[str]) -> float:
    """1 / rank of the first relevant result; 0 when none is found."""
    wanted = set(relevant)
    for rank, item in enumerate(found, start=1):
        if item in wanted:
            return 1.0 / rank
    return 0.0


def agreement(first: Sequence[str], second: Sequence[str]) -> float:
    """Share of items two raters labelled the same."""
    if len(first) != len(second) or not first:
        raise ValueError("Label lists must be non-empty and of equal length")
    return sum(1 for a, b in zip(first, second, strict=True) if a == b) / len(first)


def weighted_kappa(first: Sequence[str], second: Sequence[str], categories: Sequence[str]) -> float:
    """Cohen's kappa with quadratic weights for ordered categories.

    1 is perfect agreement, 0 is what chance would give. Disagreeing by two
    steps (fail vs pass) costs more than by one (fail vs partial).
    """
    if len(first) != len(second) or not first:
        raise ValueError("Label lists must be non-empty and of equal length")
    index = {category: position for position, category in enumerate(categories)}
    size, total = len(categories), len(first)
    observed = [[0.0] * size for _ in range(size)]
    for a, b in zip(first, second, strict=True):
        observed[index[a]][index[b]] += 1
    rows = [sum(row) for row in observed]
    columns = [sum(observed[i][j] for i in range(size)) for j in range(size)]
    denominator = (size - 1) ** 2 or 1
    weight = [[(i - j) ** 2 / denominator for j in range(size)] for i in range(size)]
    seen = sum(weight[i][j] * observed[i][j] for i in range(size) for j in range(size))
    chance = sum(
        weight[i][j] * rows[i] * columns[j] / total for i in range(size) for j in range(size)
    )
    return 1.0 if chance == 0 else 1.0 - seen / chance


def miss_rate(human: Sequence[str], judge: Sequence[str], failing: str = "fail") -> float:
    """Among answers a human failed, the share the judge let through.

    This is the error that matters most for a release gate: a bad answer the
    automatic judge calls fine.
    """
    failed = [(h, j) for h, j in zip(human, judge, strict=True) if h == failing]
    if not failed:
        return 0.0
    return sum(1 for _, j in failed if j != failing) / len(failed)
