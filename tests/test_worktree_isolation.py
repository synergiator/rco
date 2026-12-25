"""Worktree allocation is keyed by run, worker and attempt, so concurrent checkouts never mix.

The defect this pins: a shared checkout for concurrent workers lets one evaluation dirty or
remove another's worktree. Paths are allocated from the run id, worker id and attempt number in
the Git plumbing and every worktree the evaluation pipeline creates comes from that allocator.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from rco import git_ops
from rco.config import RunConfig
from rco.models import Outcome
from rco.runner import WorktreeAllocator, evaluate_candidate
from rco.verification import GateResult
from tests import fixtures


def config_for(*, attempts: int = 1) -> RunConfig:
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
                "workers": 4,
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
