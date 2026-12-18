"""End-to-end demonstration of RCO on two purpose-built repositories.

**Interactions repository** (six PRs, run under both ordering policies):

- PR 1 and PR 2 both rewrite the same line of ``src/pkg/shared.py``      -> textual conflict;
- PR 3 and PR 4 each pass alone but together exceed a page budget        -> semantic conflict;
- PR 9 consumes a symbol that PR 10 renames                              -> order dependence,
  with the *canonical* order (9 before 10) being the failing one, so permutation ordering finds
  a candidate that canonical ordering cannot.

**Repair repository** (three PRs, run in exact mode):

- PR 5 and PR 6 disagree about ``answer()``; PR 7 adds the shim that reconciles them. The pair
  ``{5,6}`` fails and ``{5,6,7}`` passes, so no downward-closed search can reach the optimum.

Run with ``uv run python examples/demo.py``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rco.config import OrderingPolicy, RunConfig, VerificationPolicy  # noqa: E402
from rco.runner import render_markdown, run_optimize  # noqa: E402

GIT_ENV = {
    "GIT_AUTHOR_NAME": "RCO Demo",
    "GIT_AUTHOR_EMAIL": "demo@localhost.invalid",
    "GIT_COMMITTER_NAME": "RCO Demo",
    "GIT_COMMITTER_EMAIL": "demo@localhost.invalid",
    "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+0000",
    "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+0000",
}

CONFTEST = """
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "src"))
"""

PYPROJECT = '[project]\nname = "demo"\nversion = "0.0.0"\n'


def git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        env={**os.environ, **GIT_ENV, "GIT_CONFIG_GLOBAL": "/dev/null"},
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {completed.stderr}")
    return completed.stdout


def init(repo: Path, files: dict[str, str]) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "RCO Demo")
    git(repo, "config", "user.email", "demo@localhost.invalid")
    git(repo, "config", "commit.gpgsign", "false")
    write(repo, {"conftest.py": CONFTEST, "pyproject.toml": PYPROJECT, **files})
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")


def dedent(text: str) -> str:
    """Normalise an indented inline snippet into a valid file body."""
    lines = text.strip("\n").split("\n")
    indent = min(
        (len(line) - len(line.lstrip(" ")) for line in lines if line.strip()), default=0
    )
    return "\n".join(line[indent:] for line in lines) + "\n"


def write(repo: Path, files: dict[str, str]) -> None:
    for relative, content in files.items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(dedent(content), encoding="utf-8")


def branch(repo: Path, pr_id: str, files: dict[str, str], message: str) -> None:
    git(repo, "checkout", "-q", "-B", f"pr/{pr_id}", "main")
    write(repo, files)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    git(repo, "checkout", "-q", "main")


# --------------------------------------------------------------------------------------
# Interactions repository
# --------------------------------------------------------------------------------------


def build_interactions(repo: Path) -> None:
    init(
        repo,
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

    # PR 1 / PR 2 — same line, textual conflict.
    branch(
        repo,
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
    branch(
        repo,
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

    # PR 3 / PR 4 — disjoint files, clean merge, together break a cross-module invariant.
    branch(repo, "3", {"src/pkg/items.py": "MAX_ITEMS = 8\n"}, "pr 3: raise MAX_ITEMS to 8")
    branch(repo, "4", {"src/pkg/batch.py": "BATCH = 3\n"}, "pr 4: raise BATCH to 3")

    # PR 9 / PR 10 — the consumer is numbered *below* the rename, so canonical order fails
    # and only an alternative order works.
    branch(
        repo,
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
        "pr 9: consume NEW (before the rename exists)",
    )
    branch(
        repo,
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


# --------------------------------------------------------------------------------------
# Repair repository
# --------------------------------------------------------------------------------------


def build_repair(repo: Path) -> None:
    init(
        repo,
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
    branch(
        repo,
        "5",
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
        "pr 5: answer returns 2",
    )
    branch(
        repo,
        "6",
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
        "pr 6: consumer doubles answer()",
    )
    branch(
        repo,
        "7",
        {"src/pkg/compat.py": "scale = 1\n"},
        "pr 7: add compat.scale = 1",
    )


# --------------------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------------------


def base_config(python: str, **optimization) -> RunConfig:
    return RunConfig.model_validate(
        {
            "verification": {
                "backend": "local",
                "policy": "final",
                "build": [f"{python} -m compileall -q src"],
                "test": [f"{python} -m pytest -q -p no:cacheprovider"],
            },
            "optimization": {"workers": 4, **optimization},
        }
    )


def main() -> int:
    python = sys.executable
    root = Path(tempfile.mkdtemp(prefix="rco-demo-"))
    try:
        runs: list[tuple[str, RunConfig, Path]] = []

        interactions = root / "interactions"
        build_interactions(interactions)
        # ``final`` is order-insensitive for ordinary content edits; ``incremental`` is where the
        # ordering policy changes the answer, because every prefix must build and pass.
        for policy, ordering in (
            (VerificationPolicy.FINAL, OrderingPolicy.CANONICAL),
            (VerificationPolicy.FINAL, OrderingPolicy.PERMUTATION),
            (VerificationPolicy.INCREMENTAL, OrderingPolicy.CANONICAL),
            (VerificationPolicy.INCREMENTAL, OrderingPolicy.PERMUTATION),
        ):
            config = base_config(python, mode="budgeted", max_evaluations=400)
            config.optimization.ordering = ordering
            config.verification.policy = policy
            runs.append(
                (
                    f"interactions / policy={policy} / ordering={ordering}",
                    config,
                    interactions,
                )
            )

        repair = root / "repair"
        build_repair(repair)
        runs.append(
            ("repair / exact", base_config(python, mode="exact"), repair)
        )

        for index, (label, config, repo) in enumerate(runs):
            report, _ = run_optimize(
                repo_path=str(repo),
                base_ref="main",
                config=config,
                config_path=None,
                output_dir=root / f"out-{index}",
            )
            print(f"\n{'=' * 78}\n# RUN: {label}\n{'=' * 78}")
            print(render_markdown(report))
        return 0
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
