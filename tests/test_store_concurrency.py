"""Concurrent writes must serialise cleanly and leave only complete records behind."""

from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import rco.store as store_module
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


class _InterruptingConnection:
    """Raise once on COMMIT, after the INSERT has executed inside the transaction."""

    def __init__(self, inner, interrupt: BaseException) -> None:
        self.inner = inner
        self.interrupt = interrupt

    def execute(self, sql, *args, **kwargs):
        if sql.strip().upper().startswith("COMMIT") and self.interrupt is not None:
            exc, self.interrupt = self.interrupt, None
            raise exc
        return self.inner.execute(sql, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self.inner, name)


@pytest.mark.parametrize(
    "interrupt",
    [RuntimeError("write failed"), KeyboardInterrupt()],
    ids=["failure", "cancelled"],
)
def test_interrupted_store_write_leaves_no_partial_row(tmp_path: Path, interrupt) -> None:
    path = tmp_path / "state.sqlite3"
    with Store(path) as store:
        seeded = _evaluation(0)
        assert store.put_evaluation("seeded", SNAPSHOT_DIGEST, seeded) is True

        original = store._conn
        store._conn = _InterruptingConnection(original, interrupt)
        try:
            with pytest.raises(type(interrupt)):
                store.put_evaluation("interrupted", SNAPSHOT_DIGEST, _evaluation(1))
        finally:
            store._conn = original

        assert store.get_evaluation("interrupted") is None
        unchanged = store.get_evaluation("seeded")
        assert unchanged is not None
        assert unchanged.candidate.ordered_ids == ("pr-0",)
        assert unchanged.duration_ms == 0
        assert unchanged.detail == "detail-0"
        assert store.count_evaluations(SNAPSHOT_DIGEST) == 1
        assert original.in_transaction is False

    reopened = Store(path)
    try:
        assert reopened.get_evaluation("interrupted") is None
        assert reopened.count_evaluations(SNAPSHOT_DIGEST) == 1
    finally:
        reopened.close()


class _WalRefusingConnection:
    """Refuse the WAL pragma a bounded number of times, then delegate to the real connection."""

    def __init__(self, inner, refusals: int) -> None:
        self.inner = inner
        self.refusals = refusals
        self.wal_attempts = 0

    def execute(self, sql, *args, **kwargs):
        if sql.strip().upper().startswith("PRAGMA JOURNAL_MODE=WAL"):
            self.wal_attempts += 1
            if self.refusals > 0:
                self.refusals -= 1
                raise sqlite3.OperationalError("database is locked")
        return self.inner.execute(sql, *args, **kwargs)

    def __setattr__(self, name, value):
        if name in ("inner", "refusals", "wal_attempts"):
            object.__setattr__(self, name, value)
        else:
            setattr(self.inner, name, value)

    def __getattr__(self, name):
        return getattr(self.inner, name)


def test_store_open_retries_a_concurrent_wal_switch_refusal(tmp_path, monkeypatch):
    real_connect = sqlite3.connect
    created = []

    def connect(*args, **kwargs):
        wrapper = _WalRefusingConnection(real_connect(*args, **kwargs), refusals=2)
        created.append(wrapper)
        return wrapper

    monkeypatch.setattr(sqlite3, "connect", connect)
    with Store(tmp_path / "state.sqlite3") as store:
        assert created[0].wal_attempts == 3
        journal = store._conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert journal == "wal"
        assert store.put_evaluation("seeded", SNAPSHOT_DIGEST, _evaluation(0)) is True


def test_store_open_propagates_a_persistent_wal_lock_within_the_deadline(tmp_path, monkeypatch):
    real_connect = sqlite3.connect
    created = []

    def connect(*args, **kwargs):
        wrapper = _WalRefusingConnection(real_connect(*args, **kwargs), refusals=10_000)
        created.append(wrapper)
        return wrapper

    monkeypatch.setattr(sqlite3, "connect", connect)
    monkeypatch.setattr(store_module, "_WAL_LOCK_TIMEOUT_S", 0.05)
    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        Store(tmp_path / "state.sqlite3")
    assert created[0].wal_attempts >= 1


def test_store_open_propagates_non_lock_errors_without_retrying(tmp_path, monkeypatch):
    real_connect = sqlite3.connect
    created = []

    class _Refusing(_WalRefusingConnection):
        def execute(self, sql, *args, **kwargs):
            if sql.strip().upper().startswith("PRAGMA JOURNAL_MODE=WAL"):
                self.wal_attempts += 1
                raise sqlite3.OperationalError("attempt to write a readonly database")
            return self.inner.execute(sql, *args, **kwargs)

    def connect(*args, **kwargs):
        wrapper = _Refusing(real_connect(*args, **kwargs), refusals=0)
        created.append(wrapper)
        return wrapper

    monkeypatch.setattr(sqlite3, "connect", connect)
    with pytest.raises(sqlite3.OperationalError, match="readonly database"):
        Store(tmp_path / "state.sqlite3")
    assert created[0].wal_attempts == 1
