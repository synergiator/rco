from dataclasses import replace

import pytest

from rco.models import Candidate, Evaluation, Outcome, Status
from rco.optimization import Relations, exhaustive_search, search
from rco.runner import run_optimize
from rco.search.prefix import PrefixCuts, certified_prefix
from tests.conftest import make_config
from tests.fixtures import build_all_compatible, build_textual_conflict
from tests.test_properties import snapshot_of


@pytest.mark.parametrize("policy", ["final", "incremental"])
def test_real_cuts_agree_with_unpruned_reference(repo_factory, tmp_path, policy):
    if policy == "incremental":
        repo = repo_factory(build_all_compatible)
        gate = "test ! -e src/pkg/alpha.py"
    else:
        repo = repo_factory(build_textual_conflict)
        repo.pr_branch("4", {"four": "4"}, "independent")
        gate = "test -e src/pkg/shared.py"

    def run(prune):
        cfg = make_config(gate, policy=policy, mode="exact", prefix_pruning=prune)
        cfg.verification.attempts = 2
        report, result = run_optimize(
            repo_path=str(repo),
            base_ref=None,
            config_path=None,
            config=cfg,
            output_dir=tmp_path / str(prune),
        )
        assert report["release_candidate"]["verified"]
        return result, report["accounting"]

    ref, before = run(False)
    fast, after = run(True)
    assert fast.status == ref.status == Status.OPTIMAL
    assert fast.selected == ref.selected and fast.upper_bound == ref.upper_bound
    assert after["orders_pruned"] > 0
    assert after["physical_calls"] < before["physical_calls"]
    assert after["physical_calls"] == fast.evaluations


def failure(order=("1", "2", "3")):
    return Evaluation(
        Candidate(order),
        Outcome.TEST_FAILURE,
        0,
        failed_prefix=("1", "2"),
        failed_prefix_step=2,
        attempt_outcomes=("TEST_FAILURE",),
        tree_sha="tree",
        result_sha="commit",
    )


def test_ordered_only_and_never_ambiguous():
    cfg = make_config("test -d src", policy="incremental")
    result = search(
        ("1",),
        snapshot=snapshot_of(["1"]),
        config=cfg,
        evaluate=lambda o: Evaluation(Candidate(o), Outcome.PASS, 0),
    )
    cuts = PrefixCuts()
    cuts.observe(failure(), cfg, result)
    assert cuts.excludes(("1", "2", "4"))
    assert not cuts.excludes(("2", "1", "4"))
    assert not cuts.excludes(("1", "4", "2"))
    assert not cuts.excludes(("1",))
    for item in (
        replace(failure(), failed_prefix=("2", "1")),
        replace(failure(), failed_prefix_step=None),
        replace(failure(), from_cache=True),
        replace(failure(), attempt_outcomes=("PASS", "TEST_FAILURE")),
        replace(failure(), outcome=Outcome.MERGE_CONFLICT, attempt_outcomes=("MERGE_CONFLICT",)),
        failure(("1", "2")),
    ):
        assert not certified_prefix(item, cfg)
    for outcome in (
        Outcome.FLAKY,
        Outcome.TIMEOUT,
        Outcome.INFRASTRUCTURE_FAILURE,
        Outcome.UNRESOLVED,
        Outcome.PASS,
    ):
        assert not certified_prefix(
            replace(failure(), outcome=outcome, attempt_outcomes=(str(outcome),)), cfg
        )
    assert not certified_prefix(failure(), make_config("test -d src", policy="final"))


@pytest.mark.parametrize("ordering", ["canonical", "guided", "permutation"])
@pytest.mark.parametrize("workers", [1, 3])
def test_exact_order_domain_and_open_levels(ordering, workers):
    ids = ("1", "2", "3", "4")
    snap = snapshot_of(list(ids))
    cfg = make_config(
        "test -d src",
        policy="incremental",
        mode="exact",
        prefix_pruning=True,
        ordering=ordering,
        workers=workers,
    )

    def evaluate(order):
        if order[:2] == ("1", "2") and len(order) > 2:
            return failure(order)
        if len(order) == 4:
            return Evaluation(Candidate(order), Outcome.TIMEOUT, 0)
        return Evaluation(
            Candidate(order), Outcome.TEST_FAILURE if "1" in order else Outcome.PASS, 0
        )

    common = dict(snapshot=snap, config=cfg, evaluate=evaluate)
    ref = exhaustive_search(ids, relations=Relations(), **common)
    fast = search(ids, batch=lambda orders: list(map(evaluate, reversed(orders))), **common)
    assert (fast.status, fast.selected, fast.upper_bound) == (
        ref.status,
        ref.selected,
        ref.upper_bound,
    )
    cfg.optimization.max_evaluations = 1
    partial = search(ids, **common)
    assert partial.evaluations == 1 and partial.status == Status.UNKNOWN
    assert not partial.optimality_claim
    stopped = search(ids, deadline=lambda: True, **common)
    assert stopped.evaluations == 0 and stopped.deadline_reached
