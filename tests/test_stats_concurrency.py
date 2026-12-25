"""Concurrent updates to run statistics must be exact and keep logical/physical distinct."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from rco.config import RunConfig
from rco.runner import EvaluatorStats, run_optimize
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
