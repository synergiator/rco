import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from rco.config import RunConfig, VerificationConfig
from tests import fixtures


@pytest.fixture(scope="session")
def test_runner_cmd() -> list[str]:
    return [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]


def make_config(
    test_command: str, *, build: list[str] | None = None, policy: str = "final", **optimization
) -> RunConfig:
    return RunConfig.model_validate(
        {
            "verification": {
                "policy": policy,
                "backend": "local",
                "build": build if build is not None else [],
                "test": [test_command],
            },
            "optimization": {"workers": 1, **optimization},
        }
    )


@pytest.fixture
def repo_factory(tmp_path: Path):
    created: list[Path] = []

    def build(builder, name: str = "repo"):
        path = tmp_path / name
        repo = builder(path)
        created.append(path)
        return repo

    yield build
    for path in created:
        fixtures.cleanup(path)


def run_cli(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "rco.cli", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def rco_cli(tmp_path: Path):
    """Invoke the CLI as a module with PYTHONPATH pointing at src/."""

    def call(args: list[str]) -> subprocess.CompletedProcess[str]:
        import os

        env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")}
        return subprocess.run(
            [sys.executable, "-m", "rco.cli", *args],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    return call


def cleanup(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)


__all__ = ["VerificationConfig", "cleanup", "make_config", "run_cli"]
