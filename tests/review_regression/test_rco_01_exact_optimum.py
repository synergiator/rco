"""An unresolved larger cardinality forbids certifying a smaller one as optimal.

``exhaustive_search`` sweeps cardinalities descending and returns on the first pass. Skipping a
level because nothing passed there is sound only when every candidate on that level *failed
conclusively*. A level with an inconclusive outcome (timeout, infrastructure failure, flaky,
unresolved) leaves open the possibility that a larger pass exists, so a pass found below it is a
feasible incumbent with an upper bound above it, never OPTIMAL.

An inconclusive outcome on the *same* level as the pass does not matter: the sweep already
established that this cardinality is achievable, and larger ones are handled separately.

Truth comes from ``tests/independent_oracle.py``, which answers from a table and never consults
the optimizer -- so a defect in the reference cannot certify itself.
"""

from __future__ import annotations

import itertools

import pytest

from rco.config import RunConfig
from rco.models import Outcome, Status
from rco.optimization import Relations, exhaustive_search
from tests.independent_oracle import Oracle, assert_sound, snapshot_of

#: Outcomes that are not evidence of infeasibility.
INCONCLUSIVE = [
    Outcome.TIMEOUT,
    Outcome.INFRASTRUCTURE_FAILURE,
    Outcome.FLAKY,
    Outcome.UNRESOLVED,
]


def exact_config() -> RunConfig:
    return RunConfig.model_validate({"optimization": {"mode": "exact", "max_evaluations": 1000}})


@pytest.mark.parametrize("inconclusive", INCONCLUSIVE, ids=lambda outcome: str(outcome))
def test_larger_unresolved_order_does_not_become_a_smaller_optimum(inconclusive: Outcome):
    """Five PRs, the size-5 order unresolved, one size-4 order passing.

    The known optimum among conclusively evaluated orders is 4, but the size-5 order was never
    resolved and may be feasible, so a sound result keeps 5 inside its upper bound.
    """
    ids = ["1", "2", "3", "4", "5"]
    snapshot = snapshot_of(ids)
    passing = [("1", "2", "3", "4"), ("1", "2", "3"), ("1", "2"), ("1",)]
    oracle = Oracle(passing, unknown={tuple(ids): inconclusive})

    result = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=exact_config(),
        evaluate=oracle,
        relations=Relations(),
    )

    assert result.lower_bound == 4
    assert result.upper_bound >= 5
    assert result.status is Status.FEASIBLE
    assert result.incumbent is not None
    assert result.incumbent.candidate.ordered_ids == ("1", "2", "3", "4")
    assert_sound(result, oracle.passing)


def test_inconclusive_level_between_two_passes_keeps_the_bound_open():
    """A pass at size 5 with a size-4 pass too: the unresolved level 6 still blocks OPTIMAL."""
    ids = ["1", "2", "3", "4", "5", "6"]
    snapshot = snapshot_of(ids)
    passing = [("1", "2", "3", "4", "5"), ("1", "2", "3", "4")]
    oracle = Oracle(passing, unknown={tuple(ids): Outcome.TIMEOUT})

    result = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=exact_config(),
        evaluate=oracle,
        relations=Relations(),
    )

    assert result.status is Status.FEASIBLE
    assert result.lower_bound == 5
    assert result.upper_bound == 6


def test_same_level_inconclusive_does_not_prevent_the_cardinality_proof():
    """A timeout beside a pass at the same size: that size is achieved, nothing larger was open."""
    ids = ["1", "2", "3", "4", "5"]
    snapshot = snapshot_of(ids)
    level = list(itertools.combinations(ids, 4))
    timed_out, passing = level[0], level[1]
    oracle = Oracle([passing], unknown={timed_out: Outcome.TIMEOUT})

    result = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=exact_config(),
        evaluate=oracle,
        relations=Relations(),
    )

    assert result.status is Status.OPTIMAL
    assert result.lower_bound == result.upper_bound == 4
    assert result.incumbent is not None
    assert result.incumbent.candidate.ordered_ids == passing


def test_all_levels_conclusive_still_reaches_optimal():
    """No inconclusive outcome anywhere: the original claim stands."""
    ids = ["1", "2", "3"]
    snapshot = snapshot_of(ids)
    oracle = Oracle([tuple(ids)])

    result = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=exact_config(),
        evaluate=oracle,
        relations=Relations(),
    )

    assert result.status is Status.OPTIMAL
    assert result.lower_bound == result.upper_bound == 3
    assert_sound(result, oracle.passing)


def test_no_pass_leaves_unknown_when_a_level_was_inconclusive():
    ids = ["1", "2"]
    snapshot = snapshot_of(ids)
    oracle = Oracle(unknown={("1",): Outcome.TIMEOUT})

    result = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=exact_config(),
        evaluate=oracle,
        relations=Relations(),
    )

    assert result.status is Status.UNKNOWN
    assert result.lower_bound == 0
    assert result.upper_bound == 2


@pytest.mark.parametrize("mask", range(1, 16))
def test_against_independent_truth_table(mask: int):
    """Every passing-family of a 3-PR universe, judged by external truth."""
    from tests.independent_oracle import subsets

    snapshot = snapshot_of(["1", "2", "3"])
    space = subsets(snapshot.canonical_ids)
    passing = [subset for index, subset in enumerate(space) if (mask * 37) & (1 << index)]
    oracle = Oracle(passing)

    result = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=exact_config(),
        evaluate=oracle,
        relations=Relations(),
    )

    assert_sound(result, oracle.passing)
    assert result.status is (Status.OPTIMAL if passing else Status.INFEASIBLE)
