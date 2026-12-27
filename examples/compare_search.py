"""Small cold-run comparisons over real Git fixtures. Run from the checkout as a module."""

import json
import platform
import tempfile
from pathlib import Path

from rco.config import RunConfig
from rco.git_ops import git_version
from rco.runner import run_optimize
from tests.fixtures import build_all_compatible, build_interactions_demo


def measure(root, repo, name, policy, gate, **options):
    config = RunConfig.model_validate(
        {
            "optimization": {"workers": 1, **options},
            "verification": {"policy": policy, "test": [gate]},
        }
    )
    report, result = run_optimize(
        repo_path=str(repo),
        base_ref="main",
        config_path=None,
        config=config,
        output_dir=root / name,
    )
    accounting = report["accounting"]
    return {
        "name": name,
        "snapshot": report["snapshot"]["digest"],
        "policy": policy,
        "options": options,
        "selected": report["selected_prs"],
        "status": str(result.status),
        "upper_bound": result.upper_bound,
        "verified": report["verification_result"] == "PASS",
        "commit": (report["release_candidate"] or {}).get("result_sha"),
        "evaluations": result.evaluations,
        "physical": accounting["physical_calls"],
        "pruned": accounting["orders_pruned"],
        "elapsed_seconds": accounting["elapsed_seconds"],
        "git_calls": accounting["profile"]["inclusive"]["git"]["calls"],
        "test_executions": accounting["test_executions"],
    }


def compare(root):
    rows = []
    for name, policy, gate, variant in (
        ("clean", "final", "test -e src/pkg/core.py", {"object_integration": True}),
        ("broken", "incremental", "test ! -e src/pkg/alpha.py", {"prefix_pruning": True}),
    ):
        for suffix, options in (("reference", {}), ("experiment", variant)):
            label = name + "-" + suffix
            repo = build_all_compatible(root / (label + "-repo"))
            repo.pr_branch("4", {"four.py": "VALUE = 4"}, "fourth PR")
            rows.append(measure(root, repo, label, policy, gate, mode="exact", **options))
        if not rows[-1]["verified"] or rows[-1]["commit"] != rows[-2]["commit"]:
            raise RuntimeError(f"release differs for {name}")

    # Short gate for the fixture's semantic page-budget and consumer/producer constraints.
    gate = (
        "PYTHONPATH=src python -c 'from pkg.limits import page_budget; assert page_budget() <= 20' "
        "&& { test ! -f src/pkg/consumer.py || PYTHONPATH=src python -c 'import pkg.consumer'; }"
    )
    oracle = None
    for name, options in (
        ("exhaustive", dict(mode="exact")),
        ("baseline", dict(max_evaluations=12)),
        ("size", dict(max_evaluations=12, adaptive=dict(rounds=10, bayesian=False))),
        ("bayes-no-overlap", dict(max_evaluations=12, adaptive=dict(rounds=10, overlap_cost=0))),
        ("bayes", dict(max_evaluations=12, adaptive=dict(rounds=10))),
        ("anneal", dict(max_evaluations=12, adaptive=dict(rounds=10, sampler="anneal"))),
        ("qaoa", dict(max_evaluations=12, adaptive=dict(rounds=10, sampler="qaoa"))),
    ):
        repo = build_interactions_demo(root / (name + "-repo"))
        row = measure(root, repo, name, "final", gate, **options)
        if name == "exhaustive":
            if row["status"] != "OPTIMAL" or not row["verified"]:
                raise RuntimeError("no exhaustive reference")
            oracle = len(row["selected"])
        elif row["evaluations"] > 12:
            raise RuntimeError("budget exceeded")
        if not len(row["selected"]) <= oracle <= row["upper_bound"]:
            raise RuntimeError(f"invalid bounds for {name}")
        rows.append(row)
    return rows


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        print(
            json.dumps(
                {
                    "python": platform.python_version(),
                    "git": git_version(),
                    "results": compare(Path(tmp)),
                },
                indent=2,
            )
        )
