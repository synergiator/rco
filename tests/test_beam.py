"""Opt-in beam search: gating, determinism, bounds, incumbent separation, upper-bound safety."""

from __future__ import annotations

from rco import git_ops
from rco.models import Candidate, Evaluation, Outcome, Status
from rco.optimization import Relations, independent_set_upper_bound
from rco.search.beam import BeamConfig, beam_search, evidence_aware_heuristic, rank_key
from tests import fixtures


def ev(order: tuple[str, ...], outcome: Outcome) -> Evaluation:
    return Evaluation(candidate=Candidate(order), outcome=outcome, duration_ms=0)

def test_beam_is_opt_in_and_disabled_by_default():
    assert BeamConfig().enabled is False
    calls: list[tuple[str, ...]] = []

    def evaluate(order: tuple[str, ...]) -> Evaluation:
        calls.append(order)
        return ev(order, Outcome.PASS)

    off = beam_search(["1", "2", "3"], evaluate=evaluate, initial=("1",), seed=1, max_steps=2)
    assert (off.enabled, off.evaluations, off.incumbent, off.frontier, off.trace) == (
        False, 0, None, (), ()
    )
    assert off.stop_reason == "disabled" and calls == []
    on = beam_search(
        ["1", "2", "3"], evaluate=evaluate, enabled=True, initial=("1",),
        beam_width=1, neighborhood_size=1, seed=1, max_steps=1,
    )
    assert on.enabled is True and on.evaluations == 1 and calls == [("1", "2", "3")]

def test_ranking_is_stable_by_size_heuristic_and_tie_key():
    assert rank_key(["2", "1"], heuristic=1.5) == (-2, -1.5, "1|2")
    assert rank_key(["1", "2"], heuristic=1.5) == (-2, -1.5, "1|2")
    assert rank_key(["1"], heuristic=10.0) > rank_key(["1", "2"], heuristic=0.0)
    neutral = evidence_aware_heuristic(["1", "2"], outcome=None)
    assert evidence_aware_heuristic(["1", "2"], outcome=Outcome.TIMEOUT) == neutral
    assert evidence_aware_heuristic(["1", "2"], outcome=Outcome.PASS) > neutral
    assert evidence_aware_heuristic(["1", "2"], outcome=Outcome.TEST_FAILURE) < neutral

def test_fixed_seed_produces_identical_traces_and_frontiers():
    def evaluate(order: tuple[str, ...]) -> Evaluation:
        outcome = Outcome.PASS if len(order) == 3 and "2" in order else Outcome.TEST_FAILURE
        return ev(order, outcome)

    kwargs = dict(
        ids=["1", "2", "3", "4", "5"], evaluate=evaluate, enabled=True,
        initial=("1",), beam_width=2, neighborhood_size=4, seed=1234, max_steps=4,
    )
    first, second = beam_search(**kwargs), beam_search(**kwargs)
    assert first.trace == second.trace
    assert first.frontier == second.frontier
    assert first.evaluations == second.evaluations
    assert first.incumbent and second.incumbent
    assert first.selected == second.selected

def test_width_and_neighborhood_bounds_are_never_exceeded():
    calls: list[tuple[str, ...]] = []

    def evaluate(order: tuple[str, ...]) -> Evaluation:
        calls.append(order)
        return ev(order, Outcome.TEST_FAILURE)

    result = beam_search(
        ["1", "2", "3", "4", "5", "6", "7", "8"], evaluate=evaluate, enabled=True,
        initial=("1",), beam_width=2, neighborhood_size=3, seed=5, max_steps=4,
    )
    assert len(result.trace) <= 4 and len(result.frontier) <= 2
    assert all(len(step.frontier) <= 2 for step in result.trace)
    assert all(len(step.evaluated) <= 3 for step in result.trace)
    assert all(len(step.parents) <= 2 for step in result.trace)
    assert result.evaluations == len(calls) <= 4 * 3

def test_failed_or_inconclusive_candidates_are_parents_but_never_incumbent():
    for outcome in (Outcome.TEST_FAILURE, Outcome.TIMEOUT):
        result = beam_search(
            ["1", "2", "3", "4"],
            evaluate=lambda order, outcome=outcome: ev(order, outcome),
            enabled=True, initial=("1",), beam_width=2, neighborhood_size=3,
            seed=2, max_steps=2,
        )
        assert result.incumbent is None and result.status is Status.UNKNOWN
        assert result.trace and all(node.outcome is not Outcome.PASS for node in result.frontier)

    def evaluate(order: tuple[str, ...]) -> Evaluation:
        return ev(order, Outcome.TIMEOUT if order == ("1", "2", "3") else Outcome.PASS)

    result = beam_search(
        ["1", "2", "3", "4"], evaluate=evaluate, enabled=True, initial=("1",),
        beam_width=1, neighborhood_size=1, seed=0, max_steps=2,
    )
    assert result.trace[0].evaluated == ("1|2|3",)
    assert result.trace[1].parents == ("1|2|3",)
    assert result.incumbent and result.incumbent.passed
    assert result.incumbent.candidate.ordered_ids != ("1", "2", "3")

def test_independent_upper_bound_is_not_touched():
    ids = ["1", "2", "3", "4"]
    relations = Relations(incompatible=(("1", "2"),), dependencies=(("3", "4"),))
    before = independent_set_upper_bound(ids, relations)
    result = beam_search(
        ids, evaluate=lambda order: ev(order, Outcome.PASS), relations=relations,
        enabled=True, initial=("1",), beam_width=2, neighborhood_size=3,
        seed=4, max_steps=2,
    )
    assert independent_set_upper_bound(ids, relations) == before
    assert not hasattr(result, "upper_bound")

def test_beam_over_real_git_snapshot_reaches_a_verified_incumbent(tmp_path):
    repo = fixtures.build_all_compatible(tmp_path / "repo")
    snapshot = git_ops.snapshot_local(repo)
    seen: list[tuple[str, ...]] = []

    def evaluate(order: tuple[str, ...]) -> Evaluation:
        seen.append(order)
        return ev(order, Outcome.PASS)

    result = beam_search(
        snapshot=snapshot, evaluate=evaluate, enabled=True, initial=("1",),
        beam_width=2, neighborhood_size=2, seed=11, max_steps=2,
    )
    assert result.enabled and seen and result.incumbent and result.incumbent.passed
    assert len(result.incumbent.candidate.ordered_ids) == 3
    assert len(result.frontier) <= 2 and all(len(s.evaluated) <= 2 for s in result.trace)
