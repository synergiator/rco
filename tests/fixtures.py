"""Real Git fixtures used by the integration and property tests.

Each fixture builds an actual repository with deterministic commits (fixed identities and
dates), a ``main`` branch and ``refs/heads/pr/<n>`` branches, so tests exercise real Git merge
semantics instead of mocks.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

FIXED_ENV = {
    "GIT_AUTHOR_NAME": "RCO Test",
    "GIT_AUTHOR_EMAIL": "rco-test@localhost.invalid",
    "GIT_COMMITTER_NAME": "RCO Test",
    "GIT_COMMITTER_EMAIL": "rco-test@localhost.invalid",
    "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+0000",
    "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+0000",
}

PYPROJECT = """
[project]
name = "pkg"
version = "0.0.0"
"""

CONFTEST = """
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "src"))
"""


def src(text: str) -> str:
    """Normalise a fixture source snippet (leading newline trimmed, 4-space dedent)."""
    lines = text.strip("\n").split("\n")
    indent = min(
        (len(line) - len(line.lstrip(" ")) for line in lines if line.strip()), default=0
    )
    return "\n".join(line[indent:] for line in lines) + "\n"


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        env={**os.environ, **FIXED_ENV, "GIT_CONFIG_GLOBAL": "/dev/null"},
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {completed.stderr}")
    return completed.stdout


@dataclass
class GitRepo:
    path: Path

    def __fspath__(self) -> str:
        return str(self.path)

    def __str__(self) -> str:
        return str(self.path)

    def __truediv__(self, other: str) -> Path:
        return self.path / other

    def head(self, ref: str = "main") -> str:
        return _git(self.path, "rev-parse", ref).strip()

    def commit(self, branch: str, files: dict[str, str], message: str) -> str:
        _git(self.path, "checkout", "-q", "-B", branch, "main")
        for relative, content in files.items():
            target = self.path / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(src(content), encoding="utf-8")
        _git(self.path, "add", "-A")
        _git(self.path, "commit", "-q", "-m", message)
        _git(self.path, "checkout", "-q", "main")
        return _git(self.path, "rev-parse", branch).strip()

    def pr_branch(self, pr_id: str, files: dict[str, str], message: str) -> str:
        return self.commit(f"pr/{pr_id}", files, message)


def _init(repo: Path) -> GitRepo:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "RCO Test")
    _git(repo, "config", "user.email", "rco-test@localhost.invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    return GitRepo(repo)


def _baseline(repo: Path, files: dict[str, str]) -> None:
    payload = {"pyproject.toml": PYPROJECT, "conftest.py": CONFTEST, **files}
    for relative, content in payload.items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(src(content), encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")


# --------------------------------------------------------------------------------------
# Scenario: all PRs compatible and independently green
# --------------------------------------------------------------------------------------


def build_all_compatible(destination: Path) -> GitRepo:
    repo = _init(destination)
    _baseline(
        repo.path,
        {
            "src/pkg/__init__.py": "",
            "src/pkg/core.py": """
                def value():
                    return 1
            """,
            "tests/test_core.py": """
                from pkg.core import value


                def test_value():
                    assert value() == 1
            """,
        },
    )
    for index, name in enumerate(("alpha", "beta", "gamma"), start=1):
        repo.pr_branch(
            str(index),
            {
                f"src/pkg/{name}.py": f"""
                    def {name}():
                        return '{name[0]}'
                """,
                f"tests/test_{name}.py": f"""
                    from pkg.{name} import {name}


                    def test_{name}():
                        assert {name}() == '{name[0]}'
                """,
            },
            f"pr {index}: add {name}",
        )
    return repo


# --------------------------------------------------------------------------------------
# Scenario: textual conflict between two PRs, third independent
# --------------------------------------------------------------------------------------


def build_textual_conflict(destination: Path) -> GitRepo:
    repo = _init(destination)
    _baseline(
        repo.path,
        {
            "src/pkg/__init__.py": "",
            "src/pkg/shared.py": "VALUE = 0\n",
            "tests/test_shared.py": """
                from pkg.shared import VALUE


                def test_value_in_range():
                    assert VALUE in (0, 1, 2)
            """,
        },
    )
    for pr_id, value in (("1", 1), ("2", 2)):
        repo.pr_branch(
            pr_id,
            {
                "src/pkg/shared.py": f"VALUE = {value}\n",
                "tests/test_value.py": f"""
                    from pkg.shared import VALUE


                    def test_value_is_{value}():
                        assert VALUE == {value}
                """,
            },
            f"pr {pr_id}: VALUE = {value}",
        )
    repo.pr_branch(
        "3",
        {
            "src/pkg/extra.py": """
                def extra():
                    return 3
            """,
            "tests/test_extra.py": """
                from pkg.extra import extra


                def test_extra():
                    assert extra() == 3
            """,
        },
        "pr 3: add extra",
    )
    return repo


# --------------------------------------------------------------------------------------
# Scenario: semantic (non-textual) conflict — merges cleanly, tests fail
# --------------------------------------------------------------------------------------


def build_semantic_conflict(destination: Path) -> GitRepo:
    """Two PRs each fine alone, merging cleanly, together violating a cross-PR invariant."""
    repo = _init(destination)
    _baseline(
        repo.path,
        {
            "src/pkg/__init__.py": "",
            "src/pkg/items.py": "MAX_ITEMS = 5\n",
            "src/pkg/batch.py": "BATCH = 2\n",
            "src/pkg/limits.py": """
                from pkg.batch import BATCH
                from pkg.items import MAX_ITEMS


                def page_budget() -> int:
                    return MAX_ITEMS * BATCH
            """,
            "tests/test_invariant.py": """
                from pkg.limits import page_budget


                def test_one_page_budget():
                    # A cross-module invariant: neither PR owns the product alone.
                    assert page_budget() <= 20
            """,
        },
    )
    repo.pr_branch(
        "1",
        {"src/pkg/items.py": "MAX_ITEMS = 8\n"},
        "pr 1: raise MAX_ITEMS to 8",
    )
    repo.pr_branch(
        "2",
        {"src/pkg/batch.py": "BATCH = 3\n"},
        "pr 2: raise BATCH to 3",
    )
    return repo


# --------------------------------------------------------------------------------------
# Scenario: non-monotonic — {1,2} fails, {1,2,3} passes
# --------------------------------------------------------------------------------------


def build_non_monotonic_repair(destination: Path) -> GitRepo:
    """Adding PR 3 repairs the failing pair {1,2}: {1,2} fails, {1,2,3} passes.

    PR 1 changes ``answer()`` to 2. PR 2 adds a consumer that scales ``answer()`` by
    ``compat.scale`` when that module exists, and otherwise by 2, asserting a doubled value.
    Alone each PR passes; together they disagree. PR 3 adds ``compat.scale = 1``, which
    reconciles them. Every PR touches disjoint files, so no merge conflicts obscure the point.
    """
    repo = _init(destination)
    _baseline(
        repo.path,
        {
            "src/pkg/__init__.py": "",
            "src/pkg/api.py": """
                def answer():
                    return 1
            """,
            "tests/test_api.py": """
                from pkg.api import answer


                def test_answer():
                    assert answer() == 1
            """,
        },
    )
    repo.pr_branch(
        "1",
        {
            "src/pkg/api.py": """
                def answer():
                    return 2
            """,
            "tests/test_api.py": """
                from pkg.api import answer


                def test_answer():
                    assert answer() == 2
            """,
        },
        "pr 1: answer returns 2",
    )
    repo.pr_branch(
        "2",
        {
            "src/pkg/consumer.py": """
                from pkg.api import answer

                try:
                    from pkg.compat import scale
                except ImportError:
                    scale = 2


                def doubled():
                    return answer() * scale
            """,
            "tests/test_consumer.py": """
                from pkg.consumer import doubled


                def test_doubled():
                    assert doubled() == 2
            """,
        },
        "pr 2: consumer doubles answer()",
    )
    repo.pr_branch(
        "3",
        {
            "src/pkg/compat.py": """
                scale = 1
            """,
        },
        "pr 3: add compat.scale = 1",
    )
    return repo


# --------------------------------------------------------------------------------------
# Scenario: individually failing PRs that succeed together
# --------------------------------------------------------------------------------------


def build_jointly_green(destination: Path) -> GitRepo:
    repo = _init(destination)
    _baseline(
        repo.path,
        {
            "src/pkg/__init__.py": "",
            "src/pkg/pair.py": """
                def left():
                    return 1


                def right():
                    return 2
            """,
            "tests/test_pair.py": """
                from pkg.pair import left, right


                def test_pair():
                    assert left() + right() == 3
            """,
        },
    )
    repo.pr_branch(
        "1",
        {
            "src/pkg/pair.py": """
                def left():
                    return 5


                def right():
                    return 2
            """,
        },
        "pr 1: left returns 5 (breaks the pair test alone)",
    )
    repo.pr_branch(
        "2",
        {
            "src/pkg/pair.py": """
                def left():
                    return 1


                def right():
                    return -2
            """,
        },
        "pr 2: right returns -2 (breaks the pair test alone)",
    )
    return repo


# --------------------------------------------------------------------------------------
# Scenario: order-dependent feasibility
# --------------------------------------------------------------------------------------


def build_order_dependent(destination: Path) -> GitRepo:
    """PR 1 renames a symbol; PR 2 consumes the new name. Only 1-then-2 builds."""
    repo = _init(destination)
    _baseline(
        repo.path,
        {
            "src/pkg/__init__.py": "",
            "src/pkg/renamed.py": "OLD = 1\n",
            "tests/test_renamed.py": """
                from pkg.renamed import OLD


                def test_old():
                    assert OLD == 1
            """,
        },
    )
    repo.pr_branch(
        "1",
        {
            "src/pkg/renamed.py": "NEW = 1\n",
            "tests/test_renamed.py": """
                from pkg.renamed import NEW


                def test_new():
                    assert NEW == 1
            """,
        },
        "pr 1: rename OLD to NEW",
    )
    repo.pr_branch(
        "2",
        {
            "src/pkg/consumer.py": """
                from pkg.renamed import NEW


                def consume():
                    return NEW
            """,
            "tests/test_consumer.py": """
                from pkg.consumer import consume


                def test_consume():
                    assert consume() == 1
            """,
        },
        "pr 2: consume NEW",
    )
    return repo


# --------------------------------------------------------------------------------------
# Scenario: a PR that fails verification on its own
# --------------------------------------------------------------------------------------


def build_one_broken(destination: Path) -> GitRepo:
    repo = _init(destination)
    _baseline(
        repo.path,
        {
            "src/pkg/__init__.py": "",
            "src/pkg/stable.py": """
                def stable():
                    return 0
            """,
            "tests/test_stable.py": """
                from pkg.stable import stable


                def test_stable():
                    assert stable() == 0
            """,
        },
    )
    repo.pr_branch(
        "1",
        {
            "src/pkg/good.py": """
                def good():
                    return 'ok'
            """,
            "tests/test_good.py": """
                from pkg.good import good


                def test_good():
                    assert good() == 'ok'
            """,
        },
        "pr 1: add good",
    )
    repo.pr_branch(
        "2",
        {
            "tests/test_broken.py": """
                def test_broken():
                    assert False, "this PR breaks the suite"
            """,
        },
        "pr 2: deliberately failing test",
    )
    return repo


def build_interactions_demo(destination: Path) -> GitRepo:
    """Six-PR fixture reproducing the demo's interaction mix.

    PR 1/2 conflict textually, PR 3/4 pass alone but break a cross-module invariant together,
    and PR 9 consumes a symbol that PR 10 renames — with the consumer numbered below the
    producer, so canonical order fails the prefix chain under the incremental policy.
    """
    repo = _init(destination)
    _baseline(
        repo.path,
        {
            "src/pkg/__init__.py": "",
            "src/pkg/shared.py": "VALUE = 0\n",
            "src/pkg/items.py": "MAX_ITEMS = 5\n",
            "src/pkg/batch.py": "BATCH = 2\n",
            "src/pkg/limits.py": """
                from pkg.batch import BATCH
                from pkg.items import MAX_ITEMS


                def page_budget() -> int:
                    return MAX_ITEMS * BATCH
            """,
            "src/pkg/renamed.py": "OLD = 1\n",
            "tests/test_shared.py": """
                from pkg.shared import VALUE


                def test_value_in_range():
                    assert VALUE in (0, 1, 2)
            """,
            "tests/test_invariant.py": """
                from pkg.limits import page_budget


                def test_one_page_budget():
                    assert page_budget() <= 20
            """,
            "tests/test_renamed.py": """
                from pkg.renamed import OLD


                def test_old():
                    assert OLD == 1
            """,
        },
    )
    repo.pr_branch(
        "1",
        {
            "src/pkg/shared.py": "VALUE = 1\n",
            "tests/test_one.py": """
                from pkg.shared import VALUE


                def test_one():
                    assert VALUE == 1
            """,
        },
        "pr 1: VALUE = 1",
    )
    repo.pr_branch(
        "2",
        {
            "src/pkg/shared.py": "VALUE = 2\n",
            "tests/test_two.py": """
                from pkg.shared import VALUE


                def test_two():
                    assert VALUE == 2
            """,
        },
        "pr 2: VALUE = 2",
    )
    repo.pr_branch("3", {"src/pkg/items.py": "MAX_ITEMS = 8\n"}, "pr 3: MAX_ITEMS = 8")
    repo.pr_branch("4", {"src/pkg/batch.py": "BATCH = 3\n"}, "pr 4: BATCH = 3")
    repo.pr_branch(
        "9",
        {
            "src/pkg/consumer.py": """
                from pkg.renamed import NEW


                def consume():
                    return NEW
            """,
            "tests/test_consumer.py": """
                from pkg.consumer import consume


                def test_consume():
                    assert consume() == 1
            """,
        },
        "pr 9: consume NEW before it exists",
    )
    repo.pr_branch(
        "10",
        {
            "src/pkg/renamed.py": "NEW = 1\n",
            "tests/test_renamed.py": """
                from pkg.renamed import NEW


                def test_new():
                    assert NEW == 1
            """,
        },
        "pr 10: rename OLD to NEW",
    )
    return repo


def cleanup(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)


PYTEST_COMMAND = f"{sys.executable} -m pytest -q -p no:cacheprovider"
