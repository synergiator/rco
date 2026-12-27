"""Run-local inclusive timings. No candidate data or timing signal goes into search."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps


class Profile:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.start_cpu = time.process_time_ns()
        self.samples: dict[str, tuple[int, int]] = {}

    def add(self, name: str, duration: int) -> None:
        with self.lock:
            calls, ns = self.samples.get(name, (0, 0))
            self.samples[name] = calls + 1, ns + duration

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "process_cpu_seconds": (time.process_time_ns() - self.start_cpu) / 1e9,
                "inclusive": {
                    key: {"calls": calls, "seconds": ns / 1e9}
                    for key, (calls, ns) in sorted(self.samples.items())
                },
            }


_active: ContextVar[Profile | None] = ContextVar("rco_profile", default=None)


@contextmanager
def collect() -> Iterator[None]:
    token = _active.set(Profile())
    try:
        yield
    finally:
        _active.reset(token)


def report() -> dict:
    active = _active.get()
    return active.snapshot() if active else {}


def timed[**P, T](name: str) -> Callable[[Callable[P, T]], Callable[P, T]]:
    def decorate(function: Callable[P, T]) -> Callable[P, T]:
        @wraps(function)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> T:
            active = _active.get()
            if active is None:
                return function(*args, **kwargs)
            start = time.perf_counter_ns()
            try:
                return function(*args, **kwargs)
            finally:
                active.add(name, time.perf_counter_ns() - start)

        return wrapper

    return decorate
