import random

import pytest

from rco.models import Candidate, Evaluation, Outcome
from rco.optimization import Relations, exhaustive_search, search
from rco.runner import run_optimize
from rco.search.adaptive import Ranking, posterior, repair
from tests.conftest import make_config
from tests.fixtures import build_textual_conflict
from tests.test_properties import Oracle, random_instance, snapshot_of


def test_posterior_uses_order_and_only_distinct_resolved_samples():
    cfg = make_config("test -d src")
    rank = Ranking(snapshot_of(["1", "2"]), cfg)
    good, bad = ("1", "2"), ("2", "1")
    for outcome, order in [
        (Outcome.PASS, good),
        (Outcome.PASS, good),
        (Outcome.TIMEOUT, ("1",)),
        (Outcome.TEST_FAILURE, bad),
    ]:
        rank.observe(Evaluation(Candidate(order), outcome, 0))
    assert len(rank.samples) == 2
    assert rank.choose([bad, good], 0) == good
    assert posterior([1], [])[0][0] == 0.5
    cfg.optimization.adaptive.bayesian = False
    assert rank.choose([bad, good], 0) == bad


def test_joint_dependency_and_group_repair():
    rel = Relations(
        must_include=frozenset({"1"}),
        dependencies=(("2", "3"), ("4", "5")),
        groups=(("1", "2"), ("3", "4")),
    )
    assert repair(set(), rel) == set("12345")


@pytest.mark.parametrize("seed", range(8))
@pytest.mark.parametrize("ordering", ["canonical", "guided", "permutation"])
def test_scoped_bounds_admissibility_and_determinism(seed, ordering):
    ids = list("12345")
    snapshot = snapshot_of(ids)
    cfg = make_config(
        "test -d src",
        seed=seed,
        ordering=ordering,
        max_evaluations=12,
        relations=[
            dict(kind="incompatible", prs=["1", "2"]),
            dict(kind="depends_on", prs=["4", "3"]),
        ],
        adaptive={"rounds": 10, "width": 8},
    )
    feasible = random_instance(random.Random(seed), 5, 0.28)
    relations = Relations.from_config(cfg.optimization.relations, ids)
    ref = cfg.model_copy(deep=True)
    ref.optimization.max_evaluations = None
    optimum = exhaustive_search(
        ids, snapshot=snapshot, config=ref, evaluate=Oracle(feasible), relations=relations
    )

    def run():
        oracle = Oracle(feasible)
        result = search(ids, snapshot=snapshot, config=cfg, evaluate=oracle)
        assert all(relations.admissible(order) for order in oracle.calls)
        assert result.evaluations == len(oracle.calls) <= 12
        assert result.lower_bound <= optimum.lower_bound <= result.upper_bound
        assert result.adaptive["trials"] > 0
        return oracle.calls, result.selected, result.adaptive

    assert run() == run()


def test_adaptive_git_resume_reconstructs_weights_and_history(repo_factory, tmp_path):
    repo = repo_factory(build_textual_conflict)

    def run(name, budget, resume=False):
        cfg = make_config(
            "test -d src",
            object_integration=True,
            max_evaluations=budget,
            adaptive={"rounds": 8},
            solver={"enabled": False},
        )
        return run_optimize(
            repo_path=str(repo),
            base_ref=None,
            config_path=None,
            config=cfg,
            output_dir=tmp_path / name,
            resume=resume,
        )[0]

    run("split", 3)
    split = run("split", 6, True)
    direct = run("direct", 6)
    assert split["accounting"]["replayed"] == 3
    assert split["search"]["adaptive"] == direct["search"]["adaptive"]
    assert split["search"]["adaptive"]["improvements"] > 0
    assert split["selected_count"] == 2
    assert split["release_candidate"]["result_sha"] == direct["release_candidate"]["result_sha"]


def test_shared_hunks_cost_only_affects_ranking_on_real_git(repo_factory):
    from rco.git_ops import snapshot_local
    from rco.interaction import build_interaction_graph

    repo = repo_factory(build_textual_conflict)
    snap = snapshot_local(repo.path, "main")
    graph = build_interaction_graph(snap, include_git_hints=True)
    config = make_config("test -d src", adaptive={"rounds": 2})
    pool = [("1", "2"), ("1", "3")]
    ranking = Ranking(snap, config, graph)
    assert ranking.hunks
    assert ranking.choose(pool, 0) == pool[1]
    assert ranking.choose(pool[:1], 0) == pool[0]  # penalty is never an exclusion
    config.optimization.adaptive.overlap_cost = 0
    assert not Ranking(snap, config, graph).hunks
