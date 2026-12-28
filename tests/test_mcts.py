"""Experimental search must preserve verification, budget and proof semantics."""

import random

import pytest

from rco.config import MCTSConfig
from rco.models import INCONCLUSIVE_OUTCOMES, Candidate, Evaluation, Outcome, Status, digest
from rco.optimization import (
    Relations,
    SearchProgress,
    exhaustive_search,
    iter_order_candidates,
    search,
)
from rco.runner import render_markdown, run_optimize
from rco.search.mcts import History, Node, blocking_step, plan
from tests.conftest import make_config
from tests.fixtures import build_all_compatible, build_textual_conflict
from tests.test_properties import Oracle, random_instance, snapshot_of


@pytest.mark.parametrize(
    "options",
    [
        dict(simulations=-1),
        dict(rounds=-1),
        dict(width=1),
        dict(widening=0),
        dict(exploration=float("nan")),
        dict(invalid=10),
        dict(halving_after=-1),
    ],
)
def test_invalid_options(options):
    with pytest.raises(ValueError):
        MCTSConfig(**options)


def test_control_and_replay_identity():
    off = make_config("test -d src")
    cfg = off.model_copy(deep=True)
    cfg.optimization.mcts.width += 1
    assert off.optimization.mcts.rounds == 0
    payload = off.to_dict()
    payload["optimization"].pop("mcts")
    assert cfg.config_digest() == off.config_digest() == digest(payload)
    assert cfg.resume_digest() == off.resume_digest()
    cfg.optimization.mcts.rounds = 2
    assert cfg.resume_digest() != off.resume_digest()
    old = cfg.resume_digest()
    cfg.optimization.mcts.simulations = 0
    assert cfg.resume_digest() != old


def test_compressed_branches_stop_and_progressive_widening():
    pool = [("a", "b"), ("a", "b", "c"), ("a", "b", "d")]
    root = Node([0, 1, 2])
    opts = MCTSConfig(widening=1)
    first, expanded = root.descend(pool, opts)
    assert expanded and root.depth == 2 and first.indices == [0]
    assert root.branches == [[0], [1], [2]]
    root.visits = 1
    first.visits, first.value = 1, 0.9
    second, expanded = root.descend(pool, opts)
    assert expanded and second.indices == [1]
    root.visits = 2
    second.visits, second.value = 1, 0.1
    assert root.descend(pool, opts) == (first, False)
    with pytest.raises(ValueError):
        Node([0, 0]).partition(pool)


def test_simulation_budget_control_and_deadline():
    pool = [("a",), ("b",), ("b", "a")]
    stats = dict(simulations=0, expansions=0, max_decisions=0)

    def choose(sims, deadline=lambda: False):
        return plan(
            pool, [0.2, 0.9, 0.5], MCTSConfig(simulations=sims), random.Random(1), deadline, stats
        )

    assert choose(0) == pool[1] and stats["simulations"] == 0
    assert choose(64, lambda: True) is None and not stats["expansions"]
    assert choose(64) == pool[1]
    assert stats == dict(simulations=64, expansions=4, max_decisions=2)


def test_prefix_evidence_is_order_specific_and_only_advisory():
    history = History()
    order = ("1", "2", "3")
    for outcome in INCONCLUSIVE_OUTCOMES:
        unresolved = Evaluation(Candidate(order), outcome, 0, failed_prefix=order[:2])
        assert blocking_step(unresolved) is None
        history.observe(unresolved, 2)
    assert history.nodes == 0 and not history.blockers and history.recent_failures == 0
    bad = Evaluation(Candidate(order), Outcome.TEST_FAILURE, 0, failed_prefix=order[:2])
    assert blocking_step(bad) == 2
    history.observe(bad, 2)
    assert 0 < history.prior(order) < history.prior(("2", "1", "3"))
    assert history.nodes == 2 and history.blockers == ["2"]
    history.observe(Evaluation(Candidate(order), Outcome.PASS, 0), None)
    assert history.prior(order) > 1 and history.recent_failures == 0
    assert blocking_step(Evaluation(Candidate(order), Outcome.TEST_FAILURE, 0)) is None
    conflict = Evaluation(
        Candidate(order),
        Outcome.MERGE_CONFLICT,
        0,
        merge_states=(
            {"ok": True, "pr_id": "1"},
            {"ok": False, "pr_id": "2", "conflict_files": ["f"]},
        ),
    )
    assert blocking_step(conflict) == 2
    conflict.merge_states[-1]["pr_id"] = "3"
    assert blocking_step(conflict) is None


@pytest.mark.parametrize("seed", range(8))
@pytest.mark.parametrize("ordering", ["canonical", "guided", "permutation"])
@pytest.mark.parametrize("halving", [0, 2])
def test_scoped_bounds_admissibility_and_reproducibility(seed, ordering, halving):
    ids = list("12345")
    snapshot = snapshot_of(ids)
    cfg = make_config(
        "test -d src",
        seed=seed,
        ordering=ordering,
        max_permutations_per_subset=3,
        max_evaluations=12,
        relations=[
            dict(kind="incompatible", prs=["1", "2"]),
            dict(kind="depends_on", prs=["4", "3"]),
        ],
        mcts=dict(rounds=10, width=8, simulations=16, halving_after=halving),
    )
    feasible = random_instance(random.Random(seed), 5, 0.28)
    sensitive = {("3", "1"): Outcome.PASS, ("1", "3"): Outcome.TEST_FAILURE}
    relations = Relations.from_config(cfg.optimization.relations, ids)
    ref = cfg.model_copy(deep=True)
    ref.optimization.max_evaluations = None
    optimum = exhaustive_search(
        ids,
        snapshot=snapshot,
        config=ref,
        relations=relations,
        evaluate=Oracle(feasible, order_sensitive=sensitive),
    )

    def run():
        oracle = Oracle(feasible, order_sensitive=sensitive)
        result = search(ids, snapshot=snapshot, config=cfg, evaluate=oracle)
        for order in oracle.calls:
            assert relations.admissible(order)
            assert order in iter_order_candidates(order, snapshot, cfg, relations)
        assert result.evaluations == len(oracle.calls) <= 12
        assert result.lower_bound <= optimum.lower_bound <= result.upper_bound
        if result.status == Status.OPTIMAL:
            assert result.lower_bound == optimum.lower_bound
        if result.selected:
            assert result.selected in oracle.calls
            assert Oracle(feasible, order_sensitive=sensitive)(result.selected).passed
        assert result.mcts["trials"] > 0
        return oracle.calls, result.selected, result.mcts

    assert run() == run()


@pytest.mark.parametrize("budget", [1, 8])
def test_simulations_never_create_witnesses_or_proofs(budget):
    ids = list("123456")
    cfg = make_config(
        "test -d src",
        max_evaluations=budget,
        mcts=dict(rounds=10, halving_after=1),
        solver=dict(enabled=False),
    )
    calls = []

    def unresolved(order):
        calls.append(order)
        return Evaluation(Candidate(order), Outcome.TIMEOUT, 0)

    result = search(ids, snapshot=snapshot_of(ids), config=cfg, evaluate=unresolved)
    assert result.evaluations == len(calls) == budget
    assert len(set(calls)) == budget
    assert result.mcts["trials"] == budget - 1
    assert result.mcts["simulations"] == (budget - 1) * 64
    assert result.mcts["halving_trials"] == 0
    assert not result.selected and result.lower_bound == 0 and result.upper_bound == len(ids)
    assert result.mcts["prefix_nodes"] == 0 and result.status != Status.OPTIMAL


def test_exact_mode_still_uses_exhaustive_reference():
    ids = list("1234")
    cfg = make_config("test -d src", mode="exact", mcts=dict(rounds=8))
    oracle = Oracle({frozenset("123")})
    result = search(ids, snapshot=snapshot_of(ids), config=cfg, evaluate=oracle)
    assert result.status == Status.OPTIMAL and result.selected == tuple("123")
    assert not result.mcts


def test_real_step_is_journaled():
    ids = list("1234")
    cfg = make_config("test -d src", policy="incremental", max_evaluations=2, mcts=dict(rounds=8))
    progress = SearchProgress()

    def failure(order):
        return Evaluation(Candidate(order), Outcome.TEST_FAILURE, 0, failed_prefix=order[:1])

    search(ids, snapshot=snapshot_of(ids), config=cfg, evaluate=failure, progress=progress)
    assert SearchProgress.from_dict(progress.to_dict()).journal[0]["mcts_step"] == 1


@pytest.mark.parametrize("sims", [0, 64])
def test_halving_stops_after_first_witness(sims):
    ids = list("12345678")
    cfg = make_config(
        "test -d src", max_evaluations=7, mcts=dict(rounds=7, simulations=sims, halving_after=1)
    )
    oracle = Oracle({frozenset([i]) for i in ids})
    result = search(ids, snapshot=snapshot_of(ids), config=cfg, evaluate=oracle)
    assert list(map(len, oracle.calls[:4])) == [8, 4, 2, 1]
    assert result.mcts["halving_trials"] == 3
    assert result.lower_bound == 1 and result.evaluations == 7


@pytest.mark.parametrize(
    "builder,gate,policy,halving",
    [
        (build_textual_conflict, "test -d src", "final", 0),
        (build_all_compatible, "test ! -e src/pkg/alpha.py", "incremental", 0),
        (build_textual_conflict, "test -d src", "final", 3),
    ],
)
def test_real_git_resume_rebuilds_history_and_final_witness(
    builder, gate, policy, halving, repo_factory, tmp_path
):
    repo = repo_factory(builder)

    def run(name, budget, resume=False):
        cfg = make_config(
            gate,
            policy=policy,
            ordering="permutation",
            max_permutations_per_subset=3,
            max_evaluations=budget,
            mcts=dict(rounds=20, halving_after=halving),
            solver=dict(enabled=False),
        )
        return run_optimize(
            repo_path=str(repo),
            base_ref=None,
            config_path=None,
            config=cfg,
            output_dir=tmp_path / name,
            resume=resume,
        )[0]

    run("split", 5)
    split = run("split", 9, True)
    direct = run("direct", 9)
    assert split["accounting"]["replayed"] == 5
    assert split["search"]["mcts"] == direct["search"]["mcts"]
    assert split["search"]["mcts"]["prefix_hits"] > 0
    assert bool(split["search"]["mcts"]["halving_trials"]) == bool(halving)
    assert split["verification_result"] == "PASS"
    assert split["selected_count"] == 2
    assert split["release_candidate"]["result_sha"] == direct["release_candidate"]["result_sha"]
    assert "simulated rollouts" in render_markdown(split)


def test_real_git_flat_then_adaptive(repo_factory, tmp_path):
    repo = repo_factory(build_textual_conflict)
    cfg = make_config(
        "test -d src",
        max_evaluations=6,
        mcts=dict(rounds=2, simulations=0),
        adaptive=dict(rounds=4, bayesian=False),
    )
    report, result = run_optimize(
        repo_path=str(repo),
        base_ref=None,
        config_path=None,
        config=cfg,
        output_dir=tmp_path / "flat",
    )
    assert report["verification_result"] == "PASS"
    assert result.mcts["method"] == "flat" and result.mcts["simulations"] == 0
    assert result.mcts["trials"] == 2 and result.adaptive["trials"] > 0
    assert result.evaluations == 6


def test_native_matches_python_for_tree_and_subsequent_adaptive_search():
    pytest.importorskip("rco_rank_native")
    ids = list("1234567")

    def run(scorer):
        cfg = make_config(
            "test -d src",
            max_evaluations=13,
            mcts=dict(rounds=6),
            adaptive=dict(rounds=6, scorer=scorer),
            ordering="permutation",
            max_permutations_per_subset=2,
        )
        oracle = Oracle(random_instance(random.Random(35), len(ids), 0.2) - {frozenset(ids)})
        result = search(ids, snapshot=snapshot_of(ids), config=cfg, evaluate=oracle)
        assert result.mcts["simulations"] > 0 and result.adaptive["trials"] > 0
        return oracle.calls, result.selected, result.upper_bound

    assert run("python") == run("rust")
