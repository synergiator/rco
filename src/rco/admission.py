"""Pure resource-aware admission control for parallel worker execution.

Admission is a side-effect-free calculation over declared budgets and worker requests. It never
reads host resources, probes containers or touches Git or the filesystem. A caller declares the
host budgets (worker cap, total CPU, total RAM and disk budget) and, independently, any
container limits it wants enforced per worker.

Container limits are a separate declared constraint, not a quota derived from host resources:
a generous host budget never relaxes a container limit, and a container limit never enlarges the
host budget.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass

__all__ = [
    "AdmissionError",
    "Budgets",
    "ContainerLimits",
    "WorkerRequest",
    "admit",
]


class AdmissionError(ValueError):
    """A declared budget or worker request is invalid or impossible to admit."""


@dataclass(frozen=True, slots=True)
class Budgets:
    """Declared host-level admission budgets."""

    worker_cap: int
    total_cpu: float
    total_ram_mb: float
    total_disk_mb: float


@dataclass(frozen=True, slots=True)
class ContainerLimits:
    """Declared per-worker container limits, independent of host budgets."""

    cpu: float
    ram_mb: float
    disk_mb: float


@dataclass(frozen=True, slots=True)
class WorkerRequest:
    """One named worker's resource request."""

    worker_id: str
    cpu: float
    ram_mb: float
    disk_mb: float


def _positive_number(value: object, field: str, context: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AdmissionError(f"{context}.{field} must be a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise AdmissionError(f"{context}.{field} must be finite and positive, got {value!r}")
    return number


def _validate_budgets(budgets: Budgets) -> Budgets:
    if isinstance(budgets.worker_cap, bool) or not isinstance(budgets.worker_cap, int):
        raise AdmissionError(
            f"budgets.worker_cap must be an integer, got {budgets.worker_cap!r}"
        )
    if budgets.worker_cap < 1:
        raise AdmissionError(f"budgets.worker_cap must be at least 1, got {budgets.worker_cap!r}")
    return Budgets(
        worker_cap=budgets.worker_cap,
        total_cpu=_positive_number(budgets.total_cpu, "total_cpu", "budgets"),
        total_ram_mb=_positive_number(budgets.total_ram_mb, "total_ram_mb", "budgets"),
        total_disk_mb=_positive_number(budgets.total_disk_mb, "total_disk_mb", "budgets"),
    )


def _validate_container_limits(limits: ContainerLimits) -> ContainerLimits:
    return ContainerLimits(
        cpu=_positive_number(limits.cpu, "cpu", "container_limits"),
        ram_mb=_positive_number(limits.ram_mb, "ram_mb", "container_limits"),
        disk_mb=_positive_number(limits.disk_mb, "disk_mb", "container_limits"),
    )


def _validate_request(
    request: WorkerRequest,
    budgets: Budgets,
    container_limits: ContainerLimits | None,
) -> WorkerRequest:
    context = f"request[{request.worker_id!r}]"
    if not isinstance(request.worker_id, str) or not request.worker_id.strip():
        raise AdmissionError("worker request requires a non-empty worker_id")
    cpu = _positive_number(request.cpu, "cpu", context)
    ram_mb = _positive_number(request.ram_mb, "ram_mb", context)
    disk_mb = _positive_number(request.disk_mb, "disk_mb", context)
    if cpu > budgets.total_cpu:
        raise AdmissionError(
            f"{context} cpu {cpu:g} exceeds total CPU budget {budgets.total_cpu:g}"
        )
    if ram_mb > budgets.total_ram_mb:
        raise AdmissionError(
            f"{context} ram_mb {ram_mb:g} exceeds total RAM budget {budgets.total_ram_mb:g}"
        )
    if disk_mb > budgets.total_disk_mb:
        raise AdmissionError(
            f"{context} disk_mb {disk_mb:g} exceeds disk budget {budgets.total_disk_mb:g}"
        )
    if container_limits is not None:
        if cpu > container_limits.cpu:
            raise AdmissionError(
                f"{context} cpu {cpu:g} exceeds declared container limit {container_limits.cpu:g}"
            )
        if ram_mb > container_limits.ram_mb:
            raise AdmissionError(
                f"{context} ram_mb {ram_mb:g} exceeds declared container limit "
                f"{container_limits.ram_mb:g}"
            )
        if disk_mb > container_limits.disk_mb:
            raise AdmissionError(
                f"{context} disk_mb {disk_mb:g} exceeds declared container limit "
                f"{container_limits.disk_mb:g}"
            )
    return WorkerRequest(worker_id=request.worker_id, cpu=cpu, ram_mb=ram_mb, disk_mb=disk_mb)


def admit(
    budgets: Budgets,
    requests: Iterable[WorkerRequest],
    *,
    container_limits: ContainerLimits | None = None,
) -> tuple[WorkerRequest, ...]:
    """Admit workers in request order within the cap and resource budgets.

    Every request is validated before admission, so an impossible request is always rejected with
    :class:`AdmissionError` rather than silently dropped or admitted. Valid requests that do not
    fit the remaining cap or budgets are left out of the returned tuple.
    """
    validated_budgets = _validate_budgets(budgets)
    validated_limits = (
        _validate_container_limits(container_limits) if container_limits is not None else None
    )
    validated_requests = [
        _validate_request(request, validated_budgets, validated_limits) for request in requests
    ]

    admitted: list[WorkerRequest] = []
    used_cpu = 0.0
    used_ram = 0.0
    used_disk = 0.0
    for request in validated_requests:
        if len(admitted) >= validated_budgets.worker_cap:
            break
        if used_cpu + request.cpu > validated_budgets.total_cpu:
            continue
        if used_ram + request.ram_mb > validated_budgets.total_ram_mb:
            continue
        if used_disk + request.disk_mb > validated_budgets.total_disk_mb:
            continue
        admitted.append(request)
        used_cpu += request.cpu
        used_ram += request.ram_mb
        used_disk += request.disk_mb
    return tuple(admitted)
