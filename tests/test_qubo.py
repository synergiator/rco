import math
import random

import pytest

from rco.models import Status
from rco.optimization import Relations
from rco.runner import run_optimize
from rco.search.qubo import QuboSource, anneal, build_qubo, probabilities, qaoa
from tests.conftest import make_config
from tests.fixtures import build_textual_conflict


def test_energy_matches_policy_and_conditioning_exhaustively():
    ids = tuple("1234567")
    rel = Relations(
        must_include=frozenset("1"),
        must_exclude=frozenset("2"),
        dependencies=(("3", "4"),),
        groups=(("5", "6", "7"),),
        incompatible=(("4", "6"),),
    )
    q = build_qubo(ids, rel)
    for mask in range(1 << len(ids)):
        subset = q.decode(mask)
        if rel.admissible(subset):
            assert q.energy(mask) == -len(subset)
        else:
            assert q.energy(mask) >= 1
        block = q.condition(("6", "4", "5"), set(subset))
        projected = sum(1 << i for i, p in enumerate(block.ids) if p in subset)
        assert block.energy(projected) == q.energy(mask)


def test_one_qubit_and_uniform_mixer():
    assert probabilities([0, -1], math.pi / 2, -math.pi / 4) == pytest.approx([0, 1])
    assert probabilities(list(range(16)), 0, 0.7) == pytest.approx([1 / 16] * 16)
    with pytest.raises(ValueError):
        probabilities([0] * 2048, 0, 0)


@pytest.mark.parametrize("sampler", [qaoa, anneal])
def test_bounded_subproblems_repeat_with_seed(sampler):
    ids = tuple(str(i) for i in range(20))
    source = QuboSource(build_qubo(ids, Relations()), sampler, 12)
    result = source.suggest(ids, random.Random(42))
    assert result == source.suggest(ids, random.Random(42))
    assert result and all(10 <= len(set(row)) == len(row) <= 20 for row in result)


@pytest.mark.parametrize("sampler", ["qaoa", "anneal"])
def test_real_conflict_not_captured_by_qubo_still_requires_verification(
    repo_factory, tmp_path, sampler
):
    repo = repo_factory(build_textual_conflict)

    def run(name, **options):
        cfg = make_config("test -d src", **options)
        return run_optimize(
            repo_path=str(repo),
            base_ref=None,
            config_path=None,
            config=cfg,
            output_dir=tmp_path / name,
        )

    _, ref = run("ref", mode="exact")
    report, result = run(
        "experimental", adaptive=dict(rounds=6, sampler=sampler), max_evaluations=12
    )
    assert report["search"]["adaptive"]["sampler"] == sampler
    assert report["accounting"]["profile"]["inclusive"]["qubo_sampling"]["calls"] >= 1
    assert result.lower_bound == ref.lower_bound == 2
    assert not ({"1", "2"} <= set(result.selected))
    assert result.upper_bound >= ref.lower_bound
    assert result.status != Status.INFEASIBLE
    assert result.evaluations <= 12
    assert report["release_candidate"]["verified"]
