"""Versioned guided ordering (RCO-17b)."""

from __future__ import annotations

import math

import pytest

from rco import git_ops
from rco.config import (
    GUIDED_ORDER_POLICY_VERSION,
    ConfigError,
    GuidedOrderPolicy,
    OrderingPolicy,
    RunConfig,
    load_config,
)
from rco.interaction import build_interaction_graph
from rco.models import Status
from rco.optimization import (
    Relations,
    adaptive_search,
    exhaustive_search,
    order_candidates,
    seeded_local_order_search,
    stable_topological_order,
)
from tests import fixtures
from tests.independent_oracle import Oracle, snapshot_of


def guided_config(*, max_candidates=8, relations=None, **optimization):
    return RunConfig.model_validate({
        "verification": {"backend": "local", "test": ["pytest -q"]},
        "optimization": {
            "ordering": "guided", "workers": 1, "relations": relations or [],
            "guided_order": {"version": GUIDED_ORDER_POLICY_VERSION,
                             "max_candidates": max_candidates},
            **optimization,
        },
    })


def candidates(ids, config, relations, *, graph=None):
    snapshot = snapshot_of(ids)
    return order_candidates(snapshot.canonical_ids, snapshot, config, relations, graph=graph)


def test_policy_is_versioned_and_defaults_to_canonical():
    config = RunConfig()
    assert config.optimization.ordering is OrderingPolicy.CANONICAL
    assert config.optimization.guided_order == GuidedOrderPolicy()
    relations = Relations(dependencies=(("3", "1"),))
    assert candidates(["1", "2", "3"], config, relations) == [("1", "2", "3")]


def test_unsupported_policy_version_raises_config_error(tmp_path):
    with pytest.raises(ConfigError, match="unsupported guided-order policy version 2"):
        GuidedOrderPolicy(version=2)
    with pytest.raises(ConfigError, match="unsupported guided-order policy version 2"):
        GuidedOrderPolicy.model_validate({"version": 2})
    payload = {"optimization": {"ordering": "guided", "guided_order": {"version": 2}}}
    with pytest.raises(ConfigError, match="unsupported guided-order policy version 2"):
        RunConfig.model_validate(payload)
    path = tmp_path / "rco.yaml"
    path.write_text(
        "version: 1\noptimization:\n  ordering: guided\n  guided_order:\n    version: 99\n"
    )
    with pytest.raises(ConfigError, match="unsupported guided-order policy version 99"):
        load_config(path)


def test_guided_orders_are_canonical_first_bounded_and_unique():
    config = guided_config(max_candidates=3)
    orders = candidates(["1", "2", "3", "4"], config, Relations())
    assert orders[0] == ("1", "2", "3", "4")
    assert len(orders) <= 3 and len(orders) == len(set(orders))
    assert candidates(["1", "2", "3", "4"], config, Relations()) == orders
    single = candidates(["1", "2", "3", "4"], guided_config(max_candidates=1), Relations())
    assert single == [("1", "2", "3", "4")]


def test_reverse_order_only_when_dependencies_allow_it():
    ids, reverse = ["1", "2", "3"], ("3", "2", "1")
    blocked = Relations(dependencies=(("3", "1"),))
    orders = candidates(ids, guided_config(), blocked)
    assert orders[0] == ("1", "2", "3") and reverse not in orders
    assert all(blocked.respects_dependencies(order) for order in orders[1:])
    allowed = Relations(dependencies=(("1", "3"),))
    orders = candidates(ids, guided_config(), allowed)
    assert orders[0] == ("1", "2", "3") and reverse in orders
    assert all(allowed.respects_dependencies(order) for order in orders[1:])


def test_topological_orders_are_stable_and_honour_dependencies():
    ids, deps = ["1", "2", "3", "4"], (("1", "3"), ("2", "3"))
    first = stable_topological_order(ids, deps)
    assert first == stable_topological_order(ids, deps) == ("3", "1", "2", "4")
    assert all(first.index(s) < first.index(d) for d, s in deps)
    tie = stable_topological_order(ids, deps, tie_break=list(reversed(ids)))
    assert all(tie.index(s) < tie.index(d) for d, s in deps)


def test_evidence_only_ranks_candidates():
    source = snapshot_of(["2", "1", "3"])
    graph = build_interaction_graph(source, include_git_hints=False, stacked=[("1", "2")])
    orders = candidates(["2", "1", "3"], guided_config(), Relations(), graph=graph)
    assert orders[0] == ("2", "1", "3")
    assert ("3", "1", "2") in orders and ("1", "3", "2") in orders


def test_dependency_cycle_is_reported_and_canonical_mode_is_unchanged():
    relations = Relations(dependencies=(("1", "2"), ("2", "1"), ("3", "1")))
    assert relations.dependency_cycles() == (("1", "2"),)
    with pytest.raises(ConfigError, match="dependency cycle") as exc:
        candidates(["1", "2", "3"], guided_config(), relations)
    assert "1" in str(exc.value) and "2" in str(exc.value)
    with pytest.raises(ConfigError, match="dependency cycle"):
        stable_topological_order(["1", "2", "3"], relations.dependencies)
    assert candidates(["1", "2", "3"], RunConfig(), relations) == [("1", "2", "3")]


def test_guided_ordering_runs_on_real_git_snapshot(repo_factory):
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo, "main")
    declared = [{"kind": "depends_on", "prs": ["3", "1"]}]
    relations = Relations.from_config(declared, snapshot.canonical_ids)
    config = guided_config(relations=declared)
    orders = order_candidates(snapshot.canonical_ids, snapshot, config, relations)
    assert orders[0] == snapshot.canonical_ids and ("3", "2", "1") not in orders
    result = adaptive_search(snapshot.canonical_ids, snapshot=snapshot, config=config,
                             evaluate=Oracle([snapshot.canonical_ids]), relations=relations)
    assert result.incumbent is not None
    assert result.incumbent.candidate.ordered_ids == snapshot.canonical_ids
    assert result.status is Status.OPTIMAL

def test_seeded_local_order_search_is_deterministic_for_a_fixed_seed():
    snapshot = snapshot_of(["1", "2", "3", "4", "5"])
    first = seeded_local_order_search(
        snapshot.canonical_ids, snapshot=snapshot,
        config=guided_config(max_candidates=8, seed=17), relations=Relations(),
    )
    second = seeded_local_order_search(
        snapshot.canonical_ids, snapshot=snapshot,
        config=guided_config(max_candidates=8, seed=17), relations=Relations(),
    )
    other = seeded_local_order_search(
        snapshot.canonical_ids, snapshot=snapshot,
        config=guided_config(max_candidates=8, seed=18), relations=Relations(),
    )
    assert first == second
    assert len(first) == 8 and len(set(first)) == 8
    assert first[0] == snapshot.canonical_ids
    assert first != other


def test_local_order_search_respects_candidate_limits_and_deadline():
    snapshot = snapshot_of(["1", "2", "3", "4", "5", "6"])
    bounded = seeded_local_order_search(
        snapshot.canonical_ids, snapshot=snapshot,
        config=guided_config(max_candidates=4), relations=Relations(),
    )
    assert len(bounded) <= 4
    assert bounded == seeded_local_order_search(
        snapshot.canonical_ids, snapshot=snapshot,
        config=guided_config(max_candidates=4), relations=Relations(),
    )
    budgeted = seeded_local_order_search(
        snapshot.canonical_ids, snapshot=snapshot,
        config=guided_config(max_candidates=8), relations=Relations(), budget=2,
    )
    assert len(budgeted) <= 2
    assert seeded_local_order_search(
        snapshot.canonical_ids, snapshot=snapshot,
        config=guided_config(max_candidates=8), relations=Relations(),
        deadline=lambda: True,
    ) == []
    orders = candidates(
        ["1", "2", "3", "4", "5"],
        guided_config(max_candidates=3), Relations(),
    )
    assert len(orders) <= 3 and len(orders) == len(set(orders))


def test_guided_local_search_yields_multiple_orders_without_enumeration():
    config = guided_config(max_candidates=6, max_permutations_per_subset=1)
    orders = candidates(["1", "2", "3", "4", "5"], config, Relations())
    assert len(orders) > 1
    assert orders[0] == ("1", "2", "3", "4", "5")
    assert orders == candidates(["1", "2", "3", "4", "5"], config, Relations())
    # Local moves respect declared dependencies and stay within the policy bound.
    relations = Relations(dependencies=(("4", "1"),))
    guided = candidates(["1", "2", "3", "4", "5"], config, relations)
    assert len(guided) > 1 and len(guided) <= 6
    assert all(relations.respects_dependencies(order) for order in guided)


def test_seeded_local_orders_on_real_git_snapshot(repo_factory):
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo, "main")
    relations = Relations()
    config = guided_config(max_candidates=6, max_permutations_per_subset=1, seed=11)
    first = order_candidates(snapshot.canonical_ids, snapshot, config, relations)
    second = order_candidates(snapshot.canonical_ids, snapshot, config, relations)
    assert first == second and len(first) > 1 and len(first) <= 6
    assert first[0] == snapshot.canonical_ids
    assert len(first) == len(set(first))


def test_permutation_optimum_claim_is_scoped_to_generated_domain():
    ids = ["1", "2", "3"]
    snapshot = snapshot_of(ids)
    config = guided_config(ordering="permutation", max_permutations_per_subset=1)
    result = adaptive_search(
        snapshot.canonical_ids, snapshot=snapshot, config=config,
        evaluate=Oracle([snapshot.canonical_ids]), relations=Relations(),
    )
    assert result.status is Status.OPTIMAL
    assert result.order_space_truncated is True
    claim = result.optimality_claim
    assert claim is not None
    assert claim["scope"] == result.claim_scope
    assert claim["attempted_orders"] == 1
    assert claim["theoretical_orders"] == math.factorial(len(ids))
    assert claim["order_space_truncated"] is True
    assert "declared generated permutation-order domain" in result.claim_scope
    assert "1 of 6" in result.claim_scope
    assert "not a permutation-space exhaustion claim" in result.claim_scope
    assert "all permutations" not in result.claim_scope.lower()


def test_canonical_optimum_claim_names_declared_domain_and_counts():
    ids = ["1", "2", "3"]
    snapshot = snapshot_of(ids)
    config = guided_config(ordering="canonical")
    result = adaptive_search(
        snapshot.canonical_ids, snapshot=snapshot, config=config,
        evaluate=Oracle([snapshot.canonical_ids]), relations=Relations(),
    )
    assert result.status is Status.OPTIMAL
    assert result.optimality_claim == {
        "scope": result.claim_scope,
        "attempted_orders": 1,
        "theoretical_orders": 1,
        "order_space_truncated": False,
    }
    assert "canonical order of each admissible subset" in result.claim_scope
    assert "1 of 1" in result.claim_scope
    assert "all permutations" not in result.claim_scope.lower()


def test_unproven_results_make_no_optimality_or_exhaustion_claim():
    ids = ["1", "2", "3", "4"]
    snapshot = snapshot_of(ids)
    config = guided_config(ordering="canonical", max_evaluations=1)
    result = exhaustive_search(
        snapshot.canonical_ids, snapshot=snapshot, config=config,
        evaluate=Oracle(), relations=Relations(),
    )
    assert result.status is Status.UNKNOWN
    assert result.claim_scope == ""
    assert result.optimality_claim is None

