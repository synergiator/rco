"""Beam ablation: greedy/random baselines, greedy-trap escape, measured gain, bounds."""

from __future__ import annotations

import json
from pathlib import Path

from rco import git_ops
from rco.models import Candidate, Evaluation, Outcome, Status
from rco.optimization import Relations, independent_set_upper_bound
from rco.search.beam import (
    STRATEGIES,
    available_strategies,
    beam_search,
    greedy_search,
    random_search,
    strategy_search,
)
from tests import fixtures

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "beam_traps.json"


def _load_trap() -> dict:
    payload = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    assert payload["traps"]
    return payload["traps"][0]


def _relations(payload: dict) -> Relations:
    return Relations(
        must_include=frozenset(payload.get("must_include", ())),
        must_exclude=frozenset(payload.get("must_exclude", ())),
        incompatible=tuple(tuple(pair) for pair in payload.get("incompatible", ())),
        dependencies=tuple(tuple(pair) for pair in payload.get("dependencies", ())),
        groups=tuple(tuple(group) for group in payload.get("groups", ())),
    )


def _evaluator(passing_subsets: list[list[str]]):
    passing = {tuple(sorted(subset)) for subset in passing_subsets}

    def evaluate(order: tuple[str, ...]) -> Evaluation:
        outcome = Outcome.PASS if tuple(sorted(order)) in passing else Outcome.TEST_FAILURE
        return Evaluation(candidate=Candidate(order), outcome=outcome, duration_ms=0)

    return evaluate


def test_beam_escapes_documented_greedy_trap_and_gain_is_measured(record_property):
    trap = _load_trap()
    ids, initial = trap["ids"], trap["initial"]
    relations = _relations(trap["relations"])
    evaluate = _evaluator(trap["passing_subsets"])

    def run(name: str, **kwargs):
        return strategy_search(
            name, ids, evaluate=evaluate, relations=relations,
            initial=initial, enabled=True, **kwargs,
        )

    greedy, greedy_repeat = (
        run("greedy", order=trap["greedy_order"]),
        run("greedy", order=trap["greedy_order"]),
    )
    assert greedy.selected == tuple(trap["greedy_expected"])
    assert (greedy.trace, greedy.evaluations) == (greedy_repeat.trace, greedy_repeat.evaluations)

    random, random_repeat = (
        run("random", seed=trap["random_seed"], samples=trap["random_samples"]),
        run("random", seed=trap["random_seed"], samples=trap["random_samples"]),
    )
    assert random.selected == tuple(trap["random_expected"])
    assert (random.trace, random.evaluations) == (random_repeat.trace, random_repeat.evaluations)

    config = trap["beam_config"]
    beam, beam_repeat = run("beam", **config), run("beam", **config)
    assert beam.selected == tuple(trap["beam_expected"])
    assert len(beam.selected) > max(len(greedy.selected), len(random.selected))
    assert (beam.trace, beam.selected) == (beam_repeat.trace, beam_repeat.selected)

    gain_greedy = len(beam.selected) - len(greedy.selected)
    gain_random = len(beam.selected) - len(random.selected)
    record_property("gain_over_greedy", gain_greedy)
    record_property("gain_over_random", gain_random)
    assert gain_greedy == trap["expected_gain_over_greedy"] > 0
    assert gain_random == trap["expected_gain_over_random"] > 0

    upper_bound = independent_set_upper_bound(ids, relations)
    assert upper_bound == trap["independent_upper_bound"] > beam.lower_bound
    assert not hasattr(beam, "upper_bound")
    assert beam.status is Status.FEASIBLE and beam.status is not Status.OPTIMAL


def test_baselines_are_selectable_available_and_deterministic():
    trap = _load_trap()
    assert set(available_strategies()) >= {"beam", "greedy", "random"}
    assert set(STRATEGIES) >= {"beam", "greedy", "random"}
    ids, relations = trap["ids"], _relations(trap["relations"])
    evaluate = _evaluator(trap["passing_subsets"])
    common = dict(ids=ids, evaluate=evaluate, relations=relations,
                  initial=trap["initial"], enabled=True)
    assert greedy_search(**common, order=trap["greedy_order"]).selected == beam_search(
        strategy="greedy", **common, order=trap["greedy_order"]
    ).selected
    assert strategy_search(
        "random", **common, seed=trap["random_seed"], samples=trap["random_samples"]
    ).selected == random_search(
        **common, seed=trap["random_seed"], samples=trap["random_samples"]
    ).selected
    try:
        strategy_search("missing", **common)
    except ValueError:
        pass
    else:
        raise AssertionError("unknown strategy must raise")


def test_baselines_selectable_and_deterministic_over_real_git_snapshot(tmp_path):
    snapshot = git_ops.snapshot_local(fixtures.build_all_compatible(tmp_path / "repo"))

    def evaluate(order: tuple[str, ...]) -> Evaluation:
        return Evaluation(candidate=Candidate(order), outcome=Outcome.PASS, duration_ms=0)

    for name in ("greedy", "random"):
        kwargs = dict(snapshot=snapshot, evaluate=evaluate, enabled=True,
                      initial=("1",), seed=5, samples=3, budget=4)
        first, second = strategy_search(name, **kwargs), strategy_search(name, **kwargs)
        assert first.enabled and first.selected
        assert (first.trace, first.evaluations) == (second.trace, second.evaluations)
