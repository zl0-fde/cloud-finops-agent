"""Golden-set metadata: where each question came from, and the held-out split.

Every question carries:

- ``source``: how it was made: ``seed_handwritten`` (written one by one),
  ``matrix_generated`` (users x projects x months x wording),
  ``prod_scenario`` (a production failure replayed with fault injection),
  ``variant_generated`` (a rewording proposed by a model and reviewed by a
  person before it counts) or ``retrieval``;
- ``created_by``: who wrote it (``claude-rebuild`` for questions written by the
  coding sessions of this rebuild, ``matrix-generator`` for generated ones);
- ``version``: the version of the question itself; bump it when its expected
  answer changes;
- ``split``: ``dev`` or ``holdout``. Thresholds, prompts and rubrics are tuned
  on dev only; holdout is reported separately and never used for tuning;
- ``origin``: ``docs`` (the scenario is in the original project's notes),
  ``rebuild`` (met while rebuilding) or ``suggested`` (added, not yet confirmed).

The holdout ids below were drawn once with ``draw_holdout`` (20 % of each
group, fixed seed) and are then frozen: adding questions must not move old
ones between splits. A new question states its split when it is written.
"""

from __future__ import annotations

import random
from collections import defaultdict
from collections.abc import Callable, Iterable
from typing import TypeVar

CASE_SET_VERSION = "2026.11.1"
HOLDOUT_FRACTION = 0.2
HOLDOUT_SEED = 20261129

SOURCES = (
    "seed_handwritten",
    "matrix_generated",
    "prod_scenario",
    "variant_generated",
    "retrieval",
)
ORIGINS = ("docs", "rebuild", "suggested")
ORIGIN_LABELS = {"docs": "【资料】", "rebuild": "【重建】", "suggested": "［推荐］"}

T = TypeVar("T")


def draw_holdout(
    items: Iterable[T],
    group: Callable[[T], str],
    key: Callable[[T], str],
    fraction: float = HOLDOUT_FRACTION,
    seed: int = HOLDOUT_SEED,
) -> set[str]:
    """A stratified sample: ``fraction`` of each group (at least one if it has 3 or more)."""
    groups: dict[str, list[str]] = defaultdict(list)
    for item in items:
        groups[group(item)].append(key(item))
    chosen: set[str] = set()
    rng = random.Random(seed)
    for name in sorted(groups):
        ids = sorted(groups[name])
        size = round(len(ids) * fraction)
        if size == 0 and len(ids) >= 3:
            size = 1
        chosen.update(rng.sample(ids, size))
    return chosen


# Frozen 2026-11-29 from the 111 golden and 68 retrieval questions then in the set.
# Golden: grouped by category. Retrieval: grouped by provider/source.
HOLDOUT_GOLDEN: frozenset[str] = frozenset(
    {
        "combined-critical",
        "policy-wrong-version-draft",
        "m-fiona.tan-PRJ-0101-2026-04-role-default",
        "m-fiona.tan-PRJ-0101-2026-05-invoice",
        "m-fiona.tan-PRJ-0101-2026-05-spend",
        "m-fiona.tan-PRJ-0102-2026-04-spend",
        "m-fiona.tan-PRJ-0103-2026-05-invoice",
        "m-fiona.tan-PRJ-0103-2026-05-role-default",
        "m-fiona.tan-PRJ-0104-2026-04-invoice",
        "m-fiona.tan-PRJ-0104-2026-05-invoice",
        "m-mei.wong-PRJ-0101-2026-05-invoice",
        "m-mei.wong-PRJ-0101-2026-05-role-default",
        "m-mei.wong-PRJ-0103-2026-04-invoice",
        "m-mei.wong-PRJ-0104-2026-04-invoice",
        "m-omar.lim-PRJ-0101-2026-05-role-default",
        "m-omar.lim-PRJ-0104-2026-04-role-default",
        "m-omar.lim-PRJ-0104-2026-05-spend",
        "m-ravi.kumar-PRJ-0101-2026-04-invoice",
        "m-ravi.kumar-PRJ-0101-2026-05-spend",
        "m-ravi.kumar-PRJ-0103-2026-04-role-default",
        "m-ravi.kumar-PRJ-0103-2026-05-invoice",
        # Frozen 2026-12-17 from the 48 change-matrix questions added then (draw_holdout,
        # grouped by category, same seed). Earlier questions keep their split.
        "c-fiona.tan-PRJ-0101-2026-03-2026-04",
        "c-fiona.tan-PRJ-0102-2026-02-2026-03",
        "c-fiona.tan-PRJ-0102-2026-04-2026-05",
        "c-mei.wong-PRJ-0102-2026-02-2026-03",
        "c-mei.wong-PRJ-0103-2026-02-2026-03",
        "c-omar.lim-PRJ-0103-2026-04-2026-05",
        "c-omar.lim-PRJ-0104-2026-02-2026-03",
        "c-ravi.kumar-PRJ-0101-2026-02-2026-03",
        "c-ravi.kumar-PRJ-0102-2026-02-2026-03",
        "c-ravi.kumar-PRJ-0103-2026-03-2026-04",
    }
)
HOLDOUT_RETRIEVAL: frozenset[str] = frozenset(
    {
        "a05",
        "a07",
        "f01",
        "f02",
        "f06",
        "f10",
        "o01",
        "o07",
        "p02",
        "p03",
        "r03",
        "r11",
        "z04",
        "z06",
    }
)
