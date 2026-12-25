"""CP-SAT bound tests: soundness against the exhaustive reference, model correctness,
no-good provenance, determinism and degradation.

The soundness test is the one that matters: a certified upper bound that falls below the true
optimum would silently hide feasible release candidates. Ground truth comes from
``exhaustive_search``, an independent implementation.
"""

from __future__ import annotations

import itertools
import math

import pytest

from rco import git_ops, solver
from rco.config import BoundSource, RunConfig
from rco.models import Candidate, Evaluation, Outcome, PullRequest, Snapshot, Status
from rco.optimization import (
    BoundAssessment,
    BudgetLedger,
    Relations,
    SearchResult,
    adaptive_search,
    compute_bound,
    evaluate_subset,
    exhaustive_search,
    independent_set_upper_bound,
    iter_permutations_of,
    order_candidates,
    permutations_of,
)
from rco.runner import run_optimize
from rco.solver import (
    BoundStatus,
    FailureObservation,
    Provenance,
    certified_upper_bound,
    classify_failures,
    cp_sat_available,
)
from tests import fixtures
from tests.fixtures import PYTEST_COMMAND

pytestmark = pytest.mark.skipif(
    not cp_sat_available(), reason="ortools CP-SAT is not installed in this environment"
)


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------


class FamilyOracle:
    """Explicit feasibility family over an ordered candidate; recorded for inspection."""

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
        return Evaluation(candidate=Candidate(order), outcome=outcome, duration_ms=0)


def make_snapshot(ids: list[str]) -> Snapshot:
    return Snapshot(
        repo_path="/tmp/solver",
        repo_identity="solver",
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


def solver_config(ordering: str = "canonical", **optimization) -> RunConfig:
    return RunConfig.model_validate(
        {
            "verification": {"backend": "local", "test": [PYTEST_COMMAND]},
            "optimization": {
                "ordering": ordering,
                "mode": "budgeted",
                "workers": 1,
                "max_evaluations": 400,
                "solver": {"enabled": True},
                **optimization,
            },
        }
    )


#: Real Git fixtures paired with an explicit feasible family over their real PR identities.
#: The families are deliberately non-monotone, like the fixtures they describe.
FIXTURE_FAMILIES = {
    "all_compatible": (
        fixtures.build_all_compatible,
        lambda ids: {
            frozenset(subset)
            for size in (1, 2, 3)
            for subset in itertools.combinations(ids, size)
        },
    ),
    "textual_conflict": (
        fixtures.build_textual_conflict,
        lambda ids: {
            frozenset({"1"}),
            frozenset({"2"}),
            frozenset({"3"}),
            frozenset({"1", "3"}),
            frozenset({"2", "3"}),
        },
    ),
    "jointly_green": (
        fixtures.build_jointly_green,
        lambda ids: {frozenset({"1", "2"})},
    ),
    "non_monotonic_repair": (
        fixtures.build_non_monotonic_repair,
        lambda ids: {
            frozenset({"1"}),
            frozenset({"2"}),
            frozenset({"3"}),
            frozenset({"1", "3"}),
            frozenset({"2", "3"}),
            frozenset({"1", "2", "3"}),
        },
    ),
    "one_broken": (
        fixtures.build_one_broken,
        lambda ids: {frozenset({"1"})},
    ),
}


@pytest.fixture(scope="module")
def fixture_snapshots(tmp_path_factory) -> dict[str, Snapshot]:
    """Build every fixture once; the snapshots are read-only."""
    root = tmp_path_factory.mktemp("solver-fixtures")
    snapshots: dict[str, Snapshot] = {}
    for name, (builder, _) in FIXTURE_FAMILIES.items():
        repo = builder(root / name)
        snapshots[name] = git_ops.snapshot_local(repo, "main")
    return snapshots


# --------------------------------------------------------------------------------------
# Soundness against the independent exhaustive reference
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("ordering", ["canonical", "permutation"])
@pytest.mark.parametrize("name", sorted(FIXTURE_FAMILIES))
def test_solver_bound_never_below_exhaustive_optimum(
    name: str, ordering: str, fixture_snapshots: dict[str, Snapshot]
):
    """The certified bound must be an upper bound on the true optimum, on real fixtures."""
    snapshot = fixture_snapshots[name]
    _, family = FIXTURE_FAMILIES[name]
    oracle = FamilyOracle(family(list(snapshot.canonical_ids)))
    config = solver_config(ordering, max_permutations_per_subset=8)

    exact = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=config,
        evaluate=oracle,
        relations=Relations(),
    )
    bound = compute_bound(
        snapshot.canonical_ids, Relations(), config=config, canonical=snapshot.canonical_ids
    )
    assert bound.source.value == "solver"
    assert bound.value >= exact.lower_bound
    if exact.status is Status.OPTIMAL:
        assert bound.value >= len(exact.selected)


@pytest.mark.parametrize("ordering", ["canonical", "permutation"])
@pytest.mark.parametrize("name", sorted(FIXTURE_FAMILIES))
def test_search_bound_never_below_exhaustive_optimum(
    name: str, ordering: str, fixture_snapshots: dict[str, Snapshot]
):
    """The bound the search actually reports must cover the optimum, after tightening.

    ``adaptive_search`` recomputes the bound from the evidence it gathered, so this covers the
    tightening path rather than the cold solve: a no-good that excluded the true optimum would
    surface here as a reported bound below the exhaustive result.
    """
    snapshot = fixture_snapshots[name]
    _, family = FIXTURE_FAMILIES[name]
    config = solver_config(ordering, max_permutations_per_subset=8, max_evaluations=400)
    exact = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=config,
        evaluate=FamilyOracle(family(list(snapshot.canonical_ids))),
        relations=Relations(),
    )
    result = adaptive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=config,
        evaluate=FamilyOracle(family(list(snapshot.canonical_ids))),
        relations=Relations(),
    )
    assert exact.status is Status.OPTIMAL
    assert result.upper_bound >= exact.lower_bound
    assert result.upper_bound >= result.lower_bound
    if result.bound is not None:
        assert result.bound.value == result.upper_bound


@pytest.mark.parametrize("seed", range(8))
def test_solver_bound_sound_on_synthetic_families(seed: int):
    """Random non-monotone families, with the failures fed in as evidence.

    A cold solve with no observations can only return K, so it would pass this test without
    exercising anything. The interesting case is the tightening path: every conclusively failing
    canonical subset becomes a proven no-good, and the bound must still cover the optimum that
    the independent exhaustive reference finds. A no-good that wrongly excluded the optimum
    would show up here as a bound below it.
    """
    import random

    rng = random.Random(seed)
    ids = [str(index) for index in range(1, 5)]
    snapshot = make_snapshot(ids)
    feasible = set()
    for size in range(1, len(ids) + 1):
        for subset in itertools.combinations(ids, size):
            if rng.random() < 0.4:
                feasible.add(frozenset(subset))
    config = solver_config()
    oracle = FamilyOracle(feasible)
    exact = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=config,
        evaluate=oracle,
        relations=Relations(),
    )

    # Every subset the oracle conclusively fails is evidence the search could have gathered.
    observations = []
    for size in range(1, len(ids) + 1):
        for subset in itertools.combinations(snapshot.canonical_ids, size):
            if frozenset(subset) in feasible:
                continue
            observations.append(
                FailureObservation(ordered_ids=tuple(subset), conclusive=True)
            )
    bound = compute_bound(
        snapshot.canonical_ids,
        Relations(),
        config=config,
        observations=observations,
        incumbent_size=exact.lower_bound,
        canonical=snapshot.canonical_ids,
    )
    assert bound.value >= exact.lower_bound
    # The evidence must actually tighten the bound, or this proves nothing about tightening.
    assert bound.value < len(ids) or exact.lower_bound == len(ids)


@pytest.mark.parametrize("seed", range(8))
def test_permutation_evidence_cannot_drive_the_bound_below_the_optimum(seed: int):
    """The provenance guard is load-bearing, and this fails if it is removed.

    Certified directly, a wrong-order failure of the optimum would lower the bound below the
    optimum and hide a feasible release candidate: measured on these families, doing so breaks
    seeds 4 and 7. Routed through ``classify_failures`` under permutation ordering, the same
    observation is downgraded to heuristic and the bound stays at K.
    """
    import random

    rng = random.Random(seed)
    ids = [str(index) for index in range(1, 5)]
    snapshot = make_snapshot(ids)
    feasible = set()
    for size in range(1, len(ids) + 1):
        for subset in itertools.combinations(ids, size):
            if rng.random() < 0.4:
                feasible.add(frozenset(subset))
    config = solver_config("permutation")
    exact = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=config,
        evaluate=FamilyOracle(feasible),
        relations=Relations(),
    )
    assert exact.status is Status.OPTIMAL
    optimum = exact.selected

    # The unsound evidence: the optimum itself, reported as a conclusive failure.
    observation = [FailureObservation(ordered_ids=tuple(optimum), conclusive=True)]
    bound = compute_bound(
        snapshot.canonical_ids,
        Relations(),
        config=config,
        observations=observation,
        incumbent_size=exact.lower_bound,
        canonical=snapshot.canonical_ids,
    )
    assert bound.value >= len(optimum)
    assert bound.certified_constraint_count == 0
    assert bound.heuristic_constraint_count == 1


def test_complete_canonical_evidence_tightens_the_bound_to_the_optimum():
    """With every canonical subset evaluated, the model bound equals the true optimum.

    This is the strongest statement the relaxation can make: the matching bound still certifies
    all six PRs, while the proven no-goods from a complete canonical sweep pin the bound at the
    measured optimum.
    """
    ids = ["1", "2", "3", "4", "5", "6"]
    snapshot = make_snapshot(ids)
    feasible = {
        frozenset({"1"}),
        frozenset({"2"}),
        frozenset({"3"}),
        frozenset({"4"}),
        frozenset({"5"}),
        frozenset({"6"}),
        frozenset({"1", "3"}),
        frozenset({"1", "4"}),
        frozenset({"2", "3"}),
        frozenset({"2", "4"}),
        frozenset({"5", "6"}),
    }
    oracle = FamilyOracle(feasible)
    config = solver_config()
    exact = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=config,
        evaluate=oracle,
        relations=Relations(),
    )
    assert exact.status is Status.OPTIMAL
    assert exact.lower_bound == 2
    assert independent_set_upper_bound(snapshot.canonical_ids, Relations()) == len(ids)

    # Canonical ordering evaluates exactly one order per subset, so every recorded failure is
    # evidence about that set.
    observations = [
        FailureObservation(ordered_ids=call, conclusive=True)
        for call in oracle.calls
        if not any(frozenset(call) == allowed for allowed in feasible)
    ]
    bound = compute_bound(
        snapshot.canonical_ids,
        Relations(),
        config=config,
        observations=observations,
        canonical=snapshot.canonical_ids,
    )
    assert bound.value == exact.lower_bound
    assert bound.certified_constraint_count == len(observations)
    assert bound.heuristic_constraint_count == 0


# --------------------------------------------------------------------------------------
# Model correctness
# --------------------------------------------------------------------------------------


def test_incompatibility_pairs_are_respected():
    rng_ids = ["1", "2", "3", "4"]
    relations = Relations(incompatible=(("1", "2"), ("3", "4")))
    result = certified_upper_bound(rng_ids, relations)
    assert result.status is BoundStatus.OPTIMAL
    assert result.bound == 2
    assert result.selection
    assert relations.admissible(result.selection)
    assert not {"1", "2"} <= set(result.selection)
    assert not {"3", "4"} <= set(result.selection)


def test_dependency_is_respected():
    relations = Relations(dependencies=(("2", "1"),))
    result = certified_upper_bound(["1", "2", "3"], relations)
    assert result.bound == 3
    assert relations.admissible(result.selection)

    # A dependency that no selection can satisfy removes the dependent PR.
    orphan = Relations(dependencies=(("2", "1"),), must_exclude=frozenset({"1"}))
    orphan_result = certified_upper_bound(["1", "2", "3"], orphan)
    assert orphan_result.bound == 1
    assert set(orphan_result.selection) == {"3"}


def test_group_is_all_or_nothing():
    relations = Relations(groups=(("1", "2", "3"),))
    whole = certified_upper_bound(["1", "2", "3", "4"], relations)
    assert whole.bound == 4
    assert {"1", "2", "3"} <= set(whole.selection)

    # One member excluded leaves the group as a pair; taking a single member must be rejected.
    forced_out = Relations(groups=(("1", "2", "3"),), must_exclude=frozenset({"3"}))
    result = certified_upper_bound(["1", "2", "3", "4"], forced_out)
    assert result.bound == 1
    assert set(result.selection) == {"4"}
    assert forced_out.admissible(result.selection)


def test_must_include_and_must_exclude_are_respected():
    relations = Relations(must_include=frozenset({"1"}), must_exclude=frozenset({"2"}))
    result = certified_upper_bound(["1", "2", "3"], relations)
    assert result.bound == 2
    assert "1" in result.selection
    assert "2" not in result.selection
    assert relations.admissible(result.selection)


def test_must_include_outside_the_pool_is_infeasible():
    relations = Relations(must_include=frozenset({"9"}))
    result = certified_upper_bound(["1", "2"], relations)
    assert result.status is BoundStatus.INFEASIBLE
    assert result.bound == 0


def test_selection_is_admissible_for_every_relation_kind():
    relations = Relations(
        must_include=frozenset({"1"}),
        must_exclude=frozenset({"7"}),
        incompatible=(("2", "3"),),
        dependencies=(("4", "1"),),
        groups=(("5", "6"),),
    )
    ids = [str(index) for index in range(1, 9)]
    result = certified_upper_bound(ids, relations)
    assert result.status is BoundStatus.OPTIMAL
    assert relations.admissible(result.selection)
    assert len(result.selection) == result.bound


# --------------------------------------------------------------------------------------
# Provenance and no-good classification
# --------------------------------------------------------------------------------------


def test_classify_canonical_conclusive_failure_is_proven():
    proven, heuristic = classify_failures(
        [FailureObservation(ordered_ids=("1", "2"), conclusive=True)],
        canonical=["1", "2", "3"],
        ordering="canonical",
    )
    assert proven == (("1", "2"),)
    assert heuristic == ()


def test_classify_permutation_failure_is_heuristic():
    """A failed sample is not proof about the set, so it must never certify."""
    proven, heuristic = classify_failures(
        [FailureObservation(ordered_ids=("1", "2"), conclusive=True)],
        canonical=["1", "2", "3"],
        ordering="permutation",
    )
    assert proven == ()
    assert heuristic == (("1", "2"),)


def test_classify_inconclusive_outcomes_are_never_no_goods():
    for ordering in ("canonical", "permutation"):
        proven, heuristic = classify_failures(
            [
                FailureObservation(ordered_ids=("1", "2"), conclusive=False),
                FailureObservation(ordered_ids=("2",), conclusive=False),
            ],
            canonical=["1", "2", "3"],
            ordering=ordering,
        )
        assert proven == ()
        assert heuristic == ()


def test_classify_reordered_failure_is_heuristic_under_canonical():
    """Evidence about a permutation is not evidence about the set."""
    proven, heuristic = classify_failures(
        [FailureObservation(ordered_ids=("2", "1"), conclusive=True)],
        canonical=["1", "2", "3"],
        ordering="canonical",
    )
    assert proven == ()
    assert heuristic == (("2", "1"),)


def test_evidence_without_a_canonical_order_is_never_proven():
    """Without the snapshot order, no observation can be shown to be the declared order space.

    Guessing the order could certify a no-good for an assignment the search never evaluated,
    so the bound is computed from declared relations alone and the evidence is recorded unused.
    """
    observations = [
        FailureObservation(ordered_ids=("1", "2"), conclusive=True),
        FailureObservation(ordered_ids=("1", "3"), conclusive=True),
        FailureObservation(ordered_ids=("2", "3"), conclusive=True),
    ]
    unproven = compute_bound(
        ["1", "2", "3"], Relations(), config=solver_config(), observations=observations
    )
    assert unproven.certified_constraint_count == 0
    assert unproven.heuristic_constraint_count == 3
    assert unproven.value == 3


def test_permutation_no_goods_do_not_lower_the_certified_bound():
    """Same failures under both policies: only canonical evidence may tighten the bound."""
    ids = ["1", "2", "3", "4", "5", "6"]
    observations = [
        FailureObservation(ordered_ids=("1", "2", "3", "4", "5", "6"), conclusive=True),
        FailureObservation(ordered_ids=("1", "3", "5"), conclusive=True),
        FailureObservation(ordered_ids=("1", "2"), conclusive=True),
    ]
    canonical = compute_bound(
        ids,
        Relations(),
        config=solver_config("canonical"),
        observations=observations,
        canonical=ids,
    )
    permutation = compute_bound(
        ids,
        Relations(),
        config=solver_config("permutation"),
        observations=observations,
        canonical=ids,
    )
    assert canonical.value < len(ids), "conclusive canonical failures must tighten the bound"
    assert permutation.value == len(ids), "sampled-order failures must not tighten the bound"
    assert permutation.heuristic_constraint_count == len(observations)
    assert permutation.certified_constraint_count == 0
    assert canonical.heuristic_constraint_count == 0


def test_permutation_search_keeps_the_matching_bound():
    """End to end over one real fixture: permutation evidence leaves the bound at K."""
    ids = ["1", "2", "3"]
    snapshot = make_snapshot(ids)
    oracle = FamilyOracle(
        set(),
        order_sensitive={("2", "1"): Outcome.PASS},
    )
    result = adaptive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=solver_config("permutation", max_permutations_per_subset=2),
        evaluate=oracle,
        relations=Relations(),
    )
    assert result.upper_bound == 3
    assert result.bound is not None
    assert result.bound.heuristic_constraint_count >= 1
    assert result.bound.certified_constraint_count == 0


def test_only_certifying_constraints_enter_the_model():
    """Every applied constraint is explicit or proven; heuristics are recorded unapplied."""
    result = certified_upper_bound(
        ["1", "2", "3"],
        Relations(incompatible=(("1", "2"),)),
        proven_nogoods=[("3",)],
        heuristic_nogoods=[("1", "3")],
    )
    applied = {constraint.kind for constraint in result.constraints if constraint.applied}
    heuristic = [c for c in result.constraints if c.provenance is Provenance.HEURISTIC]
    assert applied == {"incompatible", "nogood"}
    assert all(not constraint.applied for constraint in heuristic)
    assert all(
        constraint.provenance.certifying
        for constraint in result.constraints
        if constraint.applied
    )
    assert result.bound == 2, "the heuristic no-good must not change the maximum"


def test_bound_assessment_classification_is_reported():
    assessment: BoundAssessment = compute_bound(
        ["1", "2", "3"],
        Relations(incompatible=(("1", "2"),)),
        config=solver_config(),
        observations=[FailureObservation(ordered_ids=("3",), conclusive=True)],
        canonical=["1", "2", "3"],
    )
    payload = assessment.to_dict()
    assert payload["source"] == "solver"
    assert payload["relaxed"] is True
    assert payload["degraded"] is False
    assert payload["certified_constraint_count"] == 2
    assert payload["heuristic_constraint_count"] == 0
    assert {item["provenance"] for item in payload["constraints"]} == {"explicit", "proven"}


# --------------------------------------------------------------------------------------
# Determinism
# --------------------------------------------------------------------------------------


def test_two_runs_report_the_identical_bound_and_selection():
    relations = Relations(
        incompatible=(("1", "2"), ("2", "3")),
        groups=(("4", "5"),),
        dependencies=(("6", "1"),),
    )
    ids = [str(index) for index in range(1, 9)]
    first = certified_upper_bound(ids, relations)
    second = certified_upper_bound(ids, relations)
    assert first.bound == second.bound
    assert first.selection == second.selection
    assert first.status is second.status
    assert first.constraints == second.constraints


def test_solver_bound_is_deterministic_across_search_runs():
    snapshot = make_snapshot(["1", "2", "3", "4", "5"])
    feasible = {frozenset({"1"}), frozenset({"2"}), frozenset({"1", "2", "4"})}
    config = solver_config()
    first = adaptive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=config,
        evaluate=FamilyOracle(feasible),
        relations=Relations(),
    )
    second = adaptive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=config,
        evaluate=FamilyOracle(feasible),
        relations=Relations(),
    )
    assert first.upper_bound == second.upper_bound
    assert first.bound is not None and second.bound is not None
    assert first.bound.to_dict() == second.bound.to_dict()


# --------------------------------------------------------------------------------------
# Degradation and configuration
# --------------------------------------------------------------------------------------


def test_unavailable_solver_degrades_to_matching_and_reports_it(monkeypatch):
    monkeypatch.setattr(solver, "_load_cp_model", lambda: (None, "ortools is absent"))
    assessment = compute_bound(
        ["1", "2", "3", "4"],
        Relations(incompatible=(("1", "2"), ("3", "4"))),
        config=solver_config(),
    )
    assert assessment.source.value == "matching"
    assert assessment.value == independent_set_upper_bound(
        ["1", "2", "3", "4"], Relations(incompatible=(("1", "2"), ("3", "4")))
    )
    assert assessment.degraded is True
    assert "ortools is absent" in assessment.detail


def test_disabled_solver_uses_the_matching_bound():
    config = RunConfig.model_validate({"optimization": {"solver": {"enabled": False}}})
    assessment = compute_bound(
        ["1", "2", "3"], Relations(incompatible=(("1", "2"),)), config=config
    )
    assert assessment.source.value == "matching"
    assert assessment.value == 2
    assert assessment.degraded is False
    assert "disabled" in assessment.detail


def test_below_incumbent_solver_value_is_rejected():
    """A solver value under a verified incumbent cannot be right; the weaker bound is used."""
    assessment = compute_bound(
        ["1", "2"],
        Relations(must_exclude=frozenset({"1", "2"})),
        config=solver_config(),
        incumbent_size=2,
    )
    assert assessment.source.value == "matching"
    assert assessment.degraded is True
    assert "below the verified incumbent" in assessment.detail


def test_search_without_solver_enabled_keeps_the_matching_bound():
    snapshot = make_snapshot(["1", "2", "3"])
    config = RunConfig.model_validate(
        {
            "verification": {"backend": "local", "test": [PYTEST_COMMAND]},
            "optimization": {"workers": 1, "solver": {"enabled": False}},
        }
    )
    result = adaptive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=config,
        evaluate=FamilyOracle({frozenset({"1"})}),
        relations=Relations(),
    )
    assert result.bound is not None
    assert result.bound.source.value == "matching"
    assert result.upper_bound == 3


# --------------------------------------------------------------------------------------
# Solver proposal (adaptive search step 3)
# --------------------------------------------------------------------------------------


def test_solver_proposal_is_evaluated_and_can_set_the_incumbent():
    """The model's maximal selection is proposed; a pass makes it the incumbent."""
    ids = [str(index) for index in range(1, 7)]
    snapshot = make_snapshot(ids)
    relations = Relations(incompatible=(("1", "2"),))
    target = frozenset({"1", "3", "4", "5", "6"})
    feasible = {target} | {frozenset({pr}) for pr in ids}
    config = solver_config()
    result = adaptive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=config,
        evaluate=FamilyOracle(feasible),
        relations=relations,
    )
    assert result.lower_bound == 5
    assert set(result.selected) == set(target)
    assert any("CP-SAT maximal-selection proposal" in note for note in result.notes)
    # The declared incompatibility holds, so the bound equals the verified incumbent.
    assert result.upper_bound == 5


def test_solver_proposal_respects_the_evaluation_budget():
    """A proposal that does not fit the remaining budget is skipped, never truncated."""
    from rco.optimization import SearchResult, _probe_solver_proposal

    ids = [str(index) for index in range(1, 9)]
    snapshot = make_snapshot(ids)
    calls: list[tuple[str, ...]] = []

    def evaluate(order: tuple[str, ...]) -> Evaluation:
        calls.append(order)
        return Evaluation(candidate=Candidate(order), outcome=Outcome.PASS, duration_ms=0)

    assessment = BoundAssessment(
        source=BoundSource.SOLVER,
        value=len(ids),
        proposal=tuple(ids),
    )
    result = SearchResult(status=Status.UNKNOWN, upper_bound=len(ids))
    result.evaluations = 7
    _probe_solver_proposal(
        assessment,
        snapshot=snapshot,
        config=solver_config(),
        relations=Relations(),
        canonical=snapshot.canonical_ids,
        evaluate=evaluate,
        evaluated_sets=set(),
        result=result,
        budget=7,
        spent=lambda: False,
    )
    assert calls == [], "a proposal must not consume budget it cannot afford"
    assert any("not affordable" in note for note in result.notes)
    assert result.incumbent is None


def test_failed_proposal_is_not_promoted_to_a_solution():
    """A proposal that fails verification leaves the incumbent alone."""
    ids = [str(index) for index in range(1, 5)]
    snapshot = make_snapshot(ids)
    # {1,2,3} passes, {1,2,3,4} does not: the solver proposes all four.
    feasible = {frozenset({"1", "2", "3"}), frozenset({"1"}), frozenset({"2", "3"})}
    result = adaptive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=solver_config(),
        evaluate=FamilyOracle(feasible),
        relations=Relations(),
    )
    assert result.incumbent is not None
    assert set(result.selected) == {"1", "2", "3"}
    assert result.upper_bound >= 3


def test_solve_verify_learn_iterates_past_failed_proposals():
    snapshot = make_snapshot([str(index) for index in range(1, 6)])
    feasible = {frozenset({"3"}), frozenset({"3", "4", "5"})}
    result = adaptive_search(
        snapshot.canonical_ids, snapshot=snapshot, config=solver_config(),
        evaluate=FamilyOracle(feasible), relations=Relations(),
    )
    assert result.lower_bound == 3 and set(result.selected) == {"3", "4", "5"}
    assert result.solve_verify_learn.iterations > 1
    assert any("did not verify" in note for note in result.notes)
    assert any("incumbent improved by the CP-SAT" in note for note in result.notes)


def test_exact_assignment_nogood_never_excludes_supersets():
    superset = certified_upper_bound(["1", "2", "3"], Relations(), proven_nogoods=[("1", "2")])
    assert superset.bound == 3 and set(superset.selection) == {"1", "2", "3"}
    exact = certified_upper_bound(["1", "2"], Relations(), proven_nogoods=[("1", "2")])
    assert exact.bound == 1 and len(exact.selection) == 1


def test_permutation_no_good_is_proven_only_over_the_declared_order_space():
    canonical = ["1", "2", "3"]
    complete = [FailureObservation(order, True) for order in itertools.permutations(canonical)]

    def proven(observations, cap=8):
        return classify_failures(
            observations, canonical=canonical, ordering="permutation",
            max_permutations_per_subset=cap, max_permutation_size=6,
            admissible=Relations().admissible,
        )

    assert proven(complete) == ((("1", "2", "3"),), ())
    partial_proven, partial_heuristic = proven(complete[:-1])
    assert partial_proven == () and len(partial_heuristic) == 5
    mixed = [*complete[:-1], FailureObservation(complete[-1].ordered_ids, False)]
    assert proven(mixed)[0] == ()
    pair = [FailureObservation(("1", "2"), True), FailureObservation(("2", "1"), True)]
    assert proven(pair, cap=1) == ((), (("1", "2"), ("2", "1")))


@pytest.mark.parametrize("outcome", [Outcome.TIMEOUT, Outcome.FLAKY, Outcome.UNRESOLVED])
def test_inconclusive_outcomes_never_constrain_the_certified_model(outcome):
    snapshot = make_snapshot(["1", "2", "3"])

    def evaluate(order: tuple[str, ...]) -> Evaluation:
        return Evaluation(candidate=Candidate(order), outcome=outcome, duration_ms=0)

    result = adaptive_search(
        snapshot.canonical_ids, snapshot=snapshot, config=solver_config(),
        evaluate=evaluate, relations=Relations(),
    )
    assert result.bound is not None and result.upper_bound == 3
    assert result.bound.certified_constraint_count == 0 and result.proposal_tabu


def test_proposal_tabu_is_never_reported_as_certified():
    snapshot = make_snapshot(["1", "2", "3"])
    result = adaptive_search(
        snapshot.canonical_ids, snapshot=snapshot,
        config=solver_config("permutation", max_permutations_per_subset=1),
        evaluate=FamilyOracle(set()), relations=Relations(),
    )
    assert result.proposal_tabu and result.bound is not None
    assert result.bound.certified_constraint_count == 0
    tabu_sets = {frozenset(item) for item in result.proposal_tabu}
    constraints = result.bound.to_dict()["constraints"]
    assert all(item["provenance"] != "proven"
               for item in constraints if frozenset(item["prs"]) in tabu_sets)


# --------------------------------------------------------------------------------------
# Lazy bounded permutation enumeration and order-space scope
# --------------------------------------------------------------------------------------


def test_permutation_generation_is_lazy_and_stops_at_budget():
    ids = [str(index) for index in range(1, 9)]
    orders = iter_permutations_of(ids, 3, seed=11, max_size=2)
    produced = [next(orders), next(orders), next(orders)]
    assert len(set(produced)) == len(produced) == 3
    with pytest.raises(StopIteration):
        next(orders)


def test_generated_permutations_are_unique_and_bounded_by_order_space():
    ids = ["1", "2", "3"]
    orders = permutations_of(ids, 100, seed=7, max_size=1)
    assert len(orders) == math.factorial(len(ids)) == 6
    assert len(set(orders)) == len(orders)
    assert orders[0] == ("1", "2", "3")
    assert orders[1] == ("3", "2", "1")


def test_evaluate_subset_stops_lazily_at_the_evaluation_budget_and_reports_scope():
    ids = ["1", "2", "3", "4", "5"]
    snapshot = make_snapshot(ids)
    config = solver_config("permutation", max_permutations_per_subset=1000)
    result = SearchResult(status=Status.UNKNOWN, upper_bound=len(ids))
    calls: list[tuple[str, ...]] = []

    def evaluate(order: tuple[str, ...]) -> Evaluation:
        calls.append(order)
        return Evaluation(
            candidate=Candidate(order), outcome=Outcome.TEST_FAILURE, duration_ms=0
        )

    evaluate_subset(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=config,
        relations=Relations(),
        evaluate=evaluate,
        result=result,
        ledger=BudgetLedger(limit=2, sink=result),
    )
    assert len(calls) == 2
    assert len(set(calls)) == 2
    assert result.attempted_orders == 2
    assert result.theoretical_orders == math.factorial(len(ids))
    assert result.truncated is True
    assert result.order_space["attempted"] == 2
    assert result.order_space["theoretical"] == math.factorial(len(ids))
    assert result.order_space["truncated"] is True


def test_permutation_search_above_size_guard_completes_without_factorial_blowup():
    ids = [str(index) for index in range(1, 13)]
    snapshot = make_snapshot(ids)
    oracle = FamilyOracle(set())
    config = solver_config(
        "permutation",
        max_permutations_per_subset=4,
        max_evaluations=4,
        max_permutation_size=3,
        solver={"enabled": False},
    )
    result = adaptive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=config,
        evaluate=oracle,
        relations=Relations(),
    )
    assert len(oracle.calls) == 4
    assert len(set(oracle.calls)) == 4
    assert result.evaluations == 4
    assert result.attempted_orders == 4
    assert result.theoretical_orders == math.factorial(len(ids))
    assert result.truncated is True
    assert result.order_space.to_dict() == {
        "attempted": 4,
        "theoretical": math.factorial(len(ids)),
        "truncated": True,
    }


def test_inadmissible_subset_is_not_reported_as_truncated_order_space():
    ids = ["1", "2", "3"]
    snapshot = make_snapshot(ids)
    relations = Relations.from_config(
        [{"kind": "must_exclude", "prs": ["2"]}], ids
    )
    config = solver_config("permutation", max_permutations_per_subset=100)
    result = SearchResult(status=Status.UNKNOWN, upper_bound=len(ids))
    calls: list[tuple[str, ...]] = []

    def evaluate(order: tuple[str, ...]) -> Evaluation:
        calls.append(order)
        return Evaluation(
            candidate=Candidate(order), outcome=Outcome.TEST_FAILURE, duration_ms=0
        )

    evaluate_subset(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=config,
        relations=relations,
        evaluate=evaluate,
        result=result,
        ledger=BudgetLedger(limit=100, sink=result),
    )
    assert calls == []
    assert result.order_space.to_dict() == {
        "attempted": 0,
        "theoretical": 0,
        "truncated": False,
    }


def test_admissible_subset_keeps_full_permutation_theoretical_space():
    ids = ["1", "2", "3"]
    snapshot = make_snapshot(ids)
    relations = Relations.from_config(
        [{"kind": "must_exclude", "prs": ["1"]}], ids
    )
    config = solver_config("permutation", max_permutations_per_subset=100)
    result = SearchResult(status=Status.UNKNOWN, upper_bound=len(ids))

    def evaluate(order: tuple[str, ...]) -> Evaluation:
        return Evaluation(
            candidate=Candidate(order), outcome=Outcome.TEST_FAILURE, duration_ms=0
        )

    evaluate_subset(
        snapshot.canonical_ids[1:],
        snapshot=snapshot,
        config=config,
        relations=relations,
        evaluate=evaluate,
        result=result,
        ledger=BudgetLedger(limit=100, sink=result),
    )
    assert result.attempted_orders == math.factorial(len(ids) - 1)
    assert result.theoretical_orders == math.factorial(len(ids) - 1)
    assert result.truncated is False


def test_canonical_mode_semantics_and_scope_are_unchanged():
    ids = ["1", "2", "3"]
    snapshot = make_snapshot(ids)
    config = solver_config("canonical")
    assert order_candidates(snapshot.canonical_ids, snapshot, config, Relations()) == [
        ("1", "2", "3")
    ]
    result = SearchResult(status=Status.UNKNOWN, upper_bound=len(ids))
    calls: list[tuple[str, ...]] = []

    def evaluate(order: tuple[str, ...]) -> Evaluation:
        calls.append(order)
        return Evaluation(
            candidate=Candidate(order), outcome=Outcome.TEST_FAILURE, duration_ms=0
        )

    evaluate_subset(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=config,
        relations=Relations(),
        evaluate=evaluate,
        result=result,
        ledger=BudgetLedger(limit=10, sink=result),
    )
    assert calls == [("1", "2", "3")]
    assert result.order_space.to_dict() == {
        "attempted": 1,
        "theoretical": 1,
        "truncated": False,
    }


# --------------------------------------------------------------------------------------
# Report provenance
# --------------------------------------------------------------------------------------


def test_markdown_names_the_bound_source(repo_factory, tmp_path):
    from rco.runner import render_markdown

    repo = repo_factory(fixtures.build_all_compatible)
    report, _ = run_optimize(
        repo_path=str(repo),
        base_ref="main",
        config=solver_config(),
        config_path=None,
        output_dir=tmp_path / "out",
    )
    markdown = render_markdown(report)
    assert "## Certified bound" in markdown
    assert "source: solver" in markdown
    assert "never a feasible selection" in markdown


# --------------------------------------------------------------------------------------
# End to end over the six-PR interactions fixture
# --------------------------------------------------------------------------------------


def test_interactions_fixture_bound_tightens_to_the_optimum(repo_factory, tmp_path):
    """Measured: the matching bound certifies 6 of 6; the solver certifies 4, which verifies."""
    repo = repo_factory(fixtures.build_interactions_demo)
    config = solver_config("canonical")
    report, result = run_optimize(
        repo_path=str(repo),
        base_ref="main",
        config=config,
        config_path=None,
        output_dir=tmp_path / "out",
    )
    bound = report["search"]["bound"]
    assert bound["source"] == "solver"
    assert bound["relaxed"] is True
    assert report["search"]["upper_bound"] == 4
    assert report["selected_count"] == 4
    assert result.status is Status.OPTIMAL
    assert bound["certified_constraint_count"] >= 1
    assert bound["heuristic_constraint_count"] == 0
    # Additive report shape: the pre-existing keys are untouched.
    assert {"lower_bound", "upper_bound", "certified_absolute_gap"} <= set(report["search"])


def test_report_separates_certified_from_estimated_gaps(repo_factory, tmp_path):
    """An informed bound reports no estimate; an unconstrained one reports only an estimate.

    ``docs/06-runtime-state.md`` requires the two to stay distinguishable. The canonical run
    certifies its bound, so the estimated gap must be absent rather than equal to the certified
    one, and an external oracle gap must stay unknown because RCO never consults one.
    """
    repo = repo_factory(fixtures.build_interactions_demo)
    report, _ = run_optimize(
        repo_path=str(repo),
        base_ref="main",
        config=solver_config("canonical"),
        config_path=None,
        output_dir=tmp_path / "certified",
    )
    gaps = report["search"]["gaps"]
    assert gaps["upper_bound_is_informed"] is True
    assert gaps["certifying_constraint_count"] >= 1
    assert gaps["certified"] == report["search"]["certified_absolute_gap"]
    assert gaps["estimated"] is None
    assert gaps["estimated_relative_percent"] is None
    assert gaps["external_oracle"] is None


def test_uncertified_bound_is_labelled_an_estimate(repo_factory, tmp_path):
    """A permutation run is uninformed: K is a sound bound, but the gap is only an estimate."""
    repo = repo_factory(fixtures.build_interactions_demo)
    report, _ = run_optimize(
        repo_path=str(repo),
        base_ref="main",
        config=solver_config("permutation", max_permutations_per_subset=1),
        config_path=None,
        output_dir=tmp_path / "estimated",
    )
    gaps = report["search"]["gaps"]
    assert gaps["upper_bound_is_certifying"] is True
    assert gaps["upper_bound_is_informed"] is False
    assert gaps["certifying_constraint_count"] == 0
    assert gaps["estimated"] == report["search"]["upper_bound"] - report["search"]["lower_bound"]
    assert gaps["estimated"] > 0
    assert gaps["external_oracle"] is None
    # The markdown must say so in words, or a reader sees a number and assumes a proof.
    from rco.runner import render_markdown

    rendered = render_markdown(report)
    assert "estimated gap" in rendered
    assert "not a proof" in rendered  # the row must say so, not just a number
    order_space = report["search"]["order_space"]
    assert set(order_space) == {"attempted", "theoretical", "truncated"}
    assert report["search"]["attempted_orders"] == order_space["attempted"]
    assert report["search"]["theoretical_orders"] == order_space["theoretical"]
    assert report["search"]["order_space_truncated"] == order_space["truncated"]


def test_certifying_bound_renders_no_estimate_row(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_interactions_demo)
    report, _ = run_optimize(
        repo_path=str(repo),
        base_ref="main",
        config=solver_config("canonical"),
        config_path=None,
        output_dir=tmp_path / "rendered",
    )
    from rco.runner import render_markdown

    assert "estimated gap" not in render_markdown(report)
