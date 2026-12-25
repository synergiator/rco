"""Concurrent updates to run statistics must be exact and keep logical/physical distinct."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from rco import git_ops
from rco.config import RunConfig
from rco.models import Outcome
from rco.runner import (
    BatchEvaluator,
    CandidateEvaluator,
    EvaluatorStats,
    render_markdown,
    run_optimize,
)
from rco.store import Store
from rco.verification import GateResult
from tests import fixtures

THREADS = 8
ITERATIONS_PER_THREAD = 500


def test_concurrent_stats_updates_are_exact_and_report_logical_separately():
    stats = EvaluatorStats()
    barrier = threading.Barrier(THREADS, timeout=30)

    def writer(worker: int) -> None:
        barrier.wait()
        for index in range(ITERATIONS_PER_THREAD):
            stats.record_logical()
            if (worker + index) % 3 == 0:
                stats.record_cache_hit()
            else:
                stats.record_physical(duration_ms=index)
            stats.record_test_executions(2)
            stats.record_git_merges(1)

    with ThreadPoolExecutor(THREADS) as pool:
        futures = [pool.submit(writer, worker) for worker in range(THREADS)]
        for future in futures:
            future.result()

    total = THREADS * ITERATIONS_PER_THREAD
    cache_hits = sum(
        1
        for worker in range(THREADS)
        for index in range(ITERATIONS_PER_THREAD)
        if (worker + index) % 3 == 0
    )
    physical = total - cache_hits
    assert stats.logical_evaluations == total
    assert stats.cache_hits == cache_hits
    assert stats.physical_calls == physical
    assert stats.evaluations == stats.physical_evaluations == physical
    assert stats.logical_evaluations >= stats.physical_calls
    assert len(stats.durations_ms) == physical
    assert stats.test_executions == total * 2
    assert stats.git_merges == total


def test_report_exposes_logical_and_physical_counts_distinctly(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    config = RunConfig.model_validate(
        {
            "verification": {"backend": "local", "test": ["true"]},
            "optimization": {
                "ordering": "canonical",
                "workers": 1,
                "max_evaluations": 20,
                "mode": "budgeted",
            },
        }
    )
    report, _ = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=config,
        config_path=None,
        output_dir=tmp_path / "out",
    )
    accounting = report["accounting"]
    assert accounting["logical_evaluations"] == accounting["candidate_evaluations"]
    assert accounting["physical_calls"] == accounting["physical_evaluations"]
    assert accounting["logical_evaluations"] >= accounting["physical_calls"]
    assert accounting["logical_evaluations"] == (
        accounting["physical_evaluations"]
        + accounting["cache_hits"]
        + accounting["replayed"]
    )


class _TrackingVerifier:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.active = 0
        self.peak = 0
        self.reached_two = threading.Event()

    def verify(self, worktree):
        with self._lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
            if self.active >= 2:
                self.reached_two.set()
        self.reached_two.wait(timeout=5)
        time.sleep(0.02)
        with self._lock:
            self.active -= 1
        return GateResult(Outcome.PASS, (), detail="ok")


@pytest.mark.parametrize(
    "worker_budget",
    [
        {
            "worker_cap": 2,
            "total_cpu": 8,
            "cpu_per_worker": 1,
            "total_ram_mb": 8192,
            "ram_mb_per_worker": 1024,
            "disk_budget_mb": 100000,
        },
        {
            "worker_cap": 8,
            "total_cpu": 2,
            "cpu_per_worker": 1,
            "total_ram_mb": 8192,
            "ram_mb_per_worker": 1024,
            "disk_budget_mb": 100000,
        },
        {
            "worker_cap": 8,
            "total_cpu": 8,
            "cpu_per_worker": 1,
            "total_ram_mb": 2048,
            "ram_mb_per_worker": 1024,
            "disk_budget_mb": 100000,
        },
    ],
    ids=["worker_cap", "cpu_budget", "ram_budget"],
)
def test_admitted_concurrency_respects_worker_budget(repo_factory, tmp_path, worker_budget):
    repo = repo_factory(fixtures.build_all_compatible)
    snapshot = git_ops.snapshot_local(repo.path)
    config = RunConfig.model_validate(
        {
            "verification": {"backend": "local", "test": ["true"]},
            "optimization": {"ordering": "canonical", "workers": 4, "mode": "budgeted"},
            "worker_budget": worker_budget,
        }
    )
    verifier = _TrackingVerifier()
    with Store(tmp_path / "state.sqlite3") as store:
        evaluator = CandidateEvaluator(
            snapshot=snapshot,
            config=config,
            store=store,
            verifier=verifier,
            work_root=tmp_path / "work",
        )
        batch = BatchEvaluator(evaluator, workers=4)
        results = batch.map([("1",), ("2",), ("3",)])

    assert all(result.outcome is Outcome.PASS for result in results)
    assert verifier.peak == 2
    stats = evaluator.stats
    assert stats.peak_concurrency == stats.peak_workers == 2
    assert 0 < stats.worker_utilisation <= 1
    assert stats.peak_cpu <= config.worker_budget.total_cpu
    assert stats.peak_ram_mb <= config.worker_budget.total_ram_mb
    assert stats.peak_disk_mb <= config.worker_budget.disk_budget_mb
    assert 0 < stats.cpu_utilisation <= 1
    assert 0 < stats.ram_utilisation <= 1
    assert 0 < stats.disk_utilisation <= 1


def test_report_includes_peak_concurrency_and_utilisation(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    config = RunConfig.model_validate(
        {
            "verification": {"backend": "local", "test": ["true"]},
            "optimization": {
                "ordering": "canonical",
                "workers": 2,
                "max_evaluations": 20,
                "mode": "budgeted",
            },
            "worker_budget": {
                "worker_cap": 2,
                "total_cpu": 8,
                "cpu_per_worker": 1,
                "total_ram_mb": 8192,
                "ram_mb_per_worker": 1024,
                "disk_budget_mb": 100000,
            },
        }
    )
    report, _ = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=config,
        config_path=None,
        output_dir=tmp_path / "out",
    )
    accounting = report["accounting"]
    assert accounting["worker_cap"] == 2
    assert 1 <= accounting["peak_concurrency"] <= 2
    assert accounting["peak_workers"] == accounting["peak_concurrency"]
    for key in (
        "worker_utilisation",
        "cpu_utilisation",
        "ram_utilisation",
        "disk_utilisation",
    ):
        assert 0 <= accounting[key] <= 1
    assert accounting["cpu_utilisation"] > 0
    assert "concurrency" in render_markdown(report)
