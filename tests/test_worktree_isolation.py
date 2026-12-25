"""Worktree allocation is keyed by run, worker and attempt, so concurrent checkouts never mix.

The defect this pins: a shared checkout for concurrent workers lets one evaluation dirty or
remove another's worktree. Paths are allocated from the run id, worker id and attempt number in
the Git plumbing and every worktree the evaluation pipeline creates comes from that allocator.
"""

from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from rco import git_ops
from rco.config import RunConfig
from rco.models import Candidate, Evaluation, Outcome
from rco.runner import BatchEvaluator, CandidateEvaluator, WorktreeAllocator, evaluate_candidate
from rco.store import Store
from rco.verification import GateResult
from tests import fixtures


def config_for(*, attempts: int = 1, workers: int = 4) -> RunConfig:
    return RunConfig.model_validate(
        {
            "verification": {
                "backend": "local",
                "test": ["true"],
                "policy": "final",
                "attempts": attempts,
            },
            "optimization": {
                "mode": "exact",
                "ordering": "canonical",
                "workers": workers,
                "max_evaluations": 100,
            },
        }
    )


def test_allocate_worktree_path_is_keyed_and_filesystem_safe(tmp_path):
    keys = [
        ("run-a", "w1", 1, "cand"),
        ("run-a", "w1", 2, "cand"),
        ("run-a", "w2", 1, "cand"),
        ("run-b", "w1", 1, "cand"),
        ("run/a", "w1", 1, "cand"),
        ("run_a", "w1", 1, "cand"),
        ("../escape", "worker/../one", 1, "prefix"),
    ]
    paths = [
        git_ops.allocate_worktree_path(tmp_path, run_id, worker_id, attempt, kind)
        for run_id, worker_id, attempt, kind in keys
    ]
    assert len(set(paths)) == len(paths)
    assert all(path.parent == tmp_path for path in paths)
    assert all("/" not in path.name and "\\" not in path.name for path in paths)
    assert all(path.name not in ("", ".", "..") for path in paths)
    # The same key resolves to the same path; a different key never does.
    assert paths[0] == git_ops.allocate_worktree_path(tmp_path, "run-a", "w1", 1, "cand")
    assert paths[4] != paths[5], "sanitisation collisions stay distinct via the key digest"


def test_concurrent_workers_get_distinct_usable_worktrees(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    config = config_for(attempts=2)
    allocator = WorktreeAllocator(tmp_path / "work", run_id="concurrent-run")
    observed: list = []
    lock = threading.Lock()
    barrier = threading.Barrier(4)

    class ConcurrentVerifier:
        def verify(self, worktree):
            assert worktree.is_dir(), "allocated worktree was actually created"
            assert (worktree / "src" / "pkg" / "core.py").is_file()
            marker = worktree / "worker-marker"
            marker.write_text(str(threading.get_ident()), encoding="utf-8")
            assert marker.read_text(encoding="utf-8") == str(threading.get_ident())
            with lock:
                observed.append(worktree.resolve())
            # Hold every worktree open simultaneously to expose any shared path.
            barrier.wait(timeout=10)
            return GateResult(Outcome.PASS, (), detail=f"verified {worktree.name}")

    orders = [("1",), ("2",), ("3",), ("1", "2")]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(
                lambda order: evaluate_candidate(
                    repo=repo.path,
                    snapshot=snapshot,
                    config=config,
                    verifier=ConcurrentVerifier(),
                    allocator=allocator,
                    order=order,
                ),
                orders,
            )
        )

    assert all(result.outcome is Outcome.PASS for result in results)
    assert len(observed) == 8, "four workers times two attempts"
    assert len(set(observed)) == len(observed)
    assert all("concurrent-run" in str(path) for path in observed)


def test_failing_batch_removes_worktrees_and_leaves_no_partial_store_rows(
    repo_factory, tmp_path
):
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    work_root = tmp_path / "work"
    work_root.mkdir()
    calls = 0

    class FailingVerifier:
        def verify(self, worktree):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("batch failed partway through")
            return GateResult(Outcome.PASS, ())

    with Store(tmp_path / "state.sqlite3") as store:
        store.save_snapshot(snapshot)
        seeded = Evaluation(
            candidate=Candidate(("seed",)),
            outcome=Outcome.TEST_FAILURE,
            duration_ms=7,
            detail="seeded-before-batch",
        )
        assert store.put_evaluation("seeded-key", snapshot.snapshot_digest(), seeded) is True
        evaluator = CandidateEvaluator(
            snapshot=snapshot,
            config=config_for(workers=1),
            store=store,
            verifier=FailingVerifier(),
            work_root=work_root,
        )
        batch = BatchEvaluator(evaluator, workers=1)
        with pytest.raises(RuntimeError, match="batch failed partway through"):
            batch.map([("1",), ("2",)])

        assert list(work_root.iterdir()) == [], "failing batch left worktrees behind"
        first = store.get_evaluation(evaluator.key_for(("1",)))
        assert first is not None
        assert first.candidate.ordered_ids == ("1",)
        assert first.outcome is Outcome.PASS
        assert first.duration_ms >= 0
        assert store.get_evaluation(evaluator.key_for(("2",))) is None
        unchanged = store.get_evaluation("seeded-key")
        assert unchanged is not None
        assert unchanged.detail == "seeded-before-batch"
        assert unchanged.duration_ms == 7
        assert store.count_evaluations(snapshot.snapshot_digest()) == 2


@pytest.mark.parametrize(
    "cancel_exc",
    [KeyboardInterrupt, asyncio.CancelledError],
    ids=["keyboard-interrupt", "cancelled-error"],
)
def test_cancelled_batch_removes_worktrees_and_leaves_no_partial_store_rows(
    repo_factory, tmp_path, cancel_exc
):
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    work_root = tmp_path / "work"
    work_root.mkdir()
    calls = 0

    class CancellingVerifier:
        def verify(self, worktree):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise cancel_exc("batch cancelled")
            return GateResult(Outcome.PASS, ())

    with Store(tmp_path / "state.sqlite3") as store:
        store.save_snapshot(snapshot)
        evaluator = CandidateEvaluator(
            snapshot=snapshot,
            config=config_for(workers=1),
            store=store,
            verifier=CancellingVerifier(),
            work_root=work_root,
        )
        batch = BatchEvaluator(evaluator, workers=1)
        with pytest.raises(cancel_exc):
            batch.map([("1",), ("2",)])

        assert list(work_root.iterdir()) == [], "cancelled batch left worktrees behind"
        first = store.get_evaluation(evaluator.key_for(("1",)))
        assert first is not None
        assert first.candidate.ordered_ids == ("1",)
        assert first.outcome is Outcome.PASS
        assert store.get_evaluation(evaluator.key_for(("2",))) is None
        assert store.count_evaluations(snapshot.snapshot_digest()) == 1


@pytest.mark.parametrize(
    "cancel_exc",
    [KeyboardInterrupt, asyncio.CancelledError],
    ids=["keyboard-interrupt", "cancelled-error"],
)
def test_cancelling_a_parallel_batch_cleans_every_worker_allocation(
    repo_factory, tmp_path, cancel_exc
):
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    work_root = tmp_path / "work"
    work_root.mkdir()
    barrier = threading.Barrier(2, timeout=10)
    lock = threading.Lock()
    state = {"raised": False}

    class ParallelCancellingVerifier:
        def verify(self, worktree):
            assert worktree.is_dir()
            barrier.wait()
            with lock:
                should_raise = not state["raised"]
                if should_raise:
                    state["raised"] = True
            if should_raise:
                raise cancel_exc("batch cancelled")
            return GateResult(Outcome.PASS, ())

    with Store(tmp_path / "state.sqlite3") as store:
        store.save_snapshot(snapshot)
        evaluator = CandidateEvaluator(
            snapshot=snapshot,
            config=config_for(workers=2),
            store=store,
            verifier=ParallelCancellingVerifier(),
            work_root=work_root,
        )
        batch = BatchEvaluator(evaluator, workers=2)
        with pytest.raises(cancel_exc):
            batch.map([("1",), ("2",)])

        assert list(work_root.iterdir()) == []
        for order in [("1",), ("2",)]:
            row = store.get_evaluation(evaluator.key_for(order))
            if row is not None:
                assert row.candidate.ordered_ids == order
                assert row.outcome in tuple(Outcome)
                assert isinstance(row.duration_ms, int)


def test_failing_batch_cleans_leaked_allocations_and_is_idempotent(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    work_root = tmp_path / "work"
    work_root.mkdir()
    allocator = WorktreeAllocator(work_root, run_id="leaky")

    class LeakyInner:
        def __init__(self) -> None:
            self._allocator = allocator
            self.repo = repo.path
            self.calls = 0

        def __call__(self, order):
            self.calls += 1
            temp_dir = self._allocator.allocate("temp")
            temp_dir.mkdir(parents=True, exist_ok=True)
            (temp_dir / "marker").write_text("partial", encoding="utf-8")
            if self.calls == 2:
                raise RuntimeError("inner failed while cleaning up nothing")
            return Evaluation(candidate=Candidate(order), outcome=Outcome.PASS, duration_ms=0)

    batch = BatchEvaluator(LeakyInner(), workers=1)
    with pytest.raises(RuntimeError, match="inner failed"):
        batch.map([("1",), ("2",)])
    assert list(work_root.iterdir()) == []


def test_remove_worktree_is_idempotent_for_missing_and_already_removed(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    allocator = WorktreeAllocator(tmp_path / "work", run_id="idempotent")

    never_created = allocator.allocate("cand", worker_id="w", attempt=1)
    git_ops.remove_worktree(repo.path, never_created)
    assert not never_created.exists()

    created = allocator.allocate("cand", worker_id="w", attempt=2)
    git_ops.create_worktree(repo.path, snapshot.base_sha, created)
    assert created.is_dir()
    git_ops.remove_worktree(repo.path, created)
    git_ops.remove_worktree(repo.path, created)
    assert not created.exists()
