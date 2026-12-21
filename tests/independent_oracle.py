"""An independent enumerating oracle, used to judge search results from outside.

Every other soundness test in this suite judges the search against ``exhaustive_search``. That
function is the very reference RCO-01 shows to be unsound: it returns OPTIMAL on a smaller pass
while a larger order is unresolved. A reference cannot certify itself, so a second, dumber oracle
is needed -- one that only knows which orders pass and answers from that table.

Nothing here imports the optimizer. ``truth`` is a set of passing orders supplied by the test, or
enumerated from a predicate over subsets; it is never derived from a search result.

Adapted from the review pack's ``support.py`` (``Oracle``, ``independent_optimum``,
``assert_sound``). The pack has no licence file, so this is a re-implementation of the idea against
this repository's own models rather than a verbatim copy.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterable, Sequence
from typing import Any

from rco.models import Candidate, Evaluation, Outcome, PullRequest, Snapshot, Status


def snapshot_of(ids: Sequence[str], *, files: dict[str, Sequence[str]] | None = None) -> Snapshot:
    """A snapshot whose PRs change disjoint files unless ``files`` says otherwise."""
    return Snapshot(
        repo_path="/unused",
        repo_identity="independent-oracle",
        base_ref="main",
        base_sha="a" * 40,
        git_version="git version test",
        total_open_prs=len(ids),
        prs=tuple(
            PullRequest(
                id=pr,
                ref=f"refs/heads/pr/{pr}",
                sha=f"{index:040x}",
                changed_files=tuple((files or {}).get(pr, (f"{pr}.txt",))),
                changed_lines=1,
            )
            for index, pr in enumerate(ids, start=1)
        ),
    )


class Oracle:
    """Explicit truth table: a candidate passes iff its exact order is in ``passing``.

    ``unknown`` maps an order to an inconclusive outcome (TIMEOUT, FLAKY, ...). Everything else
    returns ``default``, which is a conclusive failure so that "not in the table" means infeasible
    rather than unresolved.
    """

    def __init__(
        self,
        passing: Iterable[Sequence[str]] = (),
        unknown: dict[tuple[str, ...], Outcome] | None = None,
        *,
        default: Outcome = Outcome.TEST_FAILURE,
    ) -> None:
        self.passing = {tuple(order) for order in passing}
        self.unknown = {tuple(k): v for k, v in (unknown or {}).items()}
        self.default = default
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, order: Sequence[str]) -> Evaluation:
        ordered = tuple(order)
        self.calls.append(ordered)
        if ordered in self.unknown:
            outcome = self.unknown[ordered]
        elif ordered in self.passing:
            outcome = Outcome.PASS
        else:
            outcome = self.default
        return Evaluation(candidate=Candidate(ordered), outcome=outcome, duration_ms=0)


def independent_optimum(passing: Iterable[Sequence[str]]) -> int:
    """Largest passing order by length -- known truth, not a search result."""
    return max((len(order) for order in passing), default=0)


def subsets(ids: Sequence[str]) -> list[tuple[str, ...]]:
    """Every non-empty subset, canonical order, smallest level first."""
    return [
        tuple(combination)
        for size in range(1, len(ids) + 1)
        for combination in itertools.combinations(ids, size)
    ]


def feasible_subsets(feasible: callable, ids: Sequence[str]) -> list[tuple[str, ...]]:
    """Enumerate the passing subsets of ``ids`` from a predicate, independently of any search."""
    return [subset for subset in subsets(ids) if feasible(frozenset(subset))]


def assert_sound(result: Any, passing: Iterable[Sequence[str]]) -> None:
    """The three claims a bound makes, checked against known truth.

    1. The true optimum lies inside ``[lower_bound, upper_bound]``.
    2. A verified incumbent is genuinely passing, and the lower bound is its size.
    3. OPTIMAL means the bound meets the incumbent and equals the true optimum.
    """
    truth = independent_optimum(passing)
    assert 0 <= result.lower_bound <= truth <= result.upper_bound, (
        f"bound {result.lower_bound}..{result.upper_bound} excludes the true optimum {truth}"
    )
    if result.incumbent is not None:
        selected = tuple(result.incumbent.candidate.ordered_ids)
        assert selected in {tuple(order) for order in passing}
        assert result.lower_bound == len(selected)
    if result.status is Status.OPTIMAL:
        assert result.incumbent is not None
        assert result.lower_bound == result.upper_bound == truth
