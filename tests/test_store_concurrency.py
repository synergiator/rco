"""Concurrent writes must serialise cleanly and leave only complete records behind."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from rco.models import Candidate, Evaluation, Outcome
from rco.store import Store

THREADS = 2
WRITES_PER_THREAD = 25
SNAPSHOT_DIGEST = "a" * 40


def _evaluation(index: int) -> Evaluation:
    return Evaluation(
        candidate=Candidate((f"pr-{index}",)),
        outcome=Outcome.PASS if index % 2 == 0 else Outcome.TEST_FAILURE,
        duration_ms=index,
        detail=f"detail-{index}",
    )


def _write_batch(store: Store, worker: int, barrier) -> None:
    barrier.wait()
    for item in range(WRITES_PER_THREAD):
        index = worker * WRITES_PER_THREAD + item
        cache = f"cache-{index}"
        evaluation = _evaluation(index)
        assert store.put_evaluation(cache, SNAPSHOT_DIGEST, evaluation) is True
        store.save_checkpoint(
            f"run-{index}",
            SNAPSHOT_DIGEST,
            f"config-{worker}",
            "searching",
            {"index": index, "worker": worker, "item": item},
        )
        store.save_run(
            f"run-{index}", SNAPSHOT_DIGEST, f"config-{worker}", "ok", {"index": index}
        )


def _assert_complete(store: Store) -> None:
    total = THREADS * WRITES_PER_THREAD
    for index in range(total):
        evaluation = store.get_evaluation(f"cache-{index}")
        assert evaluation is not None, f"missing evaluation {index}"
        assert evaluation.candidate.ordered_ids == (f"pr-{index}",)
        assert evaluation.duration_ms == index
        assert evaluation.detail == f"detail-{index}"

        checkpoint = store.load_checkpoint(f"run-{index}")
        assert checkpoint is not None, f"missing checkpoint {index}"
        assert checkpoint["phase"] == "searching"
        assert checkpoint["index"] == index
        assert checkpoint["item"] == index % WRITES_PER_THREAD


def test_parallel_writes_through_one_store_leave_complete_records(tmp_path: Path) -> None:
    import threading

    barrier = threading.Barrier(THREADS, timeout=30)
    with Store(tmp_path / "state.sqlite3") as store, ThreadPoolExecutor(THREADS) as pool:
        futures = [
            pool.submit(_write_batch, store, worker, barrier) for worker in range(THREADS)
        ]
        for future in futures:
            future.result()

        assert store.count_evaluations(SNAPSHOT_DIGEST) == THREADS * WRITES_PER_THREAD
        _assert_complete(store)


def test_parallel_writes_through_separate_connections_leave_complete_records(
    tmp_path: Path,
) -> None:
    import threading

    path = tmp_path / "state.sqlite3"
    barrier = threading.Barrier(THREADS, timeout=30)
    stores = [Store(path) for _ in range(THREADS)]
    try:
        with ThreadPoolExecutor(THREADS) as pool:
            futures = [
                pool.submit(_write_batch, stores[worker], worker, barrier)
                for worker in range(THREADS)
            ]
            for future in futures:
                future.result()
        _assert_complete(stores[0])
    finally:
        for store in stores:
            store.close()

    reopened = Store(path)
    try:
        assert reopened.count_evaluations(SNAPSHOT_DIGEST) == THREADS * WRITES_PER_THREAD
        _assert_complete(reopened)
    finally:
        reopened.close()
