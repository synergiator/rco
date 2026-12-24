"""Property tests: the production search must never beat the independent exhaustive reference,
and must never claim an optimality proof it has not earned.

Instances are synthetic (an explicit feasible-set oracle), so the oracle's ground truth is
known by construction rather than measured.
"""

from __future__ import annotations

import itertools
import random
from collections.abc import Iterator

import pytest

from rco.config import RunConfig
from rco.errors import CheckpointError
from rco.models import (
    CONCLUSIVE_FAILURES,
    Candidate,
    Evaluation,
    Outcome,
    PullRequest,
    Snapshot,
    Status,
)
from rco.optimization import (
    Relations,
    SearchProgress,
    adaptive_search,
    delta_debug,
    exhaustive_search,
    greedy_prefix_search,
    independent_set_upper_bound,
    permutations_of,
)


def snapshot_of(ids: list[str]) -> Snapshot:
    return Snapshot(
        repo_path="/tmp/property",
        repo_identity="property",
        base_ref="main",
        base_sha="0" * 40,
        prs=tuple(
            PullRequest(
                id=pr,
                ref=f"refs/heads/pr/{pr}",
                sha=f"{index:040d}",
                changed_files=(f"file{index}.py",),
                changed_lines=index,
            )
            for index, pr in enumerate(ids, start=1)
        ),
        total_open_prs=len(ids),
        git_version="git version 2.43.0",
    )


class Oracle:
    """Explicit feasibility oracle with configurable inconclusive outcomes."""

    def __init__(
        self,
        feasible: set[frozenset[str]],
        *,
        inconclusive: set[frozenset[str]] | None = None,
        order_sensitive: dict[tuple[str, ...], Outcome] | None = None,
    ) -> None:
        self.feasible = feasible
        self.inconclusive = inconclusive or set()
        self.order_sensitive = order_sensitive or {}
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, order: tuple[str, ...]) -> Evaluation:
        self.calls.append(order)
        if order in self.order_sensitive:
            outcome = self.order_sensitive[order]
        elif frozenset(order) in self.inconclusive:
            outcome = Outcome.TIMEOUT
        elif frozenset(order) in self.feasible:
            outcome = Outcome.PASS
        else:
            outcome = Outcome.TEST_FAILURE
        return Evaluation(
            candidate=Candidate(order), outcome=outcome, duration_ms=0, from_cache=False
        )


def random_instance(rng: random.Random, n: int, density: float) -> set[frozenset[str]]:
    """Random feasible-set family — deliberately non-monotone, like real PR interactions."""
    ids = [str(index) for index in range(1, n + 1)]
    feasible: set[frozenset[str]] = set()
    for size in range(1, n + 1):
        for subset in itertools.combinations(ids, size):
            if rng.random() < density:
                feasible.add(frozenset(subset))
    return feasible


@pytest.mark.parametrize("seed", range(12))
def test_adaptive_never_exceeds_exhaustive_optimum(seed: int):
    rng = random.Random(seed)
    n = 5
    ids = [str(index) for index in range(1, n + 1)]
    snapshot = snapshot_of(ids)
    oracle = Oracle(random_instance(rng, n, density=0.35))

    exact = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=RunConfig.model_validate({"optimization": {"mode": "exact"}}),
        evaluate=oracle,
        relations=Relations(),
    )
    adaptive = adaptive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=RunConfig.model_validate(
            {"optimization": {"mode": "budgeted", "max_evaluations": 200, "seed": seed}}
        ),
        evaluate=oracle,
        relations=Relations(),
    )
    assert adaptive.lower_bound <= exact.lower_bound
    if adaptive.incumbent is not None:
        assert frozenset(adaptive.incumbent.candidate.ordered_ids) in oracle.feasible


@pytest.mark.parametrize("seed", range(8))
def test_adaptive_matches_exhaustive_on_small_instances(seed: int):
    """With a generous budget on tiny instances the incumbent should be optimal."""
    rng = random.Random(100 + seed)
    n = 4
    snapshot = snapshot_of([str(index) for index in range(1, n + 1)])
    oracle = Oracle(random_instance(rng, n, density=0.45))
    exact = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=RunConfig.model_validate({"optimization": {"mode": "exact"}}),
        evaluate=oracle,
        relations=Relations(),
    )
    adaptive = adaptive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=RunConfig.model_validate(
            {"optimization": {"max_evaluations": 400, "seed": seed}}
        ),
        evaluate=oracle,
        relations=Relations(),
    )
    assert adaptive.lower_bound == exact.lower_bound


@pytest.mark.parametrize("seed", range(6))
def test_upper_bound_is_sound(seed: int):
    """The certified upper bound must never be below the true optimum."""
    rng = random.Random(200 + seed)
    n = 5
    snapshot = snapshot_of([str(index) for index in range(1, n + 1)])
    feasible = random_instance(rng, n, density=0.3)
    oracle = Oracle(feasible)
    exact = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=RunConfig.model_validate({"optimization": {"mode": "exact"}}),
        evaluate=oracle,
        relations=Relations(),
    )
    bound = independent_set_upper_bound(snapshot.canonical_ids, Relations())
    assert bound >= exact.lower_bound


def test_inconclusive_failures_never_yield_infeasible():
    ids = ["1", "2"]
    snapshot = snapshot_of(ids)
    oracle = Oracle(set(), inconclusive={frozenset({"1"}), frozenset({"2"}), frozenset({"1", "2"})})
    result = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=RunConfig.model_validate({"optimization": {"mode": "exact"}}),
        evaluate=oracle,
        relations=Relations(),
    )
    assert result.status is Status.UNKNOWN
    assert result.upper_bound == 2


def test_timeouts_do_not_create_no_goods():
    """A TIMEOUT candidate must not stop delta debugging or appear as proof."""
    ids = ["1", "2", "3"]
    snapshot = snapshot_of(ids)
    oracle = Oracle(
        feasible=set(),
        inconclusive={frozenset({"1", "2"}), frozenset({"2", "3"}), frozenset({"1", "3"})},
    )
    config = RunConfig.model_validate({"optimization": {"max_evaluations": 50}})
    result = adaptive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=config,
        evaluate=oracle,
        relations=Relations(),
    )
    assert result.status is not Status.OPTIMAL
    assert all(proof["kind"] == "observed_failure" for proof in result.proofs)


def test_delta_debug_shrinks_only_on_conclusive_failure():
    ids = ["1", "2", "3", "4"]
    snapshot = snapshot_of(ids)
    # {1,2,3,4} and {3,4} fail; {1,2} times out and must not be adopted as a smaller failure.
    oracle = Oracle(
        feasible=set(),
        inconclusive={frozenset({"1", "2"}), frozenset({"1", "2", "3"})},
    )
    result = type("R", (), {"evaluations": 0, "cache_hits": 0})()
    minimised = delta_debug(
        ids,
        evaluate=oracle,
        snapshot=snapshot,
        config=RunConfig(),
        result=result,  # type: ignore[arg-type]
    )
    assert frozenset(minimised) not in oracle.inconclusive
    assert len(minimised) < len(ids)


def test_whole_set_pass_is_optimal_immediately():
    ids = ["1", "2", "3"]
    snapshot = snapshot_of(ids)
    oracle = Oracle(feasible={frozenset(ids)})
    result = adaptive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=RunConfig.model_validate({"optimization": {"max_evaluations": 100}}),
        evaluate=oracle,
        relations=Relations(),
    )
    assert result.status is Status.OPTIMAL
    assert result.lower_bound == 3 == result.upper_bound
    assert len(oracle.calls) == 1


def test_budget_is_respected():
    rng = random.Random(7)
    ids = [str(index) for index in range(1, 8)]
    snapshot = snapshot_of(ids)
    oracle = Oracle(random_instance(rng, len(ids), density=0.1))
    result = adaptive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=RunConfig.model_validate({"optimization": {"max_evaluations": 6}}),
        evaluate=oracle,
        relations=Relations(),
    )
    assert result.evaluations <= 6
    assert len(oracle.calls) <= 6


def test_deadline_stop_does_not_mark_the_run_resumable():
    """A wall-clock stop leaves no resume point; only budget exhaustion does.

    ``exhausted`` is what the runner keys the checkpoint on. A deadline stop is not resumable by
    design: extending a deadline would turn "how far does 30 s get" into a different question,
    while extending an evaluation budget asks the same question with more room.
    """
    ids = ["1", "2", "3", "4", "5", "6"]
    snapshot = snapshot_of(ids)
    oracle = Oracle(feasible={frozenset({"1", "2"})})
    progress = SearchProgress()

    result = adaptive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=RunConfig.model_validate({"optimization": {"max_evaluations": 100}}),
        evaluate=oracle,
        relations=Relations(),
        deadline=lambda: True,
        progress=progress,
    )

    assert result.exhausted is False
    assert result.stop_reason == "deadline"
    assert progress.phase, "the checkpoint still records where the deadline stopped the run"


def test_replay_mismatch_and_newer_schema_fail_closed():
    snapshot = snapshot_of(["1", "2"])
    progress = SearchProgress(
        journal=[{"order": ["2"], "status": "committed", "outcome": "passed"}]
    )
    with pytest.raises(CheckpointError):
        adaptive_search(
            snapshot.canonical_ids,
            snapshot=snapshot,
            config=RunConfig.model_validate({"optimization": {"max_evaluations": 4}}),
            evaluate=Oracle(feasible=set()),
            relations=Relations(),
            progress=progress,
        )
    with pytest.raises(CheckpointError):
        SearchProgress.from_dict({"schema_version": 99})


def test_must_include_missing_is_infeasible():
    ids = ["1", "2"]
    snapshot = snapshot_of(ids)
    result = adaptive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=RunConfig.model_validate(
            {"optimization": {"relations": [{"kind": "must_include", "prs": ["9"]}]}}
        ),
        evaluate=Oracle(feasible={frozenset({"1"})}),
        relations=Relations(must_include=frozenset({"9"})),
    )
    assert result.status is Status.INFEASIBLE
    assert result.upper_bound == 0


def test_deterministic_repeated_runs_agree():
    """Same snapshot, seed and oracle must give the same selection."""
    rng = random.Random(11)
    ids = ["1", "2", "3", "4", "5"]
    snapshot = snapshot_of(ids)
    feasible = random_instance(rng, len(ids), density=0.3)
    config = RunConfig.model_validate({"optimization": {"max_evaluations": 60, "seed": 5}})
    first = adaptive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=config,
        evaluate=Oracle(feasible),
        relations=Relations(),
    )
    second = adaptive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=config,
        evaluate=Oracle(feasible),
        relations=Relations(),
    )
    assert first.selected == second.selected
    assert first.status is second.status
    assert first.lower_bound == second.lower_bound


def test_greedy_is_monotone_in_acceptance():
    """Greedy only ever extends a verified set — it cannot produce an unverified incumbent."""
    ids = ["1", "2", "3"]
    snapshot = snapshot_of(ids)
    oracle = Oracle(feasible={frozenset({"1"}), frozenset({"1", "3"})})
    result = greedy_prefix_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        order=snapshot.canonical_ids,
        config=RunConfig(),
        evaluate=oracle,
        relations=Relations(),
    )
    assert result.incumbent is not None
    assert frozenset(result.incumbent.candidate.ordered_ids) in oracle.feasible


def test_conclusive_failure_set_matches_contract():
    assert Outcome.MERGE_CONFLICT in CONCLUSIVE_FAILURES
    assert Outcome.BUILD_FAILURE in CONCLUSIVE_FAILURES
    assert Outcome.TEST_FAILURE in CONCLUSIVE_FAILURES
    for outcome in (Outcome.TIMEOUT, Outcome.INFRASTRUCTURE_FAILURE, Outcome.FLAKY):
        assert outcome not in CONCLUSIVE_FAILURES


def test_permutation_ordering_explores_multiple_orderings():
    """Order-sensitive oracle: only one order of {1,2} passes."""
    ids = ["1", "2"]
    snapshot = snapshot_of(ids)
    feasible_by_order = {("1", "2"): Outcome.PASS}
    oracle = Oracle(feasible=set(), order_sensitive=feasible_by_order)
    config = RunConfig.model_validate(
        {
            "optimization": {
                "ordering": "permutation",
                "max_permutations_per_subset": 4,
                "max_evaluations": 100,
            }
        }
    )
    result = adaptive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=config,
        evaluate=oracle,
        relations=Relations(),
    )
    assert result.lower_bound == 2
    assert result.incumbent is not None
    assert result.incumbent.candidate.ordered_ids == ("1", "2")


def test_permutation_reaches_a_subset_canonical_order_cannot():
    """The whole eligible set must be probed in its declared orders, not only canonically.

    Regression: the whole-set probe used to try the canonical order only, so under permutation
    ordering a set that passes in the reverse order was recorded as a failure and the search
    settled for a smaller incumbent.
    """
    ids = ["1", "2"]
    snapshot = snapshot_of(ids)
    oracle = Oracle(feasible=set(), order_sensitive={("2", "1"): Outcome.PASS})
    config = RunConfig.model_validate(
        {"optimization": {"ordering": "permutation", "max_permutations_per_subset": 2}}
    )
    result = adaptive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=config,
        evaluate=oracle,
        relations=Relations(),
    )
    assert result.status is Status.OPTIMAL
    assert result.incumbent is not None
    assert result.incumbent.candidate.ordered_ids == ("2", "1")


def test_permutations_include_the_reverse_order():
    """Reversal is included deterministically: it is the common producer/consumer direction."""
    orders = permutations_of(["1", "2", "3", "4"], 2, 9)
    assert orders[0] == ("1", "2", "3", "4")
    assert orders[1] == ("4", "3", "2", "1")


def test_exact_mode_explores_orders_under_permutation_policy():
    """Canonical exactness is not permutation-global: the reference must try other orders."""
    ids = ["1", "2", "3"]
    snapshot = snapshot_of(ids)
    # Only a non-canonical order of {1,3} passes, and {1,2,3} never passes in any sampled order.
    oracle = Oracle(feasible=set(), order_sensitive={("3", "1"): Outcome.PASS})
    config = RunConfig.model_validate(
        {
            "optimization": {
                "mode": "exact",
                "ordering": "permutation",
                "max_permutations_per_subset": 6,
            }
        }
    )
    result = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=config,
        evaluate=oracle,
        relations=Relations(),
    )
    assert result.status is Status.OPTIMAL
    assert result.lower_bound == 2
    assert result.incumbent is not None
    assert result.incumbent.candidate.ordered_ids == ("3", "1")


def test_canonical_exact_mode_cannot_see_order_dependence():
    """The same oracle under canonical ordering cannot find the passing order: that is the point."""
    ids = ["1", "2", "3"]
    snapshot = snapshot_of(ids)
    oracle = Oracle(feasible=set(), order_sensitive={("3", "1"): Outcome.PASS})
    result = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=RunConfig.model_validate({"optimization": {"mode": "exact"}}),
        evaluate=oracle,
        relations=Relations(),
    )
    assert result.status is Status.INFEASIBLE
    assert ("3", "1") not in oracle.calls


def _families() -> Iterator[set[frozenset[str]]]:
    yield set()
    yield {frozenset({"1", "2", "3"})}
    yield {frozenset({"1"}), frozenset({"2"}), frozenset({"3"})}


@pytest.mark.parametrize("family", list(_families()))
def test_extremes_are_handled(family: set[frozenset[str]]):
    ids = ["1", "2", "3"]
    snapshot = snapshot_of(ids)
    oracle = Oracle(family)
    exact = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=RunConfig.model_validate({"optimization": {"mode": "exact"}}),
        evaluate=oracle,
        relations=Relations(),
    )
    expected = max((len(item) for item in family), default=0)
    assert exact.lower_bound == expected
    if not family:
        assert exact.status is Status.INFEASIBLE
