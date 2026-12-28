"""Run orchestration: snapshot, evaluate, search, re-verify, export, report."""

from __future__ import annotations

import fcntl
import itertools
import shutil
import subprocess
import threading
import time
from asyncio import CancelledError
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import copy_context
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from rco import git_ops, profiling
from rco.admission import Budgets, WorkerRequest, admit
from rco.config import RunConfig, VerificationPolicy, WorkerBudgetConfig
from rco.errors import CheckpointError, RunError
from rco.git_ops import WorktreeAllocator
from rco.models import (
    Candidate,
    Evaluation,
    Outcome,
    PrefixEvidence,
    Snapshot,
    Status,
    utc_now,
)
from rco.optimization import Relations, SearchProgress, SearchResult, search
from rco.profiling import timed
from rco.store import Store, cache_key, prefix_evidence_key, run_key
from rco.verification import BackendUnavailable, Verifier, untrusted_local_refusal

#: Report schema version. Version 2 separates base verification, the historical search verdict,
#: and current release-candidate verification instead of reusing one field for all three.
REPORT_SCHEMA_VERSION = 2


def _utilisation(used: float, budget: float) -> float:
    return used / budget if budget > 0 else 0.0


@dataclass(slots=True)
class EvaluatorStats:
    logical_evaluations: int = 0
    physical_calls: int = 0
    cache_hits: int = 0
    test_executions: int = 0
    git_merges: int = 0
    object_candidates: int = 0
    object_steps: int = 0
    object_fallbacks: int = 0
    object_rechecks: int = 0
    prefix_reuses: int = 0
    prefix_steps_reused: int = 0
    durations_ms: list[int] = field(default_factory=list)
    peak_concurrency: int = 0
    peak_cpu: float = 0.0
    peak_ram_mb: float = 0.0
    peak_disk_mb: float = 0.0
    peak_worker_utilisation: float = 0.0
    peak_cpu_utilisation: float = 0.0
    peak_ram_utilisation: float = 0.0
    peak_disk_utilisation: float = 0.0
    _lock: threading.Lock = field(
        default_factory=threading.Lock, repr=False, compare=False
    )

    @property
    def evaluations(self) -> int:
        return self.physical_calls

    @property
    def physical_evaluations(self) -> int:
        return self.physical_calls

    @property
    def peak_workers(self) -> int:
        return self.peak_concurrency

    @property
    def worker_utilisation(self) -> float:
        return self.peak_worker_utilisation

    @property
    def cpu_utilisation(self) -> float:
        return self.peak_cpu_utilisation

    @property
    def ram_utilisation(self) -> float:
        return self.peak_ram_utilisation

    @property
    def disk_utilisation(self) -> float:
        return self.peak_disk_utilisation

    def record_concurrency(
        self,
        *,
        active: int,
        worker_cap: int,
        cpu: float,
        ram_mb: float,
        disk_mb: float,
        cpu_budget: float,
        ram_budget_mb: float,
        disk_budget_mb: float,
    ) -> None:
        cpu_utilisation = _utilisation(cpu, cpu_budget)
        ram_utilisation = _utilisation(ram_mb, ram_budget_mb)
        disk_utilisation = _utilisation(disk_mb, disk_budget_mb)
        worker_utilisation = _utilisation(active, worker_cap)
        with self._lock:
            self.peak_concurrency = max(self.peak_concurrency, active)
            self.peak_cpu = max(self.peak_cpu, cpu)
            self.peak_ram_mb = max(self.peak_ram_mb, ram_mb)
            self.peak_disk_mb = max(self.peak_disk_mb, disk_mb)
            self.peak_worker_utilisation = max(
                self.peak_worker_utilisation, worker_utilisation
            )
            self.peak_cpu_utilisation = max(
                self.peak_cpu_utilisation, cpu_utilisation
            )
            self.peak_ram_utilisation = max(
                self.peak_ram_utilisation, ram_utilisation
            )
            self.peak_disk_utilisation = max(
                self.peak_disk_utilisation, disk_utilisation
            )

    def record_logical(self, count: int = 1) -> None:
        with self._lock:
            self.logical_evaluations += count

    def record_physical(self, count: int = 1, duration_ms: int | None = None) -> None:
        with self._lock:
            self.physical_calls += count
            if duration_ms is not None:
                self.durations_ms.append(duration_ms)

    def record_cache_hit(self, count: int = 1) -> None:
        with self._lock:
            self.cache_hits += count

    def record_test_executions(self, count: int) -> None:
        with self._lock:
            self.test_executions += count

    def record_git_merges(self, count: int) -> None:
        with self._lock:
            self.git_merges += count

    def record_object_attempt(self, steps: int, recheck: bool = False) -> None:
        with self._lock:
            self.object_candidates += int(steps > 0)
            self.object_steps += steps
            self.object_fallbacks += int(steps == 0)
            self.object_rechecks += int(recheck)

    def record_prefix_reuse(self, steps: int) -> None:
        if steps <= 0:
            return
        with self._lock:
            self.prefix_reuses += 1
            self.prefix_steps_reused += steps


def _evaluate_attempt(
    *,
    candidate: tuple[str, ...],
    worktree: Path,
    attempt: int,
    worker_id: str,
    order_pairs: tuple[tuple[str, str], ...],
    config: RunConfig,
    verifier: Verifier,
    allocator: WorktreeAllocator,
    repo: Path,
    snapshot: Snapshot,
    stats: EvaluatorStats | None,
    prefix_store: Store | None = None,
    reuse_prefixes: bool = True,
    prepared: git_ops.IntegrationResult | None = None,
) -> Evaluation:
    """Integrate and verify one attempt of one requested ordered candidate.

    The only policy implementation: every attempt starts from the pinned base, integrates the
    full order, and under ``incremental`` verifies every intermediate prefix in order before the
    final state. Under ``final`` only the final state is verified. The outcome classification is
    shared by search and final verification because both call this function. Search may reuse a
    recorded ordered prefix for merge computation; independent fresh verification disables that
    shortcut.
    """
    try:
        if prepared is not None:
            integration = prepared
        elif prefix_store is not None and reuse_prefixes:
            integration = git_ops.integrate(
                repo,
                worktree,
                snapshot.base_sha,
                order_pairs,
                snapshot_digest=snapshot.snapshot_digest(),
                prefix_store=prefix_store,
                reuse_prefix=True,
                git_version_value=snapshot.git_version or None,
            )
        else:
            integration = git_ops.integrate(repo, worktree, snapshot.base_sha, order_pairs)
    except (git_ops.GitInterrupted, TimeoutError, subprocess.TimeoutExpired) as exc:
        return Evaluation(
            candidate=Candidate(candidate), outcome=Outcome.INFRASTRUCTURE_FAILURE,
            duration_ms=0, attempt=attempt, detail=f"integration was interrupted: {exc}",
        )
    if stats is not None:
        stats.record_git_merges(integration.merge_count)
        stats.record_prefix_reuse(integration.reused_steps)
    merge_states = tuple(state.to_dict() for state in integration.states)
    if not integration.ok:
        # Only positive conflict evidence makes this MERGE_CONFLICT, which is one of the
        # outcomes allowed to inform a proof. An error or interruption is inconclusive.
        outcome = (
            Outcome.MERGE_CONFLICT
            if integration.status is git_ops.IntegrationStatus.CONFLICT
            else Outcome.INFRASTRUCTURE_FAILURE
        )
        return Evaluation(
            candidate=Candidate(candidate),
            outcome=outcome,
            duration_ms=0,
            attempt=attempt,
            merge_states=merge_states,
            tree_sha=integration.tree_sha,
            result_sha=integration.head_sha,
            detail=integration.detail,
        )

    # Incremental policy additionally requires every *intermediate* prefix to pass the gates.
    # The final state is verified once, below, on the candidate's own worktree.
    if config.verification.policy is VerificationPolicy.INCREMENTAL:
        prefix_ids: list[str] = []
        evidence_identity = config.evidence_identity()
        prefix_evidence_enabled = (
            prefix_store is not None
            and reuse_prefixes
            and config.backend_pinned_image()
        )
        snapshot_digest = snapshot.snapshot_digest()
        version = snapshot.git_version or git_ops.git_version(repo)
        for state in integration.states[:-1]:
            prefix_ids.append(str(state.pr_id))
            prefix_heads = tuple(head for _, head in order_pairs[: len(prefix_ids)])
            prefix_key = git_ops.prefix_key(
                snapshot_digest,
                prefix_heads,
                base_sha=snapshot.base_sha,
                git_version=version,
                integration_semantics=git_ops.DEFAULT_INTEGRATION_SEMANTICS,
            )
            evidence_key = prefix_evidence_key(
                snapshot_digest=snapshot_digest,
                ordered_ids=prefix_ids,
                evidence_identity=evidence_identity,
                prefix_key=prefix_key,
                tree=state.tree,
                attempt=attempt,
            )
            if not state.commit:
                if prefix_store is not None and reuse_prefixes:
                    prefix_store.invalidate_prefix_evidence(prefix_key)
                return Evaluation(
                    candidate=Candidate(candidate),
                    outcome=Outcome.INFRASTRUCTURE_FAILURE,
                    duration_ms=0,
                    attempt=attempt,
                    merge_states=merge_states,
                    tree_sha=state.tree,
                    result_sha=state.commit,
                    detail=(
                        f"incremental policy: prefix {tuple(prefix_ids)} at step "
                        f"{state.step} has no resolvable commit; the prefix cannot be verified"
                    ),
                    failed_prefix=tuple(prefix_ids),
                    failed_prefix_step=state.step,
                )
            cached = None
            if prefix_evidence_enabled:
                cached = prefix_store.get_prefix_evidence(
                    evidence_key,
                    prefix_key=prefix_key,
                    tree=state.tree,
                    repo=repo,
                )
            if cached is not None and cached.outcome is Outcome.PASS:
                continue
            if cached is not None:
                prefix_store.invalidate_prefix_evidence(prefix_key)
            prefix_worktree = allocator.allocate(
                "prefix",
                worker_id=worker_id,
                attempt=attempt,
                discriminator=f"{','.join(candidate) or 'base'}-step{state.step}",
            )
            try:
                if prefix_worktree.exists():
                    git_ops.remove_worktree(repo, prefix_worktree)
                git_ops.create_worktree(repo, str(state.commit), prefix_worktree)
                try:
                    gate = verifier.verify(prefix_worktree)
                except (TimeoutError, subprocess.TimeoutExpired) as exc:
                    return Evaluation(
                        candidate=Candidate(candidate), outcome=Outcome.INFRASTRUCTURE_FAILURE,
                        duration_ms=0, attempt=attempt, merge_states=merge_states,
                        detail=(
                            f"verification was interrupted at prefix {tuple(prefix_ids)}: {exc}"
                        ),
                        failed_prefix=tuple(prefix_ids), failed_prefix_step=state.step,
                    )
            finally:
                git_ops.remove_worktree(repo, prefix_worktree)
            if stats is not None:
                stats.record_test_executions(len(gate.steps))
            if gate.outcome is not Outcome.PASS:
                if prefix_store is not None and reuse_prefixes:
                    prefix_store.invalidate_prefix_evidence(prefix_key)
                # The candidate stays the requested order; the failing prefix is separate
                # evidence with its own tree, so nothing downstream thinks (1,2) was asked
                # about when (1,2,3) was.
                return Evaluation(
                    candidate=Candidate(candidate),
                    outcome=gate.outcome,
                    duration_ms=gate.duration_ms,
                    attempt=attempt,
                    merge_states=merge_states,
                    steps=gate.steps,
                    tree_sha=state.tree,
                    result_sha=state.commit,
                    detail=(
                        f"incremental policy: prefix {tuple(prefix_ids)} at step "
                        f"{state.step} failed: {gate.detail}"
                    ),
                    failed_prefix=tuple(prefix_ids),
                    failed_prefix_step=state.step,
                )
            if prefix_evidence_enabled:
                prefix_store.save_prefix_evidence(
                    PrefixEvidence(
                        key=evidence_key,
                        prefix_key=prefix_key,
                        snapshot_digest=snapshot_digest,
                        commit=state.commit,
                        tree=state.tree,
                        ordered_ids=tuple(prefix_ids),
                        outcome=gate.outcome,
                        steps=gate.steps,
                        detail=gate.detail,
                        duration_ms=gate.duration_ms,
                        repo_path=str(repo.resolve()),
                    ),
                    repo,
                )

    try:
        gate = verifier.verify(worktree)
    except (TimeoutError, subprocess.TimeoutExpired) as exc:
        return Evaluation(
            candidate=Candidate(candidate), outcome=Outcome.INFRASTRUCTURE_FAILURE,
            duration_ms=0, attempt=attempt, merge_states=merge_states,
            tree_sha=integration.tree_sha, result_sha=integration.head_sha,
            detail=f"verification was interrupted: {exc}",
        )
    if stats is not None:
        stats.record_test_executions(len(gate.steps))
    return Evaluation(
        candidate=Candidate(candidate),
        outcome=gate.outcome,
        duration_ms=gate.duration_ms,
        attempt=attempt,
        merge_states=merge_states,
        steps=gate.steps,
        tree_sha=integration.tree_sha,
        result_sha=integration.head_sha,
        detail=gate.detail,
    )


def evaluate_candidate(
    *,
    repo: Path,
    snapshot: Snapshot,
    config: RunConfig,
    verifier: Verifier,
    allocator: WorktreeAllocator,
    order: tuple[str, ...],
    expected_tree: str | None = None,
    keep_worktrees: bool | None = None,
    stats: EvaluatorStats | None = None,
    prefix_store: Store | None = None,
    reuse_prefixes: bool = True,
) -> Evaluation:
    """The single evaluation pipeline for search and final independent verification.

    Takes the requested order, pinned snapshot, verification policy, attempt count and a
    ``WorktreeAllocator``. Nothing here reads or writes the evidence cache: search wraps this in
    ``CandidateEvaluator`` (which owns the cache), and final verification calls it directly, so
    both paths integrate from the pinned base and enforce exactly the same policy. Under
    ``incremental`` every prefix and the final state are verified in every attempt; under
    ``final`` only the final state is verified in every attempt. Differing outcomes across
    attempts are ``FLAKY``.

    ``expected_tree`` is the integration tree recorded for the candidate during search, when one
    is available. A fresh ``PASS`` whose tree differs from it is classified ``UNRESOLVED``: the
    verified commit is not the commit that was searched, so it must not be exported.
    """
    order = tuple(order)
    keep = config.verification.retain_worktree if keep_worktrees is None else keep_worktrees
    by_id = snapshot.by_id
    order_pairs = tuple((pr_id, by_id[pr_id].sha) for pr_id in order)
    attempts = config.verification.attempts
    outcomes: list[Evaluation] = []

    worker_id = allocator.current_worker_id()
    candidate_discriminator = ",".join(order) or "base"
    use_objects = (
        config.optimization.object_integration and bool(order)
        and prefix_store is not None and reuse_prefixes
        and config.verification.policy is VerificationPolicy.FINAL
    )

    def run_attempt(
        prepared: git_ops.IntegrationResult | None, attempt: int, worktree: Path
    ) -> Evaluation:
        start = prepared.head_sha if prepared else snapshot.base_sha
        git_ops.create_worktree(repo, start, worktree)
        return _evaluate_attempt(
            candidate=order, worktree=worktree, attempt=attempt, worker_id=worker_id,
            order_pairs=order_pairs, config=config, verifier=verifier, allocator=allocator,
            repo=repo, snapshot=snapshot, stats=stats, prefix_store=prefix_store,
            reuse_prefixes=reuse_prefixes and not use_objects, prepared=prepared,
        )

    for attempt in range(1, attempts + 1):
        worktree = allocator.allocate(
            "cand",
            worker_id=worker_id,
            attempt=attempt,
            discriminator=candidate_discriminator,
        )
        try:
            if worktree.exists():
                git_ops.remove_worktree(repo, worktree)
            prepared = None
            if use_objects:
                try:
                    prepared = git_ops.integrate_objects(
                        repo, worktree, snapshot.base_sha, order_pairs
                    )
                except git_ops.GitInterrupted as exc:
                    outcomes.append(Evaluation(
                        Candidate(order), Outcome.INFRASTRUCTURE_FAILURE, 0,
                        attempt=attempt, detail=f"object integration interrupted: {exc}",
                    ))
                    continue
            current = run_attempt(prepared, attempt, worktree)
            recheck = prepared is not None and current.conclusive_failure
            if use_objects and stats is not None:
                stats.record_object_attempt(len(order) if prepared else 0, recheck)
            if recheck:
                # Different checkout semantics must never manufacture a proof. Confirm
                # negative evidence with normal Git and gates from the pinned base.
                git_ops.remove_worktree(repo, worktree)
                confirmed = run_attempt(None, attempt, worktree)
                if (current.outcome, current.result_sha, current.tree_sha) != (
                    confirmed.outcome, confirmed.result_sha, confirmed.tree_sha
                ):
                    current = replace(
                        confirmed, outcome=Outcome.UNRESOLVED,
                        detail="object preview and worktree recheck disagree",
                    )
                else:
                    current = confirmed
        except BaseException:
            git_ops.remove_worktree(repo, worktree)
            raise
        else:
            if not keep:
                git_ops.remove_worktree(repo, worktree)
        if current.outcome is Outcome.PASS and not (current.result_sha and current.tree_sha):
            # Export needs a commit and a tree to point at; a PASS without both provable is
            # unresolved rather than a release candidate.
            current = replace(
                current,
                outcome=Outcome.UNRESOLVED,
                detail=(
                    "verification returned PASS without a resolvable commit and tree "
                    f"(commit={current.result_sha or 'missing'}, "
                    f"tree={current.tree_sha or 'missing'}); the result cannot be exported"
                ),
            )
        if (
            expected_tree is not None
            and current.outcome is Outcome.PASS
            and current.tree_sha != expected_tree
        ):
            current = replace(
                current,
                outcome=Outcome.UNRESOLVED,
                detail=(
                    f"fresh verification produced tree {current.tree_sha or 'unknown'} but "
                    "search recorded tree "
                    f"{expected_tree}; the verified commit is not the commit that was "
                    "searched, so the result is unresolved and cannot be exported"
                ),
            )
        outcomes.append(current)

    last = outcomes[-1]
    attempt_outcomes = tuple(str(item.outcome) for item in outcomes)
    # Same failure label can mask different failing steps. Such a prefix is not stable.
    unstable_prefix = config.optimization.prefix_pruning and last.conclusive_failure and any(
        (item.failed_prefix, item.failed_prefix_step, item.result_sha, item.tree_sha,
         len(item.merge_states)) != (
            last.failed_prefix, last.failed_prefix_step, last.result_sha, last.tree_sha,
            len(last.merge_states),
        ) for item in outcomes
    )
    if unstable_prefix or len(set(attempt_outcomes)) > 1:
        return Evaluation(
            candidate=last.candidate,
            outcome=Outcome.FLAKY,
            duration_ms=last.duration_ms,
            attempt=len(outcomes),
            merge_states=last.merge_states,
            steps=last.steps,
            tree_sha=last.tree_sha,
            result_sha=last.result_sha,
            detail=(
                f"inconsistent outcomes across {len(outcomes)} attempts: "
                f"{list(attempt_outcomes)}"
            ),
            attempt_outcomes=attempt_outcomes,
        )
    return replace(last, attempt_outcomes=attempt_outcomes)


class CandidateEvaluator:
    """Integrate and verify one ordered candidate, with a scoped evidence cache."""

    def __init__(
        self,
        *,
        snapshot: Snapshot,
        config: RunConfig,
        store: Store,
        verifier: Verifier,
        work_root: Path,
        keep_worktrees: bool = False,
    ) -> None:
        self.snapshot = snapshot
        self.config = config
        self.store = store
        self.verifier = verifier
        self.repo = Path(snapshot.repo_path)
        self.work_root = work_root
        self.keep_worktrees = keep_worktrees
        self.snapshot_digest = snapshot.snapshot_digest()
        self.stats = EvaluatorStats()
        self._allocator = WorktreeAllocator(
            work_root,
            run_id=run_key(self.snapshot_digest, config.resume_digest()),
        )

    # -- cache ------------------------------------------------------------------------

    def key_for(self, candidate: tuple[str, ...]) -> str:
        return cache_key(
            snapshot_digest=self.snapshot_digest,
            candidate_key=Candidate(candidate).key(),
            ordering=str(self.config.optimization.ordering),
            policy=str(self.config.verification.policy),
            environment_digest=self.config.environment_digest(),
        )

    @property
    def evidence_reusable(self) -> bool:
        """Whether persisted verdicts may be read at all under this configuration.

        An unpinned container image is a mutable reference. The cache key still derives from it,
        so two runs of the same tag collide -- and inheriting a verdict about a different image is
        worse than re-verifying. Reuse is refused; the run re-executes and the report says why.
        """
        return self.config.backend_pinned_image()

    # -- evaluation -------------------------------------------------------------------

    def __call__(self, candidate: tuple[str, ...]) -> Evaluation:
        self.stats.record_logical()
        key = self.key_for(candidate)
        cached = self.store.get_evaluation(key) if self.evidence_reusable else None
        if cached is not None:
            # ``replace`` rather than a field list: a verdict that is rebuilt by naming its fields
            # loses every field the rebuild does not mention, and a new field would vanish here
            # silently. Only what the wrapper actually changes is overridden.
            replacement = replace(cached, duration_ms=0, from_cache=True)
            self.stats.record_cache_hit()
            return replacement

        started = time.monotonic()
        evaluation = replace(
            self._evaluate_fresh(candidate),
            duration_ms=int((time.monotonic() - started) * 1000),
            from_cache=False,
        )
        self.stats.record_physical(duration_ms=evaluation.duration_ms)
        if evaluation.outcome is Outcome.PASS or evaluation.conclusive_failure:
            self.store.put_evaluation(key, self.snapshot_digest, evaluation)
        return evaluation

    def _evaluate_fresh(self, candidate: tuple[str, ...]) -> Evaluation:
        # Cache-independent evaluation of one candidate: the same pipeline final verification
        # uses, so a verdict recorded during search cannot have been produced by a laxer policy.
        return evaluate_candidate(
            repo=self.repo,
            snapshot=self.snapshot,
            config=self.config,
            verifier=self.verifier,
            allocator=self._allocator,
            order=candidate,
            keep_worktrees=self.keep_worktrees,
            stats=self.stats,
            prefix_store=self.store,
            reuse_prefixes=True,
        )


class AdmissionGate:
    """Thread-safe admission gate backed by the pure admission controller.

    A worker is admitted only if :func:`rco.admission.admit` accepts its request alongside the
    currently active requests, and it releases its slot when the evaluation completes. The gate
    never reads host resources; it enforces the declared worker budget from ``RunConfig``.
    """

    def __init__(
        self, worker_budget: WorkerBudgetConfig, stats: EvaluatorStats
    ) -> None:
        self.stats = stats
        self.budgets = Budgets(
            worker_cap=worker_budget.worker_cap,
            total_cpu=worker_budget.total_cpu,
            total_ram_mb=worker_budget.total_ram_mb,
            total_disk_mb=worker_budget.disk_budget_mb,
        )
        self._template = {
            "cpu": worker_budget.cpu_per_worker,
            "ram_mb": worker_budget.ram_mb_per_worker,
            "disk_mb": worker_budget.disk_budget_mb / worker_budget.worker_cap,
        }
        self._active: dict[str, WorkerRequest] = {}
        self._condition = threading.Condition()

    @contextmanager
    def admitted(self, worker_id: str) -> Iterator[None]:
        request = WorkerRequest(worker_id=worker_id, **self._template)
        with self._condition:
            while True:
                active = tuple(self._active.values())
                if request in admit(self.budgets, (*active, request)):
                    self._active[worker_id] = request
                    self.stats.record_concurrency(
                        active=len(self._active),
                        worker_cap=self.budgets.worker_cap,
                        cpu=sum(item.cpu for item in self._active.values()),
                        ram_mb=sum(item.ram_mb for item in self._active.values()),
                        disk_mb=sum(item.disk_mb for item in self._active.values()),
                        cpu_budget=self.budgets.total_cpu,
                        ram_budget_mb=self.budgets.total_ram_mb,
                        disk_budget_mb=self.budgets.total_disk_mb,
                    )
                    break
                self._condition.wait()
        try:
            yield
        finally:
            with self._condition:
                self._active.pop(worker_id, None)
                self._condition.notify_all()


class BatchEvaluator:
    """Deterministic batch wrapper.

    Candidates are submitted in a fixed order and their results are returned in that same
    order, so worker completion order can never influence search decisions.
    """

    def __init__(
        self,
        inner: CandidateEvaluator,
        workers: int,
        *,
        worker_budget: WorkerBudgetConfig | None = None,
    ) -> None:
        self.inner = inner
        self.workers = max(1, workers)
        config = getattr(inner, "config", None)
        if worker_budget is None:
            worker_budget = (
                config.worker_budget
                if config is not None and hasattr(config, "worker_budget")
                else RunConfig().worker_budget
            )
        stats = getattr(inner, "stats", None)
        self.gate = AdmissionGate(
            worker_budget, stats if stats is not None else EvaluatorStats()
        )
        self._worker_ids = itertools.count()

    def __call__(self, candidate: tuple[str, ...]) -> Evaluation:
        with self.gate.admitted(f"worker-{next(self._worker_ids)}"):
            return self.inner(candidate)

    def _run_admitted(self, worker_id: str, item: tuple[str, ...]) -> Evaluation:
        with self.gate.admitted(worker_id):
            return self.inner(item)

    def map(self, candidates: list[tuple[str, ...]]) -> list[Evaluation]:
        # Single-flight: an order key appears at most once in flight, however many submitted
        # candidates named it, and every occurrence still receives that order's result.
        unique = list(dict.fromkeys(candidates))
        if not unique:
            return []
        duplicates = len(candidates) - len(unique)
        if duplicates:
            self.inner.stats.record_logical(duplicates)
        with self.inner._allocator.scope() as scope:
            try:
                if self.workers == 1 or len(unique) <= 1:
                    evaluated = {
                        item: self._run_admitted(f"worker-{next(self._worker_ids)}", item)
                        for item in unique
                    }
                else:
                    pool = ThreadPoolExecutor(max_workers=self.workers)
                    futures: dict = {}
                    try:
                        submissions = [
                            (item, f"worker-{next(self._worker_ids)}") for item in unique
                        ]
                        futures = {
                            item: pool.submit(
                                copy_context().run, self._run_admitted, worker_id, item
                            )
                            for item, worker_id in submissions
                        }
                        evaluated = {
                            item: future.result() for item, future in futures.items()
                        }
                    except BaseException:
                        for future in futures.values():
                            future.cancel()
                        raise
                    finally:
                        pool.shutdown(wait=True, cancel_futures=True)
            except BaseException:
                self.inner._allocator.cleanup(scope, self.inner.repo)
                raise
        return [evaluated[item] for item in candidates]


@timed("base")
def verify_base(
    *, repo: Path, snapshot: Snapshot, config: RunConfig, verifier: Verifier, work_root: Path
) -> Evaluation:
    """The base commit must pass every declared attempt; a failing base blocks optimization.

    Uses the same ``evaluate_candidate`` pipeline as candidates, with the empty order: a fresh
    worktree from the pinned base per attempt, the same gate commands and classification, and
    the same attempt aggregation. ``verification.attempts > 1`` therefore detects a flaky base
    (disagreeing outcomes -> ``FLAKY``) instead of starting optimisation from evidence that did
    not reproduce. Each attempt gets its own disposable worktree; none is left behind.
    """
    return evaluate_candidate(
        repo=repo,
        snapshot=snapshot,
        config=config,
        verifier=verifier,
        allocator=WorktreeAllocator(
            work_root,
            namespace="base-",
            run_id=run_key(snapshot.snapshot_digest(), config.resume_digest()),
        ),
        order=(),
        keep_worktrees=False,
    )


# --------------------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------------------


def build_report(
    *,
    snapshot: Snapshot,
    config: RunConfig,
    result: SearchResult,
    base_evaluation: Evaluation,
    evaluator_stats: EvaluatorStats,
    relations: Relations,
    elapsed_seconds: float,
    fresh: Evaluation | None,
    exported_ref: str | None,
    config_path: str | None,
    original_search: dict[str, Any] | None = None,
    final_verification: dict[str, Any] | None = None,
) -> dict[str, Any]:
    selected = list(result.selected)
    selected_set = set(selected)
    notes = list(result.notes)
    if config.optimization.ordering.value == "permutation":
        notes.append(
            "permutation ordering explored at most "
            f"{config.optimization.max_permutations_per_subset} unique orders per subset "
            "lazily (larger subsets are not degraded to canonical-only); any optimality claim "
            "is exact over the attempted order space, not over all permutations"
        )
    excluded = [
        {
            "id": pr.id,
            "ref": pr.ref,
            "reason": _exclusion_reason(pr.id, selected_set, relations),
        }
        for pr in snapshot.prs
        if pr.id not in selected_set
    ]
    report = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "generated_at": utc_now(),
        "repository": {
            "identity": snapshot.repo_identity,
            "path": snapshot.repo_path,
            "base_ref": snapshot.base_ref,
            "base_sha": snapshot.base_sha,
            "git_version": snapshot.git_version,
            "config_path": config_path,
            "provider": config.repository.provider,
        },
        "snapshot": {
            "digest": snapshot.snapshot_digest(),
            "created_at": snapshot.created_at,
            "total_open_prs": snapshot.total_open_prs,
            "eligible_prs": len(snapshot.prs),
            "ineligible": [item.to_dict() for item in snapshot.excluded],
        },
        "policies": {
            "verification": str(config.verification.policy),
            "ordering": str(config.optimization.ordering),
            "mode": str(config.optimization.mode),
            "seed": config.optimization.seed,
        },
        "identity": {
            "config_digest": config.config_digest(),
            "environment_digest": config.environment_digest(),
            "verification_image": config.verification.image,
            "verification_image_digest": config.verification.image_digest,
            "verification_commands": {
                "setup": config.verification.setup,
                "build": config.verification.build,
                "test": config.verification.test,
            },
            # The full contract a stored verdict must match, with secret values hashed. Publishing
            # it makes "why did this not hit the cache" answerable from the report alone.
            "evidence": config.evidence_identity(),
        },
        "base_verification": {
            "outcome": str(base_evaluation.outcome),
            "detail": base_evaluation.detail,
            "attempts": config.verification.attempts,
            "attempt_outcomes": list(getattr(base_evaluation, "attempt_outcomes", ()) or ()),
            "coverage": _gate_coverage(getattr(base_evaluation, "steps", ())),
            "coverage_level": _coverage_level(getattr(base_evaluation, "steps", ())),
        },
        "search": {
            "status": str(result.status),
            "optimization_status": str(result.status),
            "lower_bound": result.lower_bound,
            "upper_bound": result.upper_bound,
            "certified_absolute_gap": result.certified_gap,
            "optimality_gap_percent": result.relative_gap_percent,
            "certified_relative_gap_percent": result.relative_gap_percent,
            "gaps": _gap_block(result),
            "reason": result.reason,
            "notes": notes,
            "proofs": result.proofs,
            # Heuristic interaction graph summary: ranking/diagnostic evidence only.
            "interaction_graph": result.interaction_graph,
            "adaptive": result.adaptive,
            **({"mcts": result.mcts} if result.mcts else {}),
            "budget_exhausted": result.exhausted,
            "deadline_reached": bool(getattr(result, "deadline_reached", False)),
            "stop_reason": getattr(result, "stop_reason", ""),
            "attempted_orders": result.attempted_orders,
            "theoretical_orders": result.theoretical_orders,
            "order_space_truncated": result.order_space_truncated,
            "truncated": result.truncated,
            "order_space": result.order_space.to_dict(),
            "evaluation_budget": config.optimization.max_evaluations,
            "evaluations_spent": result.evaluations,
            "bound": _bound_block(result, relations),
            "original": original_search
            or {
                "status": str(result.status),
                "lower_bound": result.lower_bound,
                "upper_bound": result.upper_bound,
                "selected": selected,
            },
        },
        "accounting": {
            "profile": profiling.report(),
            # Logical reservations: every attempted ordered candidate, including cache hits
            # and checkpoint replays. This is the budgeted quantity.
            "candidate_evaluations": result.evaluations,
            # Calls that actually executed the evaluator.
            "physical_evaluations": getattr(evaluator_stats, "evaluations", 0),
            "logical_evaluations": result.evaluations,
            "physical_calls": getattr(evaluator_stats, "evaluations", 0),
            "cache_hits": evaluator_stats.cache_hits,
            "replayed": result.replayed,
            "test_executions": evaluator_stats.test_executions,
            "git_merges": evaluator_stats.git_merges,
            "object_candidates": getattr(evaluator_stats, "object_candidates", 0),
            "object_steps": getattr(evaluator_stats, "object_steps", 0),
            "object_fallbacks": getattr(evaluator_stats, "object_fallbacks", 0),
            "object_rechecks": getattr(evaluator_stats, "object_rechecks", 0),
            "orders_pruned": sum(
                p["pruned"] for p in result.proofs if p.get("kind") == "ordered_prefix"
            ),
            "prefix_reuses": getattr(evaluator_stats, "prefix_reuses", 0),
            "prefix_steps_reused": getattr(evaluator_stats, "prefix_steps_reused", 0),
            "elapsed_seconds": round(elapsed_seconds, 3),
            "worker_cap": config.worker_budget.worker_cap,
            "peak_concurrency": getattr(evaluator_stats, "peak_concurrency", 0),
            "peak_workers": getattr(evaluator_stats, "peak_concurrency", 0),
            "worker_utilisation": round(
                getattr(evaluator_stats, "peak_worker_utilisation", 0.0), 4
            ),
            "cpu_utilisation": round(
                getattr(evaluator_stats, "peak_cpu_utilisation", 0.0), 4
            ),
            "ram_utilisation": round(
                getattr(evaluator_stats, "peak_ram_utilisation", 0.0), 4
            ),
            "disk_utilisation": round(
                getattr(evaluator_stats, "peak_disk_utilisation", 0.0), 4
            ),
            "peak_cpu": getattr(evaluator_stats, "peak_cpu", 0.0),
            "peak_ram_mb": getattr(evaluator_stats, "peak_ram_mb", 0.0),
            "peak_disk_mb": getattr(evaluator_stats, "peak_disk_mb", 0.0),
        },
        "search_verdict": (
            str(result.incumbent.outcome) if result.incumbent is not None else "NOT_RUN"
        ),
        "verification_result": str(fresh.outcome) if fresh is not None else "NOT_RUN",
        "selected_count": len(selected),
        "selected_prs": selected,
        "merge_order": selected,
        "excluded_prs": excluded,
        "release_candidate": None,
        "exported_ref": exported_ref,
        "export": None,
        "final_verification": final_verification
        or {
            "budget": config.verification.final_verification_budget,
            "attempted": 0,
            "exhausted": False,
            "fallback": False,
            "attempts": [],
            "contradicted": [],
            "quarantine_lifted": [],
            "verified": False,
            "selected": [],
        },
    }
    if fresh is not None and fresh.outcome is Outcome.PASS:
        coverage = _gate_coverage(fresh.steps)
        level = _coverage_level(fresh.steps)
        if exported_ref:
            report["export"] = {
                "ref": exported_ref,
                "commit_sha": fresh.result_sha,
                "tree_sha": fresh.tree_sha,
                "order": list(fresh.candidate.ordered_ids),
                "snapshot_digest": snapshot.snapshot_digest(),
                "evidence_identity": config.evidence_identity(),
                "local_reference": True,
                "published": False,
                "note": (
                    "This export is a local Git reference, not a publication; nothing was "
                    "pushed or published."
                ),
            }
        report["release_candidate"] = {
            "verified": True,
            "fresh_verification": True,
            "result_sha": fresh.result_sha,
            "tree_sha": fresh.tree_sha,
            "merge_order": list(fresh.candidate.ordered_ids),
            "duration_ms": fresh.duration_ms,
            # Which acceptance categories actually ran, so a build-only pass cannot be read as
            # "tested". ``verified`` means the explicit acceptance gates passed; the level says
            # how strong that evidence is.
            "coverage": coverage,
            "coverage_level": level,
            "tested": coverage["test"],
        }
    elif result.incumbent is not None:
        # Keep the classification reason: "did not pass" cannot be acted on, and a reader has
        # to be able to tell a failing gate from an infrastructure error.
        report["release_candidate"] = {
            "verified": False,
            "fresh_verification": False,
            "reason": "the selected candidate did not pass independent re-verification",
            "outcome": str(fresh.outcome) if fresh is not None else None,
            "detail": fresh.detail if fresh is not None else "",
        }
    return report


def _gate_coverage(steps: Sequence[Any]) -> dict[str, bool]:
    """Which gate categories actually executed, derived from the recorded steps."""
    ran = {getattr(step, "category", "") for step in steps}
    return {category: category in ran for category in ("setup", "build", "test")}


def _coverage_level(steps: Sequence[Any]) -> str:
    """``tested`` (a test gate ran), ``build-verified`` (build only) or ``none``."""
    coverage = _gate_coverage(steps)
    if coverage["test"]:
        return "tested"
    if coverage["build"]:
        return "build-verified"
    return "none"


def _bound_block(result: SearchResult, relations: Relations) -> dict[str, Any]:
    """Report how the certified upper bound was produced, additively.

    Keys are stable: an older consumer reads ``upper_bound`` as before, and the provenance
    lives under ``search.bound``. When the search did not record a bound (for example a run
    that stopped before the search), the block says so rather than inventing a source.
    """
    assessment = result.bound
    if assessment is None:
        return {
            "source": None,
            "value": result.upper_bound,
            "relaxed": True,
            "degraded": False,
            "solver_status": "",
            "detail": "no bound assessment was recorded by this search",
            "constraints": [],
            "constraints_by_provenance": {"explicit": [], "proven": [], "heuristic": []},
            "certified_constraint_count": 0,
            "heuristic_constraint_count": 0,
            "declared_relations": _declared_relations(relations),
        }
    payload = assessment.to_dict(relations=relations)
    payload["value"] = result.upper_bound
    return payload


def _declared_relations(relations: Relations) -> dict[str, Any]:
    return {
        "must_include": sorted(relations.must_include),
        "must_exclude": sorted(relations.must_exclude),
        "incompatible": [list(pair) for pair in relations.incompatible],
        "dependencies": [list(pair) for pair in relations.dependencies],
        "groups": [list(group) for group in relations.groups],
    }


def _exclusion_reason(pr_id: str, selected: set[str], relations: Relations) -> str:
    if pr_id in selected:
        return "selected"
    if pr_id in relations.must_exclude:
        return "explicit exclusion"
    for left, right in relations.incompatible:
        if pr_id in (left, right) and ({left, right} & selected):
            other = right if pr_id == left else left
            return f"declared incompatibility with {other}"
    for dependent, support in relations.dependencies:
        if pr_id == dependent and support not in selected:
            return f"depends on {support}, which is not selected"
    return "no verified candidate including this PR within the evaluated budget"


# --------------------------------------------------------------------------------------
# Markdown rendering
# --------------------------------------------------------------------------------------


def _gap_block(result: SearchResult) -> dict[str, Any]:
    """Separate the certified gap from what is only an estimate.

    ``docs/06-runtime-state.md`` requires estimated gaps, certified bounds and external oracle
    gaps to stay distinguishable, because they are different claims and one number invites
    reading an estimate as proof.

    The distinction drawn here is whether the bound is *informed* by anything. A bound of
    ``K`` -- the candidate count -- is still a sound upper bound, which ``docs/06`` explicitly
    allows, but no constraint justified it: it says only "nothing is excluded", and the gap it
    leaves is the search's remaining room to improve. That is reported as ``estimated``, with
    ``upper_bound_is_certifying`` true because the bound itself is not wrong. A bound that
    excludes candidates by declared or proven constraints is genuinely informed, and its gap is
    certified with no estimate alongside it.

    ``external_oracle`` is always ``None`` here: RCO runs blind by design, so no reference
    optimum is consulted. Benchmark adapters (M3) fill it, on the oracle-aware track only.
    """
    upper, lower = result.upper_bound, result.lower_bound
    block = result.bound
    constraints = block.certified_constraint_count if block is not None else 0
    informed = constraints > 0 or (block is not None and block.degraded)
    gap = max(upper - lower, 0)
    estimated = gap if upper > 0 and not informed else None
    return {
        "certified": result.certified_gap,
        "certified_relative_percent": result.relative_gap_percent,
        "estimated": estimated,
        "estimated_relative_percent": (
            round(100.0 * estimated / upper, 4) if estimated is not None and upper > 0 else None
        ),
        "external_oracle": None,
        # The bound is sound either way; this flag says whether constraints informed it.
        "upper_bound_is_certifying": True,
        "upper_bound_is_informed": informed,
        "certifying_constraint_count": constraints,
    }


def _estimate_rows(search_block: dict[str, Any]) -> list[str]:
    """Render the estimated gap only when no constraint informed the bound.

    When declared or proven constraints produced the bound, the certified row already carries
    the whole claim; repeating the same number as an estimate would read as a second opinion.
    """
    gaps = search_block.get("gaps") or {}
    if gaps.get("upper_bound_is_informed") or gaps.get("estimated") is None:
        return []
    return [
        f"| estimated gap | {gaps['estimated']} "
        f"({gaps.get('estimated_relative_percent')} %) — no declared or proven constraint "
        "narrowed the bound, so this is remaining room, not a proof |"
    ]


def _bound_source_line(search_block: dict[str, Any]) -> str:
    """One-line provenance for the bound row, tolerant of reports without a bound block."""
    block = search_block.get("bound") or {}
    source = block.get("source")
    if not source:
        return "source not recorded"
    parts = [f"source: {source}"]
    if block.get("degraded"):
        parts.append("degraded to matching")
    counts = block.get("certified_constraint_count")
    if counts is not None:
        heuristic = block.get("heuristic_constraint_count") or 0
        parts.append(f"{counts} certified, {heuristic} heuristic constraint(s)")
    return ", ".join(parts)


def render_markdown(report: dict[str, Any]) -> str:
    search_block = report["search"]
    lines = [
        f"# RCO report — {report['repository']['identity']}",
        "",
        f"- base: `{report['repository']['base_ref']}` @ `{report['repository']['base_sha'][:12]}`",
        f"- provider: `{report['repository'].get('provider', 'local')}`",
        f"- verification policy: `{report['policies']['verification']}`",
        f"- ordering policy: `{report['policies']['ordering']}`",
        f"- mode: `{report['policies']['mode']}`",
        f"- snapshot digest: `{report['snapshot']['digest'][:16]}`",
        "",
        "## Result",
        "",
        "| field | value |",
        "| --- | --- |",
        f"| status | **{search_block['status']}** |",
        f"| selected | {report['selected_count']} of "
        f"{report['snapshot']['eligible_prs']} eligible |",
        f"| lower bound | {search_block['lower_bound']} |",
        f"| upper bound | {search_block['upper_bound']} "
        f"({_bound_source_line(search_block)}) |",
        f"| certified gap | {search_block['certified_absolute_gap']}"
        f" ({search_block['certified_relative_gap_percent']} %) |",
        *_estimate_rows(search_block),
        f"| base verification | {report['base_verification']['outcome']} |",
        f"| base coverage | {report['base_verification'].get('coverage_level', '—')} |",
        f"| historical search verdict | {report.get('search_verdict', 'NOT_RUN')} |",
        f"| release-candidate verification | "
        f"{report.get('verification_result', 'NOT_RUN')} |",
        f"| evaluations | {report['accounting']['candidate_evaluations']} logical"
        f" (physical {report['accounting'].get('physical_evaluations', 0)}, "
        f"cache hits {report['accounting']['cache_hits']}, "
        f"replayed {report['accounting'].get('replayed', 0)}) |",
        f"| test executions | {report['accounting']['test_executions']} |",
        f"| concurrency | peak {report['accounting'].get('peak_concurrency', 0)} of "
        f"{report['accounting'].get('worker_cap', 0)} workers "
        f"(worker {report['accounting'].get('worker_utilisation', 0.0):.0%}, "
        f"CPU {report['accounting'].get('cpu_utilisation', 0.0):.0%}, "
        f"RAM {report['accounting'].get('ram_utilisation', 0.0):.0%}, "
        f"disk {report['accounting'].get('disk_utilisation', 0.0):.0%}) |",
        "",
        f"Reason: {search_block['reason'] or '—'}",
        "",
    ]
    if tree := search_block.get("mcts"):
        lines += [
            "## Tree search experiment", "",
            f"- {tree['method']} selected {tree['trials']} orders for evaluation "
            f"using {tree['simulations']} simulated rollouts.",
            f"- Prefix history recorded {tree['prefix_hits']} matching steps. "
            "Simulated rewards are excluded from evidence and bounds.", "",
        ]
    bound_block = search_block.get("bound") or {}
    if bound_block.get("source"):
        lines += [
            "## Certified bound",
            "",
            f"- source: `{bound_block['source']}` "
            f"(solver status `{bound_block.get('solver_status') or '—'}`)",
            f"- relaxed: {bound_block.get('relaxed')} — an upper bound over a relaxation, "
            "never a feasible selection",
            f"- constraints in the certified model: "
            f"{bound_block.get('certified_constraint_count', 0)}",
            f"- heuristic constraints kept out of the model: "
            f"{bound_block.get('heuristic_constraint_count', 0)}",
            f"- detail: {bound_block.get('detail') or '—'}",
            "",
        ]
        entries = [
            constraint
            for constraint in bound_block.get("constraints", ())
            if constraint.get("applied")
        ]
        if entries:
            lines.append("| constraint | PRs | provenance |")
            lines.append("| --- | --- | --- |")
            for constraint in entries:
                lines.append(
                    f"| {constraint['kind']} | {', '.join(constraint['prs'])} | "
                    f"{constraint['provenance']} |"
                )
            lines.append("")
    lines += [
        "## Selected",
        "",
    ]
    if report["selected_prs"]:
        lines.append("| # | PR | order |")
        lines.append("| --- | --- | --- |")
        for index, pr_id in enumerate(report["merge_order"], start=1):
            lines.append(f"| {index} | {pr_id} | {index} |")
    else:
        lines.append("_No verified candidate._")
    lines += ["", "## Excluded", ""]
    if report["excluded_prs"]:
        lines.append("| PR | reason |")
        lines.append("| --- | --- |")
        for item in report["excluded_prs"]:
            lines.append(f"| {item['id']} | {item['reason']} |")
    else:
        lines.append("_None._")
    final_block = report.get("final_verification") or {}
    if final_block:
        lines += [
            "",
            "## Final verification",
            "",
            f"- budget: {final_block.get('budget')}; attempted: {final_block.get('attempted')}; "
            f"exhausted: {final_block.get('exhausted')}; fallback: {final_block.get('fallback')}",
        ]
        for item in final_block.get("attempts", ()):
            lines.append(
                f"- candidate `{', '.join(item.get('order', ()))}`: {item.get('outcome')}"
            )
        if final_block.get("contradicted"):
            lines.append(
                "- contradicted (quarantined, unresolved): "
                + "; ".join(", ".join(order) for order in final_block["contradicted"])
            )
    if report["release_candidate"]:
        rc = report["release_candidate"]
        lines += ["", "## Release candidate", ""]
        if rc.get("verified"):
            lines.append(
                f"- freshly verified commit: `{rc['result_sha']}` (tree `{rc['tree_sha']}`)"
            )
            ran = ", ".join(k for k, v in rc.get("coverage", {}).items() if v) or "none"
            lines.append(f"- coverage: {rc.get('coverage_level', '—')} (executed gates: {ran})")
            lines.append(f"- exported ref: `{report['exported_ref']}`")
            lines.append(
                "- export scope: local Git reference only, not publication "
                "(nothing was pushed or published)"
            )
        else:
            lines.append(f"- not verified: {rc.get('reason', '')}")
    if search_block["notes"]:
        lines += ["", "## Notes", ""]
        lines += [f"- {note}" for note in search_block["notes"]]
    if search_block["proofs"]:
        lines += ["", "## Evidence", ""]
        for proof in search_block["proofs"]:
            lines.append(
                f"- {proof['kind']}: {proof['prs']} (scope: {proof['scope']})"
            )
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------------------


@timed("snapshot")
def _snapshot_through_provider(
    repo_path: str,
    base_ref: str | None,
    config: RunConfig,
    notes: list[str] | None = None,
) -> Snapshot:
    """Build the snapshot via the declared provider.

    ``snapshot.repo_path`` is always a materialised local repository, which is the provider
    contract: everything downstream operates on local Git objects only.

    ``Snapshot`` is frozen, so a provider that had to degrade (no API token, API unreachable)
    cannot attach its caveats to it. When ``notes`` is given, the provider's declared
    limitations are appended to it, so ``rco inspect`` can print them as findings.
    """
    from rco.providers import select_provider

    provider = select_provider(config)
    locator = provider.resolve(repo_path)
    snapshot = provider.snapshot(locator, config.repository, base_ref)
    if notes is not None:
        notes.extend(getattr(provider, "notes", ()) or ())
    return snapshot


@contextmanager
def _output_lock(output_dir: Path) -> Iterator[None]:
    output_dir.mkdir(parents=True, exist_ok=True)
    with open(output_dir / "run.lock", "a+", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RunError(
                f"another rco run is already using output directory {output_dir}; refusing "
                "to share state or worktrees") from exc
        yield


def _discard_work_root(work_root: Path, config: RunConfig) -> None:
    """Idempotently remove the run's disposable worktree root unless retention was requested."""
    if not config.verification.retain_worktree:
        shutil.rmtree(work_root, ignore_errors=True)


def _snapshot_objects_available(snapshot: Snapshot) -> bool:
    repo = Path(snapshot.repo_path)
    return repo.is_dir() and all(
        git_ops.run_git(["cat-file", "-e", f"{sha}^{{commit}}"], repo, check=False).returncode == 0
        for sha in [snapshot.base_sha, *(pr.sha for pr in snapshot.prs)])


def run_optimize(*, output_dir: Path, **kwargs: Any) -> tuple[dict[str, Any], SearchResult]:
    with _output_lock(Path(output_dir)), profiling.collect():
        return _run_optimize_impl(output_dir=Path(output_dir), **kwargs)


def _run_optimize_impl(
    *,
    repo_path: str,
    base_ref: str | None,
    config: RunConfig,
    config_path: str | None,
    output_dir: Path,
    mode_override: str | None = None,
    workers_override: int | None = None,
    max_evaluations_override: int | None = None,
    no_cache: bool = False,
    fresh_only: bool = False,
    resume: bool = False,
    new_run: bool = False,
) -> tuple[dict[str, Any], SearchResult]:
    """Execute one optimization run end to end.

    ``resume`` continues a run recorded under the same snapshot and configuration instead of
    starting the search over. Recorded observations are replayed rather than re-evaluated, and
    ``max_evaluations`` is interpreted as the size of the *whole* search, which is what makes
    "budget 12 then resume with budget 24" equal one run of 24.
    """
    from rco.config import SearchMode

    refusal = untrusted_local_refusal(config)
    if refusal is not None:
        raise RunError(refusal)
    if mode_override:
        config.optimization.mode = SearchMode(mode_override)
    if workers_override:
        config.optimization.workers = workers_override
    if max_evaluations_override is not None:
        if max_evaluations_override < 1:
            raise RunError(
                "max_evaluations must be at least 1: the evaluation budget is a positive "
                f"number of logical evaluations, got {max_evaluations_override}"
            )
        config.optimization.max_evaluations = max_evaluations_override

    started = time.monotonic()

    provider_notes: list[str] = []
    state_path = output_dir / "state.sqlite3"
    pinned_snapshot: Snapshot | None = None
    if resume and not new_run and not no_cache and state_path.exists():
        with Store(state_path) as probe:
            pinned = probe.find_checkpoint(config.resume_digest())
            if pinned is not None:
                digest = str(pinned["snapshot_digest"])
                stored = probe.load_snapshot(digest)
                if stored is None or not _snapshot_objects_available(stored):
                    raise RunError(
                        f"cannot resume: pinned snapshot {digest[:16]} or its Git objects are "
                        "unavailable; restore them or start an explicit new run (--new-run).")
                pinned_snapshot = stored
    if pinned_snapshot is not None:
        snapshot = pinned_snapshot
        provider_notes.append(f"resumed against pinned snapshot {snapshot.snapshot_digest()[:16]}")
    else:
        snapshot = _snapshot_through_provider(repo_path, base_ref, config, notes=provider_notes)
    repo = Path(snapshot.repo_path)
    if not snapshot.prs:
        raise RunError(
            f"provider {config.repository.provider!r} found no candidate PRs for {repo_path}; "
            "nothing to optimize"
        )

    output_dir.mkdir(parents=True, exist_ok=True)
    run_id = run_key(snapshot.snapshot_digest(), config.resume_digest())
    work_root = output_dir / "worktrees" / run_id[:16]
    if work_root.exists():
        shutil.rmtree(work_root, ignore_errors=True)
    work_root.mkdir(parents=True, exist_ok=True)

    store = Store(state_path)
    if no_cache:
        store.close()
        state_path.unlink(missing_ok=True)
        store = Store(state_path)
    store.save_snapshot(snapshot)

    verifier = Verifier(config, work_root)
    try:
        base_evaluation = verify_base(
            repo=repo, snapshot=snapshot, config=config, verifier=verifier, work_root=work_root
        )
    except BackendUnavailable as exc:
        store.close()
        _discard_work_root(work_root, config)
        raise RunError(str(exc)) from exc
    except BaseException:
        store.close()
        _discard_work_root(work_root, config)
        raise

    if base_evaluation.outcome is not Outcome.PASS:
        report = build_report(
            snapshot=snapshot,
            config=config,
            result=SearchResult(
                status=Status.UNKNOWN,
                upper_bound=len(snapshot.prs),
                reason=(
                    f"base verification returned {base_evaluation.outcome}; optimization "
                    "refuses to search from a base that does not pass. Repair mode is not "
                    "implemented."
                ),
            ),
            base_evaluation=base_evaluation,
            evaluator_stats=EvaluatorStats(),
            relations=Relations(),
            elapsed_seconds=time.monotonic() - started,
            fresh=None,
            exported_ref=None,
            config_path=config_path,
        )
        if provider_notes:
            report["search"]["notes"].extend(provider_notes)
        store.save_run(
            run_key(snapshot.snapshot_digest(), config.resume_digest()),
            snapshot.snapshot_digest(),
            config.config_digest(),
            str(report["search"]["status"]),
            report,
        )
        store.close()
        _write_report_files(report, output_dir)
        return report, SearchResult(status=Status.UNKNOWN, reason=report["search"]["reason"])

    inner = CandidateEvaluator(
        snapshot=snapshot,
        config=config,
        store=store,
        verifier=verifier,
        work_root=work_root,
        keep_worktrees=config.verification.retain_worktree,
    )
    batched = BatchEvaluator(inner, config.optimization.workers)

    deadline_at = (
        started + config.optimization.wall_clock_seconds
        if config.optimization.wall_clock_seconds
        else None
    )

    def deadline() -> bool:
        return bool(deadline_at is not None and time.monotonic() >= deadline_at)

    # Resume: a checkpoint recorded for the same snapshot and configuration continues the
    # search. It is keyed on both digests, so a changed policy never resumes another run's work.
    # Progress is tracked on every run, not only on resume: whether this run exhausts its budget
    # is unknown until it does, and a run that stops short must leave something to continue.
    progress = SearchProgress(environment_digest=config.environment_digest())
    resumed_from = 0
    if resume and not new_run:
        recorded = store.load_checkpoint(run_id)
        if recorded is not None:
            progress = SearchProgress.from_dict(recorded)
            if progress.environment_digest and (
                progress.environment_digest != config.environment_digest()
            ):
                raise RunError(
                    "cannot resume: environment identity changed; start an explicit new run "
                    "with --new-run (or resume=False).")
            progress.environment_digest = config.environment_digest()
            resumed_from = progress.evaluations_spent
            progress.resumed_from = resumed_from

    def persist_progress() -> None:
        store.save_checkpoint(
            run_id,
            snapshot.snapshot_digest(),
            config.resume_digest(),
            progress.phase or "started",
            {**progress.to_dict(), "budget": config.optimization.max_evaluations},
        )

    progress.persist = persist_progress

    try:
        result = search(
            snapshot.canonical_ids,
            snapshot=snapshot,
            config=config,
            evaluate=batched,
            deadline=deadline,
            batch=batched.map,
            progress=progress,
        )
    except BaseException as exc:
        if isinstance(exc, CheckpointError):
            store.close()
            _discard_work_root(work_root, config)
            raise
        cancelled = isinstance(exc, (KeyboardInterrupt, SystemExit, CancelledError))
        progress.stop_reason = "cancelled" if cancelled else "interrupted"
        pending = next(
            (e for e in reversed(progress.journal) if e.get("status") == "pending"), None)
        progress.mark_frontier(pending=pending is not None,
                               next_order=pending.get("order") if pending else None)
        persist_progress()
        store.close()
        _discard_work_root(work_root, config)
        raise

    # Fresh, cache-independent verification of the ranked shortlist, within its own budget.
    # The search verdict is captured first: a contradiction downgrades the returned result
    # rather than rewriting what search found.
    original_search = {
        "status": str(result.status),
        "lower_bound": result.lower_bound,
        "upper_bound": result.upper_bound,
        "selected": list(result.selected),
    }
    final_budget = config.verification.final_verification_budget
    fresh: Evaluation | None = None
    exported_ref: str | None = None
    final_attempts: list[dict[str, Any]] = []
    contradicted: list[list[str]] = []
    quarantine_lifted: list[list[str]] = []
    final_exhausted = False
    fallback_used = False
    if result.incumbent is not None:
        shortlist = result.ranked_witnesses(snapshot.canonical_ids)
        for expected in shortlist:
            if len(final_attempts) >= final_budget:
                final_exhausted = True
                break
            order = tuple(expected.candidate.ordered_ids)
            key = inner.key_for(order)
            was_quarantined = inner.store.is_quarantined(key)
            attempt = _fresh_verification(
                repo=repo,
                snapshot=snapshot,
                config=config,
                verifier=verifier,
                work_root=work_root,
                order=order,
                expected_tree=expected.tree_sha,
                stats=inner.stats,
            )
            if (
                config.optimization.object_integration
                and attempt.passed and expected.result_sha != attempt.result_sha
            ):
                attempt = replace(
                    attempt, outcome=Outcome.UNRESOLVED,
                    detail="worktree commit does not match the search history",
                )
            final_attempts.append(
                {
                    "order": list(order),
                    "outcome": str(attempt.outcome),
                    "detail": attempt.detail,
                    "duration_ms": attempt.duration_ms,
                    "attempt_outcomes": list(attempt.attempt_outcomes),
                    "tree_sha": attempt.tree_sha,
                    "result_sha": attempt.result_sha,
                }
            )
            if attempt.outcome is Outcome.PASS and attempt.result_sha:
                fresh = attempt
                candidate_identity = tuple(
                    (pr_id, snapshot.by_id[pr_id].sha) for pr_id in order
                )
                exported_ref = git_ops.export_ref(
                    repo,
                    git_ops.verified_ref_name(
                        snapshot_digest=snapshot.snapshot_digest(),
                        candidate=candidate_identity,
                        evidence_identity=config.evidence_identity(),
                        commit=attempt.result_sha,
                    ),
                    attempt.result_sha,
                )
                if was_quarantined:
                    # Only a fresh physical PASS lifts a quarantine; the contradicted cached
                    # verdict was never reused as evidence.
                    inner.store.clear_quarantine(key)
                    quarantine_lifted.append(list(order))
                inner.store.put_evaluation(key, inner.snapshot_digest, attempt)
                break
            # Every shortlist entry was a PASS during search, so a non-PASS recheck contradicts
            # that evidence. Quarantine the cached PASS so no later invocation can replay it as
            # certifying evidence, and record the candidate as contradicted/unresolved. One
            # contradictory observation is not a proven failure of the candidate.
            contradicted.append(list(order))
            reason = (
                f"fresh re-verification returned {attempt.outcome} against a search PASS; "
                "conflicting observations are unresolved"
            )
            inner.store.quarantine(
                key,
                inner.snapshot_digest,
                attempt,
                reason,
            )
            result.notes.append(
                "fresh re-verification did not pass "
                f"(outcome {attempt.outcome}) for order {list(order)}; earlier PASS evidence "
                "is quarantined as unresolved (conflicting observations) and the next verified "
                "candidate is tried"
            )
            fresh = attempt
        if final_exhausted:
            result.notes.append(
                f"final-verification budget ({final_budget}) exhausted with "
                f"{len(final_attempts)} candidate(s) rechecked; no unverified candidate is "
                "exported"
            )
        if fresh is not None and fresh.outcome is Outcome.PASS:
            chosen_order = tuple(fresh.candidate.ordered_ids)
            if chosen_order != tuple(result.selected):
                fallback_used = True
            # Revise the result to the candidate that actually reproduced: the lower bound is
            # its cardinality, and an optimality claim survives only if the bound still meets
            # it.
            result.incumbent = fresh
            result.lower_bound = len(chosen_order)
            if result.status is Status.OPTIMAL:
                if result.lower_bound == result.upper_bound:
                    result.reason = (
                        "certified bound met by a freshly verified candidate of size "
                        f"{result.lower_bound}"
                    )
                else:
                    result.status = Status.FEASIBLE
                    result.reason = (
                        "fresh verification selected a smaller candidate of size "
                        f"{result.lower_bound}; the certified upper bound is "
                        f"{result.upper_bound}"
                    )
        else:
            # No shortlisted candidate reproduced. The search incumbent stays in the report as
            # the candidate that was selected but not verified (its outcome explains why), but
            # no positive lower bound rests on revoked evidence and no optimality or
            # feasibility claim survives.
            result.lower_bound = 0
            result.status = Status.UNKNOWN
            result.reason = (
                "no search-verified candidate reproduced under independent fresh verification"
            )

    relations = Relations.from_config(config.optimization.relations, snapshot.canonical_ids)
    report = build_report(
        snapshot=snapshot,
        config=config,
        result=result,
        base_evaluation=base_evaluation,
        evaluator_stats=inner.stats,
        relations=relations,
        elapsed_seconds=time.monotonic() - started,
        fresh=fresh,
        exported_ref=exported_ref,
        config_path=config_path,
        original_search=original_search,
        final_verification={
            "budget": final_budget,
            "attempted": len(final_attempts),
            "exhausted": final_exhausted,
            "fallback": fallback_used,
            "attempts": final_attempts,
            "contradicted": contradicted,
            "quarantine_lifted": quarantine_lifted,
            "verified": bool(
                fresh is not None and fresh.outcome is Outcome.PASS and exported_ref
            ),
            "selected": (
                list(fresh.candidate.ordered_ids)
                if fresh is not None and fresh.outcome is Outcome.PASS
                else []
            ),
        },
    )
    if provider_notes:
        # Declared limitations of the snapshot (missing token, API unreachable) belong with
        # the search notes so a reader of the report cannot take "open PRs" for granted.
        report["search"]["notes"].extend(provider_notes)
    stop_reason = result.stop_reason or ("budget_exhausted" if result.exhausted else "finished")
    resumable = (result.exhausted or result.deadline_reached) and (
        config.optimization.mode is not SearchMode.EXACT
    )
    if resumable:
        progress.stop_reason = stop_reason
        progress.mark_frontier(pending=False)
        persist_progress()
    else:
        # A finished search, or an exact sweep that stopped on budget it cannot resume, has
        # nothing left to continue; a stale checkpoint must not linger.
        store.clear_checkpoint(run_id)
    if resume:
        report["resume"] = {
            "resumed": resumed_from > 0,
            # What the checkpoint contributed, and what this invocation actually executed.
            "resumed_from": resumed_from,
            "budget": config.optimization.max_evaluations,
            "replayed": result.replayed,
            "executed": result.evaluations - result.replayed,
            "stop_reason": stop_reason,
        }
    store.save_run(
        run_id,
        snapshot.snapshot_digest(),
        config.config_digest(),
        str(result.status),
        report,
    )
    store.close()
    _discard_work_root(work_root, config)
    _write_report_files(report, output_dir)
    return report, result


@timed("fresh")
def _fresh_verification(
    *,
    repo: Path,
    snapshot: Snapshot,
    config: RunConfig,
    verifier: Verifier,
    work_root: Path,
    order: tuple[str, ...],
    expected_tree: str | None = None,
    stats: EvaluatorStats | None = None,
) -> Evaluation:
    """Independent re-verification of the selected candidate, outside the evidence cache.

    A thin wrapper over the same ``evaluate_candidate`` pipeline search uses: it integrates from
    the pinned base ``verification.attempts`` times and enforces the declared policy in every
    attempt (every prefix and the final state under ``incremental``, the final state under
    ``final``). Because it is a separate function object it stays a monkeypatch seam for tests,
    and because it shares the pipeline there is no second policy implementation to drift.

    ``expected_tree`` is the integration tree search recorded for the candidate; a fresh PASS
    with a different tree is ``UNRESOLVED`` rather than a verified release candidate.
    """
    return evaluate_candidate(
        repo=repo,
        snapshot=snapshot,
        config=config,
        verifier=verifier,
        allocator=WorktreeAllocator(
            work_root,
            namespace="fresh-",
            run_id=run_key(snapshot.snapshot_digest(), config.resume_digest()),
        ),
        order=order,
        expected_tree=expected_tree,
        stats=stats,
        reuse_prefixes=False,
    )


def _write_report_files(report: dict[str, Any], output_dir: Path) -> None:
    import json

    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "report.json").write_text(
        json.dumps(report, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8"
    )
    (output_dir / "report.md").write_text(render_markdown(report), encoding="utf-8")


def verify_candidate(
    *,
    repo_path: str,
    base_ref: str | None,
    config: RunConfig,
    candidates: list[tuple[str, ...]],
    output_dir: Path,
) -> list[Evaluation]:
    """``rco verify``: verify explicitly named ordered candidates."""
    refusal = untrusted_local_refusal(config)
    if refusal is not None:
        raise RunError(refusal)
    snapshot = _snapshot_through_provider(repo_path, base_ref, config)
    output_dir.mkdir(parents=True, exist_ok=True)
    work_root = output_dir / "worktrees"
    if work_root.exists():
        shutil.rmtree(work_root, ignore_errors=True)
    work_root.mkdir(parents=True, exist_ok=True)
    verifier = Verifier(config, work_root)
    store = Store(output_dir / "state.sqlite3")
    store.save_snapshot(snapshot)
    evaluator = CandidateEvaluator(
        snapshot=snapshot,
        config=config,
        store=store,
        verifier=verifier,
        work_root=work_root,
    )
    results: list[Evaluation] = []
    try:
        for candidate in candidates:
            unknown = [pr for pr in candidate if pr not in snapshot.by_id]
            if unknown:
                raise RunError(f"unknown PR ids in candidate: {unknown}")
            results.append(evaluator(candidate))
    finally:
        store.close()
        if not config.verification.retain_worktree:
            shutil.rmtree(work_root, ignore_errors=True)
    return results


def inspect_repository(repo_path: str, base_ref: str | None, config: RunConfig) -> dict[str, Any]:
    """``rco inspect``: describe eligibility and whether verification is declared."""
    provider_notes: list[str] = []
    snapshot = _snapshot_through_provider(repo_path, base_ref, config, notes=provider_notes)
    from rco.verification import backend_available

    findings: list[str] = list(provider_notes)
    blocking: list[str] = []
    verification = config.verification
    if not verification.has_gates:
        if verification.setup:
            blocking.append(
                "only verification.setup is configured: setup provisions the environment and is "
                "not an acceptance gate. Declare verification.build or verification.test"
            )
        else:
            blocking.append(
                "verification.setup/build/test are empty: RCO will not report PASS without "
                "declared gates"
            )
    elif verification.build and not verification.test:
        findings.append(
            "only verification.build is configured: a passing run is build-verified, not "
            "tested. Declare verification.test to assert behaviour"
        )
    if config.verification.backend.value == "container":
        if not config.verification.image:
            blocking.append("container backend declared without verification.image")
        if not backend_available(config.verification):
            blocking.append("container backend declared but no docker/podman on PATH")
        if config.verification.image and not config.verification.image_digest:
            findings.append(
                "verification.image is a mutable tag; pin image_digest for reproducible "
                "cache identity"
            )
    refusal = untrusted_local_refusal(config)
    if refusal is not None:
        blocking.append(refusal)
    if config.optimization.ordering.value == "permutation":
        findings.append(
            f"permutation ordering explores up to {config.optimization.max_permutations_per_subset}"
            " orders per subset; canonical exactness is not permutation-global exactness"
        )
    if not snapshot.prs:
        blocking.append(
            f"provider {config.repository.provider!r} reported no candidate PRs for "
            f"{snapshot.repo_identity}: nothing to optimize"
        )
    return {
        "repository": snapshot.repo_identity,
        "path": snapshot.repo_path,
        "provider": config.repository.provider,
        "base_ref": snapshot.base_ref,
        "base_sha": snapshot.base_sha,
        "total_open_prs": snapshot.total_open_prs,
        "eligible_prs": [pr.to_dict() for pr in snapshot.prs],
        "ineligible": [item.to_dict() for item in snapshot.excluded],
        "policies": {
            "verification": str(config.verification.policy),
            "ordering": str(config.optimization.ordering),
            "mode": str(config.optimization.mode),
        },
        "gates": {
            "setup": bool(verification.setup),
            "build": bool(verification.build),
            "test": bool(verification.test),
            "acceptance": bool(verification.has_gates),
            "coverage_level": verification.coverage_level,
        },
        "findings": findings,
        "blocking": blocking,
        "ready": not blocking,
    }


def run_command(command: list[str], cwd: Path) -> int:
    """Helper for tests and fixtures: run a shell command and stream nothing."""
    completed = subprocess.run(command, cwd=str(cwd), check=False)
    return completed.returncode


__all__ = [
    "REPORT_SCHEMA_VERSION",
    "BatchEvaluator",
    "CandidateEvaluator",
    "EvaluatorStats",
    "RunError",
    "build_report",
    "inspect_repository",
    "render_markdown",
    "run_optimize",
    "verify_base",
    "verify_candidate",
]
