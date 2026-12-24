"""Neighbourhood proposal generator: canonicalisation, dedupe, relations, determinism, bounds."""

from __future__ import annotations

from rco import git_ops
from rco.interaction import InteractionEdge, InteractionGraph
from rco.optimization import Relations
from rco.search.neighborhood import (
    DEFAULT_NEIGHBORHOOD_SIZE,
    canonical_subset,
    dependency_closure,
    generate_neighborhood,
    interaction_score,
    subset_key,
)
from tests import fixtures


def test_equivalent_subsets_share_canonical_key_and_proposals():
    assert canonical_subset(["3", "1", "2", "1"]) == ("1", "2", "3")
    assert canonical_subset([]) == ()
    assert subset_key(["3", "1"]) == subset_key(["1", "3"]) == "1|3"
    assert subset_key(["2", "2", "1"]) == subset_key(["1", "2"])

    first = generate_neighborhood(["2"], ["3", "1", "2"], budget=16, seed=7)
    second = generate_neighborhood(["2", "2"], ["2", "3", "1"], budget=16, seed=7)
    assert [(p.kind, p.ids, p.added, p.removed) for p in first] == [
        (p.kind, p.ids, p.added, p.removed) for p in second
    ]
    assert [p.key for p in first] == [subset_key(p.ids) for p in first]


def test_proposals_are_deduplicated_by_canonical_subset():
    relations = Relations(dependencies=(("1", "2"), ("2", "3")))
    proposals = generate_neighborhood(
        ["1"], ["1", "2", "3", "4"], relations=relations, budget=100, seed=3
    )
    keys = [p.key for p in proposals]
    assert len(keys) == len(set(keys))
    assert all(p.ids == canonical_subset(p.ids) for p in proposals)
    # add-two of (2, 3) and dependency closure of {1} reach the same subset.
    matching = [p for p in proposals if p.ids == ("1", "2", "3")]
    assert len(matching) == 1


def test_relations_are_hard_constraints_and_dependency_closure_adds_supports():
    assert dependency_closure(["1"], (("1", "2"), ("2", "3"))) == ("1", "2", "3")
    assert dependency_closure(["1"], (("1", "2"), ("2", "1"))) == ("1", "2")
    assert dependency_closure(["1"], (("1", "9"),), universe=["1", "2"]) == ("1",)

    relations = Relations(
        incompatible=(("1", "2"),),
        dependencies=(("3", "1"),),
    )
    proposals = generate_neighborhood(
        ["1"], ["1", "2", "3", "4"], relations=relations, budget=200, seed=5
    )
    assert proposals
    assert all(relations.admissible(p.ids) for p in proposals)
    assert all(not {"1", "2"} <= set(p.ids) for p in proposals)
    assert all("1" in p.ids for p in proposals if "3" in p.ids)
    closures = [p for p in proposals if p.kind == "dependency_closure"]
    assert any(p.ids == ("1", "3") and p.added == ("3",) for p in closures)

    # A dependency that cannot be satisfied means no proposal may select the dependent.
    impossible = Relations(dependencies=(("1", "9"),))
    rejected = generate_neighborhood(
        ["2"], ["1", "2"], relations=impossible, budget=20, seed=5
    )
    assert all(not ("1" in p.ids and "9" not in p.ids) for p in rejected)


def test_larger_and_interaction_aware_sets_are_ranked_first_without_pruning():
    graph = InteractionGraph(
        ids=("1", "2", "3", "4"),
        edges=(
            InteractionEdge(
                left="3",
                right="4",
                kind="shared_hunk",
                weight=4.0,
                source="diff_hunks",
            ),
        ),
    )
    assert interaction_score(["1", "3", "4"], graph) == 4.0
    assert interaction_score(["1", "2"], graph) == 0.0

    proposals = generate_neighborhood(
        ["1"], ["1", "2", "3", "4"], interaction=graph, budget=100, seed=1
    )
    sizes = [len(p.ids) for p in proposals]
    assert sizes == sorted(sizes, reverse=True)
    assert proposals[0].ids == ("1", "3", "4")
    # Interaction only ranks; every admissible set remains in the untruncated output.
    assert ("1", "2", "3") in {p.ids for p in proposals}


def test_generation_is_deterministic_for_a_fixed_seed():
    args = (["1", "2"], ["1", "2", "3", "4", "5", "6"])
    first = generate_neighborhood(*args, budget=12, seed=42)
    second = generate_neighborhood(*args, budget=12, seed=42)
    assert first == second
    other = generate_neighborhood(*args, budget=12, seed=43)
    assert first != other


def test_budget_neighbourhood_size_and_deadline_bound_output():
    args = (["1", "2"], ["1", "2", "3", "4", "5", "6", "7", "8", "9"])
    full = generate_neighborhood(*args, budget=10_000, seed=9)
    assert len(full) > DEFAULT_NEIGHBORHOOD_SIZE

    default = generate_neighborhood(*args, seed=9)
    assert len(default) == DEFAULT_NEIGHBORHOOD_SIZE
    assert default == full[:DEFAULT_NEIGHBORHOOD_SIZE]

    small = generate_neighborhood(*args, budget=5, seed=9)
    assert len(small) <= 5
    assert small == full[:5]
    assert generate_neighborhood(*args, budget=0, seed=9) == ()

    assert generate_neighborhood(*args, budget=10, seed=9, deadline=lambda: True) == ()

    calls = 0

    def deadline() -> bool:
        nonlocal calls
        calls += 1
        return calls > 5

    stopped = generate_neighborhood(*args, budget=10_000, seed=9, deadline=deadline)
    assert len(stopped) < len(full)
    assert calls < len(full) + 10


def test_neighborhood_over_real_git_snapshot_is_admissible_and_repeatable(tmp_path):
    repo = fixtures.build_all_compatible(tmp_path / "repo")
    snapshot = git_ops.snapshot_local(repo)
    relations = Relations(
        incompatible=(("1", "2"),),
        dependencies=(("3", "1"),),
    )
    proposals = generate_neighborhood(
        ["1"], snapshot.canonical_ids, relations=relations, budget=32, seed=11
    )
    assert proposals
    assert all(relations.admissible(p.ids) for p in proposals)
    assert all(set(p.ids) <= set(snapshot.canonical_ids) for p in proposals)
    assert any(p.kind == "dependency_closure" for p in proposals)
    assert len({p.key for p in proposals}) == len(proposals)

    repeated = generate_neighborhood(
        ["1"], snapshot.canonical_ids, relations=relations, budget=32, seed=11
    )
    assert repeated == proposals
