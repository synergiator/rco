"""``independent_set_upper_bound`` must never fall below an admissible selection.

The bound is an *upper* bound: it is subtracted from, so any over-subtraction certifies a value
the true optimum can exceed. The counterexample in RCO-14 is a matching pair where one endpoint is
already unselectable, so the pair is subtracted twice and the bound collapses to 0 while a legal
single PR exists.

These tests supply truth by brute force over subsets, using a re-implementation of admissibility
rather than ``Relations.admissible``, so a bug in the production predicate cannot hide behind the
same bug in the oracle.
"""

from __future__ import annotations

import itertools
import random

import pytest

from rco.optimization import Relations, independent_set_upper_bound


def admissible(
    chosen: frozenset[str],
    ids: list[str],
    *,
    exclude: frozenset[str] = frozenset(),
    include: frozenset[str] = frozenset(),
    incompatible: tuple[tuple[str, str], ...] = (),
    dependencies: tuple[tuple[str, str], ...] = (),
    groups: tuple[tuple[str, ...], ...] = (),
) -> bool:
    """Declared admissibility, restated here so the truth does not come from production code."""
    if not chosen <= set(ids):
        return False
    if chosen & exclude:
        return False
    if not include <= chosen:
        return False
    if any(left in chosen and right in chosen for left, right in incompatible):
        return False
    if any(dependent in chosen and support not in chosen for dependent, support in dependencies):
        return False
    return all(len(chosen & set(group)) in (0, len(group)) for group in groups)


def brute_force_optimum(ids: list[str], **relations) -> int:
    best = 0
    for size in range(len(ids) + 1):
        for combination in itertools.combinations(ids, size):
            if admissible(frozenset(combination), ids, **relations):
                best = max(best, size)
    return best


def test_matching_pair_with_one_blocked_endpoint_does_not_zero_the_bound():
    """RCO-14: 1 depends on excluded 3 and is incompatible with 2, so only {2} is selectable."""
    ids = ["1", "2", "3"]
    relations = Relations(
        must_exclude=frozenset({"3"}),
        incompatible=(("1", "2"),),
        dependencies=(("1", "3"),),
    )
    optimum = brute_force_optimum(
        ids,
        exclude=frozenset({"3"}),
        incompatible=(("1", "2"),),
        dependencies=(("1", "3"),),
    )
    assert optimum == 1
    assert independent_set_upper_bound(ids, relations) >= optimum


def test_bound_never_undercuts_an_admissible_selection_when_a_dependency_is_missing():
    """A dependency whose support is absent from the universe cannot be selected either."""
    ids = ["1", "2"]
    relations = Relations(dependencies=(("1", "9"),))
    optimum = brute_force_optimum(ids, dependencies=(("1", "9"),))
    assert optimum == 1
    assert independent_set_upper_bound(ids, relations) >= optimum


def test_dependency_chain_collapse_does_not_depend_on_declaration_order():
    """A blocked vertex blocks its own dependents; the result must not follow declaration order."""
    ids = ["1", "2", "3"]
    forward = Relations(dependencies=(("2", "3"), ("1", "2")), must_exclude=frozenset({"3"}))
    backward = Relations(dependencies=(("1", "2"), ("2", "3")), must_exclude=frozenset({"3"}))
    assert independent_set_upper_bound(ids, forward) == independent_set_upper_bound(ids, backward)
    assert independent_set_upper_bound(ids, forward) >= 0


@pytest.mark.parametrize("seed", range(60))
def test_bound_dominates_brute_force_optimum(seed: int):
    """Random declared relations: the bound is at least the largest admissible subset."""
    rng = random.Random(seed)
    size = rng.randint(1, 5)
    ids = [str(index) for index in range(1, size + 1)]

    exclude = frozenset(pr for pr in ids if rng.random() < 0.2)
    pairs = list(itertools.combinations(ids, 2))
    incompatible = tuple(pair for pair in pairs if rng.random() < 0.35)
    dependencies = tuple(
        (dependent, support)
        for dependent in ids
        for support in ids
        if dependent != support and rng.random() < 0.15
    )
    groups = tuple(
        tuple(group)
        for group in itertools.combinations(ids, 3)
        if rng.random() < 0.15
    )
    include: frozenset[str] = frozenset()

    relations = Relations(
        must_include=include,
        must_exclude=exclude,
        incompatible=incompatible,
        dependencies=dependencies,
        groups=groups,
    )
    optimum = brute_force_optimum(
        ids,
        exclude=exclude,
        include=include,
        incompatible=incompatible,
        dependencies=dependencies,
        groups=groups,
    )
    bound = independent_set_upper_bound(ids, relations)
    assert bound >= optimum, f"bound {bound} is below the admissible optimum {optimum}"
    assert bound <= len(ids)
