"""The parallel scheduler is deterministic, bounded, single-flight and reserves first.

The defect these pin: applying results in worker completion order can change a decision and its
accounting; submitting duplicates pays twice; reserving after a batch can oversubscribe the
budget; and submitting a whole level at once ignores the configured batch bound.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace

from rco.config import RunConfig
from rco.models import Candidate, Evaluation, Outcome, Status
from rco.optimization import (
    DEFAULT_BATCH_SIZE,
    BudgetLedger,
    Relations,
    SearchResult,
    evaluate_batches,
    exhaustive_search,
    parallel_prefetch,
    search,
)
from rco.runner import BatchEvaluator, EvaluatorStats, build_report, render_markdown, run_optimize
from tests import fixtures
from tests.independent_oracle import Oracle, snapshot_of


def _config(
    *, mode: str, workers: int, budget: int = 100, seed: int = 17, worker_cap: int | None = None
) -> RunConfig:
    optimization = {
        "mode": mode,
        "ordering": "canonical",
        "workers": workers,
        "max_evaluations": budget,
    }
    if mode == "budgeted":
        optimization.update(seed=seed, solver={"enabled": False})
    payload: dict = {
        "verification": {"backend": "local", "test": ["true"]},
        "optimization": optimization,
    }
    if worker_cap is not None:
        payload["worker_budget"] = {"worker_cap": worker_cap}
    return RunConfig.model_validate(payload)


def _fail(order: tuple[str, ...]) -> Evaluation:
    return Evaluation(candidate=Candidate(order), outcome=Outcome.TEST_FAILURE, duration_ms=0)


def _out_of_order_batch(evaluate, chunks: list[list[tuple[str, ...]]]):
    def batch(orders):
        chunks.append(list(orders))
        results = [evaluate(order) for order in orders]
        return list(reversed(results)) if len(results) > 1 else results

    return batch


def _snapshot(result) -> dict:
    return {
        "status": result.status,
        "bounds": (result.lower_bound, result.upper_bound),
        "selected": result.selected,
        "accounting": (
            result.evaluations,
            result.physical_evaluations,
            result.cache_hits,
            result.replayed,
        ),
        "stops": (result.exhausted, result.deadline_reached, result.stop_reason),
        "orders": (result.attempted_orders, result.theoretical_orders),
        "notes": list(result.notes),
        "proofs": list(result.proofs),
        "incumbent": (
            (tuple(result.incumbent.candidate.ordered_ids), str(result.incumbent.outcome))
            if result.incumbent is not None
            else None
        ),
        "witnesses": [
            (tuple(item.candidate.ordered_ids), str(item.outcome)) for item in result.witnesses
        ],
    }


def test_exact_sweep_is_deterministic_under_out_of_order_completion():
    snapshot = snapshot_of(["1", "2", "3", "4"])
    passing = [("1", "2"), ("2", "1")]

    def evaluator():
        oracle = Oracle(passing)
        return lambda order: replace(
            oracle(order), from_cache=order in {("1", "3")}
        )

    serial = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=_config(mode="exact", workers=2),
        evaluate=evaluator(),
        relations=Relations(),
    )
    chunks: list[list[tuple[str, ...]]] = []
    parallel = exhaustive_search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=_config(mode="exact", workers=2),
        evaluate=evaluator(),
        relations=Relations(),
        batch=_out_of_order_batch(evaluator(), chunks),
    )

    assert _snapshot(parallel) == _snapshot(serial)
    assert chunks, "the injected out-of-order batch seam must be exercised"
    assert len(chunks) > 1, "the sweep is submitted in bounded chunks, never whole"
    assert max(len(chunk) for chunk in chunks) <= 2
    assert any(len(chunk) == 2 for chunk in chunks)
    assert parallel.cache_hits > 0


def test_adaptive_search_evaluates_serially_and_matches_the_serial_reference():
    # The adaptive stage loop evaluates one candidate at a time because each result can change
    # the next proposal, so the batch seam is never invoked on that path; the batched paths are
    # the exact sweep (tested above) and beam expansions.
    snapshot = snapshot_of(["1", "2", "3", "4", "5"])
    passing = [("1", "2"), ("1", "2", "3")]
    serial = search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=_config(mode="budgeted", workers=2, budget=40),
        evaluate=Oracle(passing),
    )
    chunks: list[list[tuple[str, ...]]] = []
    parallel = search(
        snapshot.canonical_ids,
        snapshot=snapshot,
        config=_config(mode="budgeted", workers=2, budget=40),
        evaluate=Oracle(passing),
        batch=_out_of_order_batch(Oracle(passing), chunks),
    )
    assert _snapshot(parallel) == _snapshot(serial)
    assert chunks == []


def test_duplicate_order_keys_are_single_flighted_across_batches():
    calls: list[tuple[str, ...]] = []
    chunks: list[list[tuple[str, ...]]] = []

    def evaluate(order):
        calls.append(order)
        return _fail(order)

    orders = [("1", "2"), ("1", "2"), ("2", "1"), ("1", "2"), ("3",), ("2", "1")]
    ledger = BudgetLedger(limit=10)
    outcomes = evaluate_batches(
        orders,
        evaluate=evaluate,
        batch=_out_of_order_batch(evaluate, chunks),
        ledger=ledger,
        batch_size=2,
    )
    assert calls == [("1", "2"), ("2", "1"), ("3",)]
    assert chunks == [[("1", "2"), ("2", "1")], [("3",)]]
    assert len(outcomes) == ledger.logical == ledger.physical == 3
    assert [order for order, _ in outcomes] == [("1", "2"), ("2", "1"), ("3",)]

    class FakeAllocator:
        @contextmanager
        def scope(self):
            yield object()

        def cleanup(self, scope, repo):
            pass

    class FakeInner:
        def __init__(self):
            self.stats = EvaluatorStats()
            self._allocator = FakeAllocator()
            self.repo = "/unused"
            self.calls: list[tuple[str, ...]] = []

        def __call__(self, order):
            self.calls.append(order)
            self.stats.record_logical()
            self.stats.record_physical()
            return _fail(order)

    inner = FakeInner()
    mapped = BatchEvaluator(inner, workers=2).map(
        [("1", "2"), ("1", "2"), ("2", "1"), ("1", "2")]
    )
    assert inner.calls == [("1", "2"), ("2", "1")]
    assert inner.stats.physical_calls == 2, "one physical evaluation per unique order key"
    assert inner.stats.logical_evaluations == 4
    assert [item.candidate.ordered_ids for item in mapped] == [
        ("1", "2"),
        ("1", "2"),
        ("2", "1"),
        ("1", "2"),
    ]


def test_budget_is_reserved_before_a_chunk_is_submitted_under_concurrency():
    orders = [(str(index),) for index in range(1, 11)]
    ledger = BudgetLedger(limit=6)
    chunks: list[list[tuple[str, ...]]] = []
    reserved_at_submission: list[int] = []
    calls: list[tuple[str, ...]] = []

    def evaluate(order):
        calls.append(order)
        return _fail(order)

    def batch(submitted):
        chunks.append(list(submitted))
        # Charged for the whole chunk before any evaluation runs, so parallel in-flight work
        # cannot oversubscribe the budget.
        reserved_at_submission.append(ledger.logical)
        assert ledger.logical >= len(calls) + len(submitted)
        return list(reversed([evaluate(order) for order in submitted]))

    outcomes = evaluate_batches(
        orders, evaluate=evaluate, batch=batch, ledger=ledger, batch_size=4
    )
    assert [len(chunk) for chunk in chunks] == [4, 2]
    assert reserved_at_submission == [4, 6], "budget is charged before each submission"
    assert ledger.logical == 6
    assert len(calls) == len(outcomes) == 6
    assert sum(len(chunk) for chunk in chunks) == 6


def test_bounded_batches_respect_configured_chunk_size():
    assert DEFAULT_BATCH_SIZE == 4
    orders = [(str(index),) for index in range(1, 11)]
    chunks: list[list[tuple[str, ...]]] = []
    ledger = BudgetLedger(limit=100)
    outcomes = parallel_prefetch(
        orders,
        evaluate=_fail,
        batch=_out_of_order_batch(_fail, chunks),
        limit=len(orders),
        ledger=ledger,
    )
    assert [len(chunk) for chunk in chunks] == [4, 4, 2]
    assert [item.candidate.ordered_ids for item in outcomes] == orders
    assert ledger.logical == len(orders)
    assert all(len(chunk) <= DEFAULT_BATCH_SIZE for chunk in chunks)


def test_stats_record_peak_concurrency_and_report_exposes_metrics():
    stats = EvaluatorStats()
    stats.record_concurrency(
        active=2,
        worker_cap=4,
        cpu=2.0,
        ram_mb=2048.0,
        disk_mb=51200.0,
        cpu_budget=8.0,
        ram_budget_mb=16384.0,
        disk_budget_mb=102400.0,
    )
    assert stats.peak_concurrency == 2
    assert stats.peak_workers == 2
    assert stats.worker_utilisation == 0.5
    assert stats.cpu_utilisation == 0.25
    assert stats.ram_utilisation == 0.125
    assert stats.disk_utilisation == 0.5
    report = build_report(
        snapshot=snapshot_of(["1"]),
        config=_config(mode="exact", workers=2, worker_cap=4),
        result=SearchResult(status=Status.UNKNOWN, upper_bound=1),
        base_evaluation=Evaluation(candidate=Candidate(()), outcome=Outcome.PASS, duration_ms=0),
        evaluator_stats=stats,
        relations=Relations(),
        elapsed_seconds=1.0,
        fresh=None,
        exported_ref=None,
        config_path=None,
    )
    accounting = report["accounting"]
    assert accounting["worker_cap"] == 4
    assert accounting["peak_concurrency"] == 2
    assert accounting["peak_workers"] == 2
    assert accounting["worker_utilisation"] == 0.5
    assert accounting["cpu_utilisation"] == 0.25
    assert accounting["ram_utilisation"] == 0.125
    assert accounting["disk_utilisation"] == 0.5
    assert accounting["peak_cpu"] == 2.0
    assert accounting["peak_ram_mb"] == 2048.0
    assert accounting["peak_disk_mb"] == 51200.0
    markdown = render_markdown(report)
    assert "peak 2 of 4 workers" in markdown
    assert "worker 50%" in markdown


def test_report_records_peak_concurrency_utilisation_and_worker_cap(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    report, _ = run_optimize(
        repo_path=str(repo.path),
        base_ref="main",
        config=_config(mode="exact", workers=2, budget=20, worker_cap=2),
        config_path=None,
        output_dir=tmp_path / "out",
    )
    accounting = report["accounting"]
    assert accounting["worker_cap"] == 2
    assert 1 <= accounting["peak_concurrency"] <= 2
    assert accounting["peak_workers"] == accounting["peak_concurrency"]
    for key in ("worker_utilisation", "cpu_utilisation", "ram_utilisation", "disk_utilisation"):
        assert 0.0 <= accounting[key] <= 1.0
    assert accounting["cpu_utilisation"] > 0
    assert accounting["peak_cpu"] <= 8.0
    assert accounting["peak_ram_mb"] <= 16384.0
    assert accounting["peak_disk_mb"] <= 102400.0
    assert accounting["logical_evaluations"] >= accounting["physical_calls"] > 0
    assert "concurrency" in render_markdown(report)
