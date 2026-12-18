"""Container backend tests.

Marked ``docker`` and skipped when no engine is available. The container backend is the
intended verification path for untrusted PR code, so it needs a real execution test rather
than only argv inspection.
"""

from __future__ import annotations

import shutil
import subprocess

import pytest

from rco.config import RunConfig
from rco.models import Outcome
from rco.runner import run_optimize
from tests import fixtures

pytestmark = pytest.mark.docker


def _engine_available() -> bool:
    engine = shutil.which("docker") or shutil.which("podman")
    if not engine:
        return False
    completed = subprocess.run(
        [engine, "info"], capture_output=True, text=True, check=False, timeout=60
    )
    return completed.returncode == 0


requires_engine = pytest.mark.skipif(
    not _engine_available(), reason="no working Docker-compatible engine"
)


@requires_engine
def test_container_backend_verifies_a_real_repository(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    config = RunConfig.model_validate(
        {
            "verification": {
                "backend": "container",
                "image": "python:3.12-slim",
                "test": ["python -c 'import sys; sys.exit(0)'"],
            },
            "optimization": {"mode": "exact", "workers": 2},
        }
    )
    report, result = run_optimize(
        repo_path=str(repo),
        base_ref="main",
        config=config,
        config_path=None,
        output_dir=tmp_path / "out",
    )
    assert report["base_verification"]["outcome"] == str(Outcome.PASS)
    assert report["selected_count"] == 3
    assert report["release_candidate"]["verified"] is True


@requires_engine
def test_container_network_is_actually_disabled(repo_factory, tmp_path):
    """A gate that needs the network must fail when resources.network is false."""
    repo = repo_factory(fixtures.build_all_compatible)
    offline_probe = (
        "python -c 'import socket; socket.create_connection((\"1.1.1.1\", 53), 2); '"
    )
    config = RunConfig.model_validate(
        {
            "verification": {
                "backend": "container",
                "image": "python:3.12-slim",
                "test": [offline_probe],
            },
            "optimization": {"mode": "exact"},
        }
    )
    report, _ = run_optimize(
        repo_path=str(repo),
        base_ref="main",
        config=config,
        config_path=None,
        output_dir=tmp_path / "out",
    )
    assert report["base_verification"]["outcome"] != str(Outcome.PASS)
    assert report["selected_count"] == 0


@requires_engine
def test_container_gate_failure_is_a_candidate_failure(repo_factory, tmp_path):
    repo = repo_factory(fixtures.build_all_compatible)
    config = RunConfig.model_validate(
        {
            "verification": {
                "backend": "container",
                "image": "python:3.12-slim",
                "test": ["python -c 'raise SystemExit(3)'"],
            },
            "optimization": {"mode": "exact"},
        }
    )
    report, _ = run_optimize(
        repo_path=str(repo),
        base_ref="main",
        config=config,
        config_path=None,
        output_dir=tmp_path / "out",
    )
    assert report["base_verification"]["outcome"] == str(Outcome.TEST_FAILURE)
