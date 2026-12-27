"""CP-SAT constraint model for certified upper bounds.

The model is a *relaxation* of the selection problem. It encodes only constraints that are
declared policy (``explicit``) or derived from conclusive evidence over the searched order
space (``proven``). Feasible selections of the real problem are therefore a subset of the
model's feasible selections, so maximising the number of selected PRs over the model yields a
valid upper bound — never a claim that a selection is buildable.

Every constraint carries ``provenance``. ``heuristic`` constraints (rankings, hypotheses, and
no-goods from sampled order spaces) are recorded and reported but never added to the certified
model. This module deliberately has no dependency on ``rco.runner``, ``rco.optimization`` or
``rco.git_ops``; it takes plain identities so it can be tested on its own.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from rco.profiling import timed


class RelationSource(Protocol):
    """The declared-relation fields the model consumes (structurally: ``Relations``)."""

    must_include: frozenset[str]
    must_exclude: frozenset[str]
    incompatible: tuple[tuple[str, str], ...]
    dependencies: tuple[tuple[str, str], ...]
    groups: tuple[tuple[str, ...], ...]


class Provenance(StrEnum):
    """Why a constraint is allowed to restrict the certified model.

    ``EXPLICIT`` is declared policy. ``PROVEN`` follows from conclusive evidence whose scope
    covers the declared search space. ``HEURISTIC`` is a hypothesis or a ranking: it is never
    certifying, because treating it as proof can push the bound below the true optimum.
    """

    EXPLICIT = "explicit"
    PROVEN = "proven"
    HEURISTIC = "heuristic"

    @property
    def certifying(self) -> bool:
        return self is not Provenance.HEURISTIC


class BoundStatus(StrEnum):
    """Outcome of one model solve."""

    OPTIMAL = "OPTIMAL"
    INFEASIBLE = "INFEASIBLE"
    UNKNOWN = "UNKNOWN"
    UNAVAILABLE = "UNAVAILABLE"
    MODEL_ERROR = "MODEL_ERROR"


@dataclass(frozen=True, slots=True)
class Constraint:
    """One model constraint plus its provenance and whether it entered the certified model."""

    kind: str
    prs: tuple[str, ...]
    provenance: Provenance
    detail: str = ""
    applied: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "prs": list(self.prs),
            "provenance": str(self.provenance),
            "detail": self.detail,
            "applied": self.applied,
        }


@dataclass(frozen=True, slots=True)
class FailureObservation:
    """One evaluated candidate, reduced to what a no-good derivation needs."""

    ordered_ids: tuple[str, ...]
    conclusive: bool
    reported_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.reported_ids:
            object.__setattr__(self, "reported_ids", self.ordered_ids)


@dataclass(frozen=True, slots=True)
class BoundResult:
    """A structured model result: bound, implied maximal selection, status and constraints."""

    status: BoundStatus
    bound: int | None
    selection: tuple[str, ...] = ()
    constraints: tuple[Constraint, ...] = ()
    solver_status: str = ""
    detail: str = ""
    deterministic_time: float = 0.0

    @property
    def solved(self) -> bool:
        if self.status not in (BoundStatus.OPTIMAL, BoundStatus.INFEASIBLE):
            return False
        return self.bound is not None

    def certified_constraints(self) -> tuple[Constraint, ...]:
        """Constraints that were allowed to restrict the model."""
        return tuple(
            constraint
            for constraint in self.constraints
            if constraint.applied and constraint.provenance.certifying
        )

    def constraints_by_provenance(self) -> dict[str, list[dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = {
            str(Provenance.EXPLICIT): [],
            str(Provenance.PROVEN): [],
            str(Provenance.HEURISTIC): [],
        }
        for constraint in self.constraints:
            grouped[str(constraint.provenance)].append(constraint.to_dict())
        return grouped


# --------------------------------------------------------------------------------------
# Optional dependency
# --------------------------------------------------------------------------------------


def _load_cp_model() -> tuple[Any | None, str]:
    """Import CP-SAT, reporting the reason when it is not usable.

    Returning a reason instead of raising keeps the degradation visible: the caller records it
    in the report and falls back to the matching bound, which is weaker but sound.
    """
    try:
        from ortools.sat.python import cp_model
    except Exception as exc:  # pragma: no cover - exercised through monkeypatch in tests
        return None, f"ortools CP-SAT is not importable ({type(exc).__name__}: {exc})"
    return cp_model, ""


def cp_sat_available() -> bool:
    """Whether a bound can be certified by the constraint model right now."""
    module, _ = _load_cp_model()
    return module is not None


# --------------------------------------------------------------------------------------
# Evidence classification
# --------------------------------------------------------------------------------------


def _ranks(canonical: Sequence[str]) -> dict[str, int]:
    return {pr_id: index for index, pr_id in enumerate(canonical)}


def _positions_ascending(ids: Sequence[str], rank: dict[str, int]) -> bool:
    positions = [rank[pr_id] for pr_id in ids if pr_id in rank]
    return len(positions) == len(ids) and positions == sorted(positions)


def classify_failures(
    observations: Sequence[FailureObservation],
    *,
    canonical: Sequence[str],
    ordering: str,
    limit: int | None = None,
    max_permutations_per_subset: int | None = None,
    max_permutation_size: int | None = None,
    admissible: Callable[[Sequence[str]], bool] | None = None,
) -> tuple[tuple[tuple[str, ...], ...], tuple[tuple[str, ...], ...]]:
    """Split observed failures into proven and heuristic no-goods.

    A no-good is proven when the evidence covers every admissible order in the declared order
    space and every one of those orders failed conclusively. Under ``canonical`` ordering the
    space is the set's canonical order; under ``permutation`` ordering the set must fit
    ``max_permutation_size`` and its factorial within ``max_permutations_per_subset`` and every
    admissible permutation must have been conclusively evaluated. Anything sampled, partial or
    inconclusive is heuristic; inconclusive outcomes are never evidence.
    """
    rank = _ranks(canonical)
    canonical_policy = ordering == "canonical"
    permutation_space = (
        not canonical_policy
        and max_permutations_per_subset is not None
        and max_permutation_size is not None
    )
    seen: set[tuple[str, ...]] = set()
    records: list[tuple[tuple[str, ...], bool]] = []
    by_set: dict[frozenset[str], dict[tuple[str, ...], bool]] = {}
    for observation in observations:
        ids = tuple(observation.ordered_ids)
        if not ids or ids in seen:
            continue
        seen.add(ids)
        conclusive = bool(observation.conclusive)
        records.append((ids, conclusive))
        if permutation_space and all(pr_id in rank for pr_id in ids):
            by_set.setdefault(frozenset(ids), {})[ids] = conclusive

    complete: dict[frozenset[str], tuple[str, ...]] = {}
    if permutation_space:
        for key, evaluated in by_set.items():
            if not 2 <= len(key) <= int(max_permutation_size):
                continue
            if math.factorial(len(key)) > int(max_permutations_per_subset):
                continue
            canonical_ids = tuple(pr_id for pr_id in canonical if pr_id in key)
            space = [
                order
                for order in itertools.permutations(canonical_ids)
                if admissible is None or admissible(order)
            ]
            if space and all(evaluated.get(order) is True for order in space):
                complete[key] = canonical_ids

    proven: list[tuple[str, ...]] = []
    heuristic: list[tuple[str, ...]] = []
    handled: set[frozenset[str]] = set()
    for ids, conclusive in records:
        key = frozenset(ids)
        if key in complete:
            if key not in handled:
                handled.add(key)
                if limit is None or len(proven) < limit:
                    proven.append(complete[key])
            continue
        if not conclusive:
            continue
        certifying = (
            canonical_policy
            and all(pr_id in rank for pr_id in ids)
            and _positions_ascending(ids, rank)
        )
        if not certifying:
            heuristic.append(ids)
        elif limit is None or len(proven) < limit:
            proven.append(ids)
    return tuple(proven), tuple(heuristic)


# --------------------------------------------------------------------------------------
# Model
# --------------------------------------------------------------------------------------


def _constraint(kind: str, prs: Sequence[str], provenance: Provenance, detail: str) -> Constraint:
    return Constraint(kind=kind, prs=tuple(prs), provenance=provenance, detail=detail)


def _structural_constraints(
    candidates: Sequence[str], relations: RelationSource
) -> tuple[list[Constraint], tuple[tuple[str, ...], ...]]:
    """Constraints implied by the declared relations alone (all ``explicit``)."""
    present = set(candidates)
    constraints: list[Constraint] = []
    absent_groups: list[tuple[str, ...]] = []

    for pr_id in sorted(relations.must_include):
        if pr_id in present:
            constraints.append(
                _constraint("must_include", [pr_id], Provenance.EXPLICIT, "declared must-include")
            )
    for pr_id in sorted(relations.must_exclude):
        if pr_id in present:
            constraints.append(
                _constraint("must_exclude", [pr_id], Provenance.EXPLICIT, "declared must-exclude")
            )
    for left, right in relations.incompatible:
        if left in present and right in present:
            constraints.append(
                _constraint(
                    "incompatible",
                    [left, right],
                    Provenance.EXPLICIT,
                    "declared incompatibility",
                )
            )
    for dependent, support in relations.dependencies:
        if dependent not in present:
            continue
        detail = "declared dependency"
        if support not in present:
            detail = f"declared dependency on {support}, which is not selectable"
        constraints.append(
            _constraint("dependency", [dependent, support], Provenance.EXPLICIT, detail)
        )
    for group in relations.groups:
        members = [pr_id for pr_id in group if pr_id in present]
        complete = len(members) == len(group)
        detail = "declared all-or-nothing group"
        if not complete:
            detail = "declared all-or-nothing group with a member that is not selectable"
            absent_groups.append(tuple(members))
        constraints.append(
            _constraint("group", tuple(group), Provenance.EXPLICIT, detail)
        )
    return constraints, tuple(absent_groups)


@timed("solver")
def certified_upper_bound(
    candidates: Sequence[str],
    relations: RelationSource,
    *,
    proven_nogoods: Sequence[Sequence[str]] = (),
    heuristic_nogoods: Sequence[Sequence[str]] = (),
    seed: int = 20260101,
    max_deterministic_time: float = 30.0,
    _search_only_nogoods: Sequence[Sequence[str]] = (),
) -> BoundResult:
    """Solve the relaxed model and return its maximum cardinality.

    The model is a relaxation of the real problem, so the returned value is an upper bound on
    the number of PRs any verified release candidate can contain. It is not a feasible
    selection and the caller must never export it as one.

    Determinism: one search worker, a fixed seed, deterministic branching and a deterministic
    time limit. The second stage fixes the optimum cardinality and minimises the rank weight so
    the implied selection does not depend on the solver's internal tie-breaking.

    ``_search_only_nogoods`` is the private proposal path used by ``propose_selection``:
    the exclusions shape only the returned selection and are never reported as constraints.
    """
    pool = list(dict.fromkeys(candidates))
    constraints, absent_groups = _structural_constraints(pool, relations)
    missing = [
        pr_id for pr_id in sorted(relations.must_include) if pr_id not in set(pool)
    ]
    if missing:
        constraints.append(
            _constraint(
                "must_include_unavailable",
                tuple(missing),
                Provenance.EXPLICIT,
                "a must-include PR is not in the candidate pool",
            )
        )
        return BoundResult(
            status=BoundStatus.INFEASIBLE,
            bound=0,
            constraints=tuple(constraints),
            solver_status="INFEASIBLE",
            detail=f"must-include PRs are not selectable: {missing}",
        )

    for ids in proven_nogoods:
        constraints.append(
            _constraint(
                "nogood",
                tuple(ids),
                Provenance.PROVEN,
                "conclusive failure of this exact subset over the declared order space",
            )
        )
    for ids in heuristic_nogoods:
        constraints.append(
            Constraint(
                kind="nogood",
                prs=tuple(ids),
                provenance=Provenance.HEURISTIC,
                detail=(
                    "failure observed only over sampled orders; not proof over the declared "
                    "order space"
                ),
                applied=False,
            )
        )

    cp_model, reason = _load_cp_model()
    if cp_model is None:
        return BoundResult(
            status=BoundStatus.UNAVAILABLE,
            bound=None,
            constraints=tuple(constraints),
            detail=reason,
        )
    if not pool:
        return BoundResult(
            status=BoundStatus.OPTIMAL,
            bound=0,
            constraints=tuple(constraints),
            solver_status="OPTIMAL",
            detail="the candidate pool is empty",
        )

    rank = {pr_id: index for index, pr_id in enumerate(pool)}
    try:
        model = cp_model.CpModel()
        variables = {pr_id: model.new_bool_var(f"x_{index}") for index, pr_id in enumerate(pool)}

        def add_exact_nogood(ids: Sequence[str]) -> None:
            members = [pr_id for pr_id in ids if pr_id in variables]
            if not members:
                return
            excluded = set(members)
            model.add(
                sum(1 - variables[pr_id] for pr_id in members)
                + sum(variables[pr_id] for pr_id in pool if pr_id not in excluded)
                >= 1
            )
        for constraint in constraints:
            if not constraint.applied:
                continue
            if constraint.kind == "must_include":
                model.add(variables[constraint.prs[0]] == 1)
            elif constraint.kind == "must_exclude":
                model.add(variables[constraint.prs[0]] == 0)
            elif constraint.kind == "incompatible":
                left, right = constraint.prs
                model.add(variables[left] + variables[right] <= 1)
            elif constraint.kind == "dependency":
                dependent, support = constraint.prs
                if support in variables:
                    model.add(variables[dependent] <= variables[support])
                else:
                    model.add(variables[dependent] == 0)
            elif constraint.kind == "group":
                present = [pr_id for pr_id in constraint.prs if pr_id in variables]
                if not present:
                    continue
                indicator = model.new_bool_var(f"g_{constraint.prs[0]}")
                model.add(
                    sum(variables[pr_id] for pr_id in present) == len(present) * indicator
                )
            elif constraint.kind == "nogood":
                add_exact_nogood(constraint.prs)
        for group_members in absent_groups:
            for pr_id in group_members:
                if pr_id in variables:
                    model.add(variables[pr_id] == 0)
        for ids in _search_only_nogoods:
            add_exact_nogood(ids)

        total = sum(variables.values()) if variables else 0
        model.maximize(total)
        solver = cp_model.CpSolver()
        solver.parameters.num_search_workers = 1
        solver.parameters.random_seed = seed
        solver.parameters.randomize_search = False
        solver.parameters.log_search_progress = False
        if max_deterministic_time > 0:
            solver.parameters.max_deterministic_time = max_deterministic_time
        status = solver.solve(model)

        if status == cp_model.OPTIMAL:
            best = int(round(solver.objective_value))
        elif status == cp_model.INFEASIBLE:
            return BoundResult(
                status=BoundStatus.INFEASIBLE,
                bound=0,
                constraints=tuple(constraints),
                solver_status=solver.status_name(status),
                detail="the certified model admits no selection",
                deterministic_time=solver.wall_time,
            )
        else:
            return BoundResult(
                status=BoundStatus.UNKNOWN,
                bound=None,
                constraints=tuple(constraints),
                solver_status=solver.status_name(status),
                detail=(
                    "the model was not solved to optimality; an unproven model value cannot "
                    "certify a bound"
                ),
                deterministic_time=solver.wall_time,
            )

        selection = _canonical_selection(model, variables, cp_model, solver, best, pool, rank)
        return BoundResult(
            status=BoundStatus.OPTIMAL,
            bound=best,
            selection=selection,
            constraints=tuple(constraints),
            solver_status=solver.status_name(status),
            detail=f"{len(constraints)} constraints in the certified model",
            deterministic_time=solver.wall_time,
        )
    except Exception as exc:
        return BoundResult(
            status=BoundStatus.MODEL_ERROR,
            bound=None,
            constraints=tuple(constraints),
            detail=f"CP-SAT model failed ({type(exc).__name__}: {exc})",
        )


def propose_selection(
    candidates: Sequence[str],
    relations: RelationSource,
    *,
    proven_nogoods: Sequence[Sequence[str]] = (),
    heuristic_nogoods: Sequence[Sequence[str]] = (),
    search_only_nogoods: Sequence[Sequence[str]] = (),
    seed: int = 20260101,
    max_deterministic_time: float = 30.0,
) -> BoundResult:
    """Generate a maximal admissible search proposal under separate exclusions.

    ``proven_nogoods`` are the certified relaxation; ``search_only_nogoods`` are exact
    assignment exclusions that shape candidate generation only and are never reported as
    constraints. The returned ``bound`` reflects those exclusions and is not a certified upper
    bound; the caller verifies the returned ``selection`` as a proposal.
    """
    return certified_upper_bound(
        candidates,
        relations,
        proven_nogoods=proven_nogoods,
        heuristic_nogoods=heuristic_nogoods,
        seed=seed,
        max_deterministic_time=max_deterministic_time,
        _search_only_nogoods=search_only_nogoods,
    )


def _canonical_selection(
    model: Any,
    variables: dict[str, Any],
    cp_model: Any,
    solver: Any,
    best: int,
    pool: list[str],
    rank: dict[str, int],
) -> tuple[str, ...]:
    """Fix the optimum cardinality and pick the rank-least selection of that size."""
    if not variables:
        return ()
    try:
        model.add(sum(variables.values()) == best)
        model.minimize(sum(rank[pr_id] * variable for pr_id, variable in variables.items()))
        second = solver.solve(model)
        if second not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            return ()
    except Exception:  # pragma: no cover - defensive: keep the bound, drop the selection
        return ()
    return tuple(pr_id for pr_id in pool if solver.value(variables[pr_id]) == 1)


__all__ = [
    "BoundResult",
    "BoundStatus",
    "Constraint",
    "FailureObservation",
    "Provenance",
    "certified_upper_bound",
    "classify_failures",
    "cp_sat_available",
    "propose_selection",
]
