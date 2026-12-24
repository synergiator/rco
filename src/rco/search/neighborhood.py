"""Deterministic multi-PR neighbourhood proposals for the search layer.

This module only proposes candidate PR sets. It has no evaluator, verdict, incumbent or
search-loop logic: every proposal is derived from the current subset, the candidate universe,
declared relations, the optional interaction graph and the supplied seed. Declared relations
are hard constraints on what may be emitted; interaction weights only rank admissible
proposals and never discard a valid set. A budget or deadline truncates the deterministic
ordering, it never changes which sets are considered valid.
"""

from __future__ import annotations

import itertools
import random
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass

from rco.interaction import InteractionGraph
from rco.optimization import Relations

DEFAULT_NEIGHBORHOOD_SIZE = 64

MOVE_KINDS = (
    "add_group",
    "add_two",
    "remove_one_add_two",
    "swap",
    "dependency_closure",
)
_KIND_ORDER = {kind: index for index, kind in enumerate(MOVE_KINDS)}


def canonical_subset(ids: Iterable[str]) -> tuple[str, ...]:
    """Stable sorted canonical form of a subset: unique ids in lexicographic order."""
    return tuple(sorted(set(ids)))


def subset_key(ids: Iterable[str]) -> str:
    """Stable string key shared by equivalent subsets regardless of input order."""
    ordered = canonical_subset(ids)
    return "|".join(ordered) if ordered else "<empty>"


@dataclass(frozen=True, slots=True)
class Proposal:
    """One neighbouring PR subset and the move that produced it."""

    kind: str
    ids: tuple[str, ...]
    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    score: float = 0.0

    @property
    def key(self) -> str:
        return subset_key(self.ids)


def dependency_closure(
    ids: Iterable[str],
    dependencies: Sequence[tuple[str, str]],
    universe: Iterable[str] | None = None,
) -> tuple[str, ...]:
    """Add transitive declared dependencies of selected PRs.

    ``dependencies`` holds ``(dependent, support)`` pairs. Supports outside ``universe``
    cannot be added, so the result stays dependency-incomplete and is filtered by relation
    admissibility rather than silently dropping the dependent.
    """
    chosen = set(ids)
    allowed = None if universe is None else set(universe)
    changed = True
    while changed:
        changed = False
        for dependent, support in dependencies:
            if dependent not in chosen or support in chosen:
                continue
            if allowed is not None and support not in allowed:
                continue
            chosen.add(support)
            changed = True
    return canonical_subset(chosen)


def interaction_score(ids: Iterable[str], interaction: InteractionGraph | None) -> float:
    """Sum of observed interaction weights inside a subset; heuristic ranking only."""
    if interaction is None:
        return 0.0
    chosen = set(ids)
    weights: dict[tuple[str, str], float] = {}
    for edge in interaction.edges:
        pair = (edge.left, edge.right) if edge.left <= edge.right else (edge.right, edge.left)
        weights[pair] = max(weights.get(pair, 0.0), edge.weight)
    score = 0.0
    for left, right in itertools.combinations(sorted(chosen), 2):
        score += weights.get((left, right), 0.0)
    return round(score, 6)


def _moves(
    base: tuple[str, ...],
    candidates: tuple[str, ...],
    relations: Relations,
    universe: tuple[str, ...],
) -> Iterator[tuple[str, Iterable[str], tuple[str, ...], tuple[str, ...]]]:
    for group in relations.groups:
        yield ("add_group", (*base, *group), tuple(set(group) - set(base)), ())
    for left, right in itertools.combinations(candidates, 2):
        yield ("add_two", (*base, left, right), (left, right), ())
    for removed in base:
        remaining = tuple(pr for pr in base if pr != removed)
        for left, right in itertools.combinations(candidates, 2):
            yield ("remove_one_add_two", (*remaining, left, right), (left, right), (removed,))
        for added in candidates:
            yield ("swap", (*remaining, added), (added,), (removed,))
    closure = dependency_closure(base, relations.dependencies, universe)
    if closure != base:
        yield ("dependency_closure", closure, tuple(set(closure) - set(base)), ())
    for added in candidates:
        closure = dependency_closure((*base, added), relations.dependencies, universe)
        if set(closure) != set(base):
            yield (
                "dependency_closure",
                closure,
                tuple(set(closure) - set(base)),
                (),
            )


def generate_neighborhood(
    current: Iterable[str],
    universe: Sequence[str],
    *,
    relations: Relations | None = None,
    interaction: InteractionGraph | None = None,
    seed: int = 0,
    budget: int = DEFAULT_NEIGHBORHOOD_SIZE,
    deadline: Callable[[], bool] | None = None,
) -> tuple[Proposal, ...]:
    """Emit deterministic, deduplicated neighbourhood proposals over the candidate PRs.

    Moves cover add-two/group, remove-one-add-two, swap and dependency-closure. A proposal is
    emitted only when it satisfies the declared relations. Proposals are ranked by descending
    set size, then descending interaction score, with a seed-determined order for ties, and
    the result is capped at ``budget`` proposals. No proposal is produced after ``deadline``
    returns true.
    """
    if budget <= 0 or (deadline is not None and deadline()):
        return ()
    declared = relations or Relations()
    allowed_universe = canonical_subset(universe)
    universe_set = set(allowed_universe)
    base = tuple(pr for pr in canonical_subset(current) if pr in universe_set)
    candidates = tuple(pr for pr in allowed_universe if pr not in set(base))
    proposals: dict[str, Proposal] = {}
    for kind, raw_ids, added, removed in _moves(base, candidates, declared, allowed_universe):
        if deadline is not None and deadline():
            break
        ids = canonical_subset(raw_ids)
        if ids == base or not set(ids) <= universe_set or not declared.admissible(ids):
            continue
        key = subset_key(ids)
        if key in proposals:
            continue
        proposals[key] = Proposal(
            kind=kind,
            ids=ids,
            added=canonical_subset(added),
            removed=canonical_subset(removed),
            score=interaction_score(ids, interaction),
        )
    ordered = [proposals[key] for key in sorted(proposals)]
    random.Random(seed).shuffle(ordered)
    ordered.sort(key=lambda item: (-len(item.ids), -item.score, _KIND_ORDER[item.kind]))
    return tuple(ordered[:budget])


#: Convenience spellings for callers that prefer a different verb.
neighborhood_proposals = generate_neighborhood
generate_proposals = generate_neighborhood
propose_neighborhood = generate_neighborhood

__all__ = [
    "DEFAULT_NEIGHBORHOOD_SIZE",
    "MOVE_KINDS",
    "Proposal",
    "canonical_subset",
    "dependency_closure",
    "generate_neighborhood",
    "generate_proposals",
    "interaction_score",
    "neighborhood_proposals",
    "propose_neighborhood",
    "subset_key",
]
