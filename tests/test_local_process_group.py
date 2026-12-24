"""Local steps run in their own process group and terminate descendants on timeout."""

from __future__ import annotations

import os
import shlex
import sys
import time

import pytest

from rco.config import RunConfig
from rco.models import Outcome
from rco.verification import Verifier


def _config(test: str, *, timeout_seconds: int = 600) -> RunConfig:
    return RunConfig.model_validate(
        {
            "verification": {
                "backend": "local",
                "test": [test],
                "timeout_seconds": timeout_seconds,
            }
        }
    )


def _process_is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups only")
def test_a_spawned_grandchild_is_gone_after_a_timeout(tmp_path):
    pidfile = tmp_path / "grandchild.pid"
    command = f"sleep 30 & echo $! > {shlex.quote(str(pidfile))}; wait"
    result = Verifier(_config(command, timeout_seconds=1)).verify(tmp_path)

    assert result.outcome is Outcome.TIMEOUT
    step = result.steps[0]
    assert step.timed_out is True
    assert step.exit_code is None
    grandchild = int(pidfile.read_text().strip())
    deadline = time.monotonic() + 2
    while _process_is_alive(grandchild) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _process_is_alive(grandchild), "the grandchild outlived the timed-out step"


def test_exit_code_124_is_reported_as_a_command_result(tmp_path):
    result = Verifier(_config("exit 124")).verify(tmp_path)

    step = result.steps[0]
    assert result.outcome is Outcome.TEST_FAILURE
    assert step.exit_code == 124
    assert step.timed_out is False
    assert step.start_failed is False
