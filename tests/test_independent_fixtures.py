"""Disposable Git fixtures built only from the Git CLI, independent of production RCO.

The pack ships this as a self-test of its own fixture builder: the fixtures are used to judge
production code, so a fixture bug would silently fake a result. It passes on the current checkout
and imports nothing from ``rco``.

Adapted from the review pack's ``git_fixture.py`` and ``validation/test_git_fixture.py``. The pack
has no licence file; this is a re-implementation against this repository's test conventions rather
than a verbatim copy.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_TERMINAL_PROMPT": "0",
}


def git(repo: Path, *args: str) -> str:
    """Run one Git command against ``repo`` and return stripped stdout."""
    completed = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return completed.stdout.strip()


def git_run(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run Git allowing a non-zero exit; the caller inspects the result."""
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=60,
    )


def make_repo(path: Path, count: int = 3, *, conflicts: bool = False) -> Path:
    """A repository with ``count`` PR branches off ``main``.

    With ``conflicts`` every PR edits ``base.txt``, so any two conflict textually. Otherwise each
    PR adds its own ``pr<n>.txt`` and they merge cleanly in any order.
    """
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-b", "main")
    git(path, "config", "user.name", "RCO Test")
    git(path, "config", "user.email", "test@example.invalid")
    git(path, "config", "commit.gpgsign", "false")
    (path / "base.txt").write_text("base\n", encoding="utf-8")
    git(path, "add", ".")
    git(path, "commit", "-m", "base")
    for index in range(1, count + 1):
        git(path, "checkout", "-b", f"pr/{index}", "main")
        name = "base.txt" if conflicts else f"pr{index}.txt"
        (path / name).write_text(f"PR {index}\n", encoding="utf-8")
        git(path, "add", ".")
        git(path, "commit", "-m", f"PR {index}")
    git(path, "checkout", "main")
    return path


@pytest.fixture
def isolated_git(monkeypatch):
    """Keep fixture Git isolated from user and system configuration."""
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        monkeypatch.delenv(key, raising=False)
    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)


def test_compatible_fixture_merges_all_prs(isolated_git, tmp_path):
    repo = make_repo(tmp_path / "repo", 3)
    base = git(repo, "rev-parse", "main")
    assert all(not (repo / f"pr{index}.txt").exists() for index in range(1, 4))

    git(repo, "checkout", "--detach", base)
    for index in range(1, 4):
        git(repo, "merge", "--no-ff", "-m", f"merge {index}", f"pr/{index}")

    assert all((repo / f"pr{index}.txt").exists() for index in range(1, 4))
    # Merging detached heads must not advance main.
    assert git(repo, "rev-parse", "main") == base


def test_conflicting_fixture_produces_a_real_unmerged_index(isolated_git, tmp_path):
    repo = make_repo(tmp_path / "repo", 2, conflicts=True)
    git(repo, "checkout", "--detach", "main")
    git(repo, "merge", "--no-ff", "-m", "merge 1", "pr/1")

    merged = git_run(repo, "merge", "--no-ff", "-m", "merge 2", "pr/2")
    assert merged.returncode != 0
    # The conflict is real, not a missing ref or a dirty tree: Git reports an unmerged path.
    assert git(repo, "diff", "--name-only", "--diff-filter=U") == "base.txt"
    git(repo, "merge", "--abort")
