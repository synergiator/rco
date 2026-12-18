"""End-to-end demonstration: build a demo repository with four PRs and optimize it.

The demo repository contains the interactions that make RCO necessary:

- PR 1 and PR 2 both edit the same line of ``src/pkg/shared.py``  -> textual conflict;
- PR 3 and PR 4 each pass alone but together exceed a page budget -> semantic conflict;
- PR 5 renames a symbol and PR 6 consumes it                     -> order dependence.

Run it with ``uv run python examples/demo.py``. It builds the repository under a temporary
directory, runs the optimizer twice (``final`` and ``incremental`` policy), and prints the
resulting Markdown reports.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rco.config import RunConfig, VerificationPolicy  # noqa: E402
from rco.runner import render_markdown, run_optimize  # noqa: E402

GIT_ENV = {
    "GIT_AUTHOR_NAME": "RCO Demo",
    "GIT_AUTHOR_EMAIL": "demo@localhost.invalid",
    "GIT_COMMITTER_NAME": "RCO Demo",
    "GIT_COMMITTER_EMAIL": "demo@localhost.invalid",
    "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+0000",
    "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+0000",
}

FILES = {
    "conftest.py": """
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "src"))
""",
    "pyproject.toml": '[project]\nname = "demo"\nversion = "0.0.0"\n',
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
}

PRS = [
    (
        "1",
        {
            "src/pkg/shared.py": "VALUE = 1\n",
            "tests/test_one.py": (
                "from pkg.shared import VALUE\n\n\n"
                "def test_one():\n    assert VALUE == 1\n"
            ),
        },
        "pr 1: VALUE = 1",
    ),
    (
        "2",
        {
            "src/pkg/shared.py": "VALUE = 2\n",
            "tests/test_two.py": (
                "from pkg.shared import VALUE\n\n\n"
                "def test_two():\n    assert VALUE == 2\n"
            ),
        },
        "pr 2: VALUE = 2",
    ),
    ("3", {"src/pkg/items.py": "MAX_ITEMS = 8\n"}, "pr 3: raise MAX_ITEMS to 8"),
    ("4", {"src/pkg/batch.py": "BATCH = 3\n"}, "pr 4: raise BATCH to 3"),
    (
        "5",
        {
            "src/pkg/renamed.py": "NEW = 1\n",
            "tests/test_renamed.py": (
                "from pkg.renamed import NEW\n\n\ndef test_new():\n    assert NEW == 1\n"
            ),
        },
        "pr 5: rename OLD to NEW",
    ),
    (
        "6",
        {
            "src/pkg/consumer.py": (
                "from pkg.renamed import NEW\n\n\ndef consume():\n    return NEW\n"
            ),
            "tests/test_consumer.py": (
                "from pkg.consumer import consume\n\n\ndef test_consume():\n"
                "    assert consume() == 1\n"
            ),
        },
        "pr 6: consume NEW",
    ),
]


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


def build(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "RCO Demo")
    git(repo, "config", "user.email", "demo@localhost.invalid")
    git(repo, "config", "commit.gpgsign", "false")
    for relative, content in FILES.items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content.lstrip("\n"), encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    for pr_id, files, message in PRS:
        git(repo, "checkout", "-q", "-B", f"pr/{pr_id}", "main")
        for relative, content in files.items():
            target = repo / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", message)
        git(repo, "checkout", "-q", "main")


def main() -> int:
    python = sys.executable
    config = RunConfig.model_validate(
        {
            "verification": {
                "backend": "local",
                "policy": "final",
                "build": [f"{python} -m compileall -q src"],
                "test": [f"{python} -m pytest -q -p no:cacheprovider"],
            },
            "optimization": {"mode": "budgeted", "workers": 4, "max_evaluations": 200},
        }
    )

    root = Path(tempfile.mkdtemp(prefix="rco-demo-"))
    try:
        repo = root / "repo"
        build(repo)
        reports = []
        for policy in (VerificationPolicy.FINAL, VerificationPolicy.INCREMENTAL):
            run_config = config.model_copy(deep=True)
            run_config.verification.policy = policy
            report, _ = run_optimize(
                repo_path=str(repo),
                base_ref="main",
                config=run_config,
                config_path=None,
                output_dir=root / f"out-{policy}",
            )
            reports.append(report)
        for report in reports:
            print(render_markdown(report))
            print("-" * 78)
        return 0
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
