"""Unit tests for the pure admission-control module."""

from __future__ import annotations

import dataclasses

import pytest

from rco.admission import AdmissionError, Budgets, ContainerLimits, WorkerRequest, admit


def _budgets(
    worker_cap: int = 8,
    total_cpu: float = 16,
    total_ram_mb: float = 32768,
    total_disk_mb: float = 100000,
) -> Budgets:
    return Budgets(
        worker_cap=worker_cap,
        total_cpu=total_cpu,
        total_ram_mb=total_ram_mb,
        total_disk_mb=total_disk_mb,
    )


def _worker(
    worker_id: str,
    cpu: float = 1,
    ram_mb: float = 1024,
    disk_mb: float = 1024,
) -> WorkerRequest:
    return WorkerRequest(worker_id=worker_id, cpu=cpu, ram_mb=ram_mb, disk_mb=disk_mb)


def test_cap_is_enforced_even_when_budgets_allow_more() -> None:
    workers = [_worker(f"w{i}") for i in range(6)]
    admitted = admit(
        _budgets(
            worker_cap=2, total_cpu=100, total_ram_mb=100000, total_disk_mb=100000
        ),
        workers,
    )
    assert [w.worker_id for w in admitted] == ["w0", "w1"]


def test_cpu_budget_is_enforced() -> None:
    workers = [_worker("a", cpu=2), _worker("b", cpu=2), _worker("c", cpu=2)]
    admitted = admit(_budgets(worker_cap=5, total_cpu=5), workers)
    assert [w.worker_id for w in admitted] == ["a", "b"]


def test_ram_budget_is_enforced() -> None:
    workers = [_worker("a", ram_mb=1024), _worker("b", ram_mb=2048), _worker("c", ram_mb=512)]
    admitted = admit(_budgets(worker_cap=5, total_ram_mb=3072), workers)
    assert [w.worker_id for w in admitted] == ["a", "b"]


def test_disk_budget_is_enforced() -> None:
    workers = [_worker("a", disk_mb=100), _worker("b", disk_mb=100), _worker("c", disk_mb=100)]
    admitted = admit(_budgets(worker_cap=5, total_disk_mb=250), workers)
    assert [w.worker_id for w in admitted] == ["a", "b"]


def test_sums_never_exceed_any_budget() -> None:
    budgets = _budgets(worker_cap=4, total_cpu=4, total_ram_mb=4096, total_disk_mb=4096)
    workers = [_worker(f"w{i}", cpu=1.5, ram_mb=1500, disk_mb=1500) for i in range(6)]
    admitted = admit(budgets, workers)
    assert sum(w.cpu for w in admitted) <= budgets.total_cpu
    assert sum(w.ram_mb for w in admitted) <= budgets.total_ram_mb
    assert sum(w.disk_mb for w in admitted) <= budgets.total_disk_mb
    assert len(admitted) <= budgets.worker_cap


def test_request_exceeding_total_budget_is_rejected() -> None:
    budgets = _budgets(worker_cap=2, total_cpu=4, total_ram_mb=4096, total_disk_mb=4096)
    with pytest.raises(AdmissionError, match="exceeds total CPU budget"):
        admit(budgets, [_worker("big", cpu=5)])
    with pytest.raises(AdmissionError, match="exceeds total RAM budget"):
        admit(budgets, [_worker("big", ram_mb=5000)])
    with pytest.raises(AdmissionError, match="exceeds disk budget"):
        admit(budgets, [_worker("big", disk_mb=5000)])


@pytest.mark.parametrize(
    ("cpu", "ram_mb", "disk_mb"),
    [
        (0, 1, 1),
        (-1, 1, 1),
        (1, 0, 1),
        (1, -2, 1),
        (1, 1, 0),
        (1, 1, -1),
        (float("nan"), 1, 1),
        (1, float("inf"), 1),
    ],
)
def test_non_positive_or_invalid_requests_are_rejected(
    cpu: float, ram_mb: float, disk_mb: float
) -> None:
    with pytest.raises(AdmissionError):
        admit(
            _budgets(),
            [WorkerRequest(worker_id="bad", cpu=cpu, ram_mb=ram_mb, disk_mb=disk_mb)],
        )


def test_impossible_request_is_rejected_even_after_cap_is_reached() -> None:
    budgets = _budgets(worker_cap=1, total_cpu=2, total_ram_mb=4096, total_disk_mb=4096)
    with pytest.raises(AdmissionError, match="exceeds total CPU budget"):
        admit(budgets, [_worker("ok"), _worker("impossible", cpu=99)])


def test_empty_worker_id_is_rejected() -> None:
    with pytest.raises(AdmissionError, match="worker_id"):
        admit(_budgets(), [_worker("  ")])


@pytest.mark.parametrize("cap", [0, -1])
def test_invalid_worker_cap_is_rejected(cap: int) -> None:
    with pytest.raises(AdmissionError, match="worker_cap"):
        admit(_budgets(worker_cap=cap), [_worker("a")])


def test_container_limits_are_separate_and_enforced_per_worker() -> None:
    limits = ContainerLimits(cpu=1, ram_mb=1024, disk_mb=2048)
    budgets = _budgets(worker_cap=8, total_cpu=64, total_ram_mb=65536, total_disk_mb=100000)
    with pytest.raises(AdmissionError, match="container limit"):
        admit(budgets, [_worker("a", cpu=2)], container_limits=limits)
    with pytest.raises(AdmissionError, match="container limit"):
        admit(budgets, [_worker("a", ram_mb=2048)], container_limits=limits)
    with pytest.raises(AdmissionError, match="container limit"):
        admit(budgets, [_worker("a", disk_mb=4096)], container_limits=limits)


def test_host_budget_does_not_relax_and_container_limit_does_not_expand_budget() -> None:
    limits = ContainerLimits(cpu=8, ram_mb=8192, disk_mb=8192)
    budgets = _budgets(worker_cap=4, total_cpu=4, total_ram_mb=4096, total_disk_mb=4096)
    admitted = admit(budgets, [_worker("a", cpu=2), _worker("b", cpu=2)], container_limits=limits)
    assert sum(w.cpu for w in admitted) <= budgets.total_cpu
    # Container limits alone do not admit a worker beyond the worker cap.
    capped = admit(
        _budgets(worker_cap=1, total_cpu=64, total_ram_mb=65536, total_disk_mb=100000),
        [_worker("a"), _worker("b")],
        container_limits=limits,
    )
    assert len(capped) == 1


def test_worker_requests_remain_unchanged_and_module_is_side_effect_free() -> None:
    worker = _worker("a", cpu=1.0, ram_mb=512.0, disk_mb=256.0)
    budgets = _budgets()
    before = dataclasses.astuple(budgets)
    admitted = admit(budgets, [worker])
    assert admitted == (worker,)
    assert dataclasses.astuple(budgets) == before
