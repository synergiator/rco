"""Reproduce the MCTS ablations with python -m examples.compare_mcts from checkout.

Only the git track runs Git and shell gates. The synthetic track uses deterministic in-memory
evaluators, paired by queue size, policy and seed. Fixture answers stay inside the evaluator.
"""

from __future__ import annotations

import argparse
import json
import platform
import random
import tempfile
import time
from pathlib import Path

from rco.config import RunConfig
from rco.git_ops import git_version
from rco.models import Candidate, Evaluation, Outcome, PullRequest, Snapshot, digest
from rco.optimization import search
from rco.runner import run_optimize
from tests.fixtures import _baseline, _init, build_interactions_demo

METHODS = ("baseline", "alns", "flat", "mcts")
EXTRA = ("no_bayes", "mcts_alns", "flat_alns", "mcts_halving", "flat_halving")
DEMO_GATE = (
    "PYTHONPATH=src python -c 'from pkg.limits import page_budget; assert page_budget() <= 20' "
    "&& { test ! -f src/pkg/consumer.py || PYTHONPATH=src python -c 'import pkg.consumer'; }"
)


def options(method, seed, budget, ordering):
    config = dict(
        workers=1,
        max_evaluations=budget,
        seed=seed,
        ordering=ordering,
        max_permutations_per_subset=3,
    )
    if method == "exact":
        config.update(mode="exact", max_evaluations=None)
    elif method == "alns":
        config.update(adaptive=dict(rounds=budget, width=32))
    elif method in ("flat", "mcts", *EXTRA):
        hybrid = method.endswith("_alns")
        config.update(
            mcts=dict(
                rounds=max(1, budget // 2) if hybrid else budget,
                width=32,
                simulations=0 if method.startswith("flat") else 64,
                halving_after=6 if method.endswith("_halving") else 0,
            ),
            adaptive=dict(bayesian=method != "no_bayes", rounds=budget if hybrid else 0),
        )
    elif method != "baseline":
        raise ValueError(method)
    return config


def queue(n, seed, density):
    # Disjoint 12-PR blocks with two textual conflicts, a semantic pair, a producer/consumer,
    # and a non-monotone repair triple. Unrelated PRs fill the rest of the queue.
    ids = tuple(str(i) for i in range(1, n + 1))
    shuffled = list(ids)
    random.Random(seed).shuffle(shuffled)
    groups = 1 if density == "sparse" else max(1, n // 16)
    blocks = [shuffled[i * 12 : i * 12 + 12] for i in range(groups)]
    files = {pr: f"changes/{pr}" for pr in ids}
    for block in blocks:
        files[block[1]] = files[block[0]]
        files[block[3]] = files[block[2]]
    return ids, files, blocks


def large_git(path, n, seed, density):
    ids, files, blocks = queue(n, seed, density)
    repo = _init(path)
    checks = []
    for block in blocks:
        a, b, consumer, producer, x, y, fix = block[4:11]
        checks.extend(
            (
                f"! (test -e changes/{a} && test -e changes/{b}) || exit 1",
                f"test ! -e changes/{consumer} || test -e changes/{producer} || exit 1",
                f"test ! -e changes/{x} || test ! -e changes/{y} || "
                f"test -e changes/{fix} || exit 1",
            )
        )
    _baseline(path, {"gate.sh": "\n".join(checks) + "\n"})
    for pr in ids:
        repo.pr_branch(pr, {files[pr]: pr}, f"change {pr}")
    return "sh gate.sh"


def synthetic(n, seed, density, policy):
    ids, files, blocks = queue(n, seed, density)
    snap = Snapshot(
        repo_path="/nonexistent/rco-synthetic",
        repo_identity="synthetic",
        git_version="synthetic",
        base_ref="main",
        base_sha=digest(["synthetic-v1", n, seed, density])[:40],
        total_open_prs=n,
        prs=tuple(
            PullRequest(
                id=p,
                ref=f"refs/heads/pr/{p}",
                sha=f"{int(p):040x}",
                changed_files=(files[p],),
                changed_lines=1,
            )
            for p in ids
        ),
    )

    def gate(chosen):
        for block in blocks:
            a, b, consumer, producer, x, y, fix = block[4:11]
            if (
                (a in chosen and b in chosen)
                or (consumer in chosen and producer not in chosen)
                or (x in chosen and y in chosen and fix not in chosen)
            ):
                return False
        return True

    def evaluate(order):
        states = []
        paths = set()
        for i, p in enumerate(order, 1):
            conflict = files[p] in paths
            states.append(
                dict(
                    pr_id=p, ok=not conflict, step=i, conflict_files=[files[p]] if conflict else []
                )
            )
            if conflict:
                return Evaluation(
                    Candidate(order), Outcome.MERGE_CONFLICT, 0, merge_states=tuple(states)
                )
            paths.add(files[p])
        if policy == "incremental":
            for i in range(1, len(order)):
                if not gate(set(order[:i])):
                    return Evaluation(
                        Candidate(order),
                        Outcome.TEST_FAILURE,
                        0,
                        failed_prefix=order[:i],
                        failed_prefix_step=i,
                    )
        return Evaluation(
            Candidate(order), Outcome.PASS if gate(set(order)) else Outcome.TEST_FAILURE, 0
        )

    return snap, evaluate


def measure(*, method, track, n, seed, density, policy, budget, ordering):
    params = options(method, seed, budget, ordering)
    config = RunConfig.model_validate(dict(optimization=params, verification=dict(policy=policy)))
    if track == "git":
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            if n == 6:
                build_interactions_demo(repo)
                gate = DEMO_GATE
            else:
                gate = large_git(repo, n, seed, density)
            config.verification.test = [gate]
            report, result = run_optimize(
                repo_path=str(repo),
                base_ref="main",
                config_path=None,
                config=config,
                output_dir=root / "output",
            )
            acc = report["accounting"]
            passed = report["verification_result"] == "PASS"
            count = report["selected_count"] if passed else 0
            elapsed = acc["elapsed_seconds"]
            details = dict(
                snapshot=report["snapshot"]["digest"],
                verified=passed,
                commit=(report.get("release_candidate") or {}).get("result_sha"),
                gates=acc["test_executions"],
                git_merges=acc["git_merges"],
                prefix_steps_reused=acc["prefix_steps_reused"],
            )
    else:
        snapshot, evaluate = synthetic(n, seed, density, policy)
        start = time.perf_counter()
        result = search(snapshot.canonical_ids, snapshot=snapshot, config=config, evaluate=evaluate)
        elapsed = round(time.perf_counter() - start, 6)
        if result.selected and not evaluate(result.selected).passed:
            raise RuntimeError("The synthetic witness failed replay")
        count = len(result.selected)
        details = dict(snapshot=snapshot.snapshot_digest(), verified=None)
    if not count == result.lower_bound <= result.upper_bound <= n:
        raise RuntimeError("Inconsistent witness and bounds")
    if method != "exact" and result.evaluations > budget:
        raise RuntimeError("Logical budget overrun")
    return dict(
        track=track,
        n=n,
        seed=seed,
        density=density,
        policy=policy,
        ordering=ordering,
        method=method,
        budget=params["max_evaluations"],
        size=count,
        lower=result.lower_bound,
        upper=result.upper_bound,
        status=str(result.status),
        selected=result.selected,
        logical=result.evaluations,
        physical=result.physical_evaluations,
        cache_hits=result.cache_hits,
        seconds=elapsed,
        tree=result.mcts,
        adaptive_trials=result.adaptive.get("trials", 0),
        **details,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--track", choices=["git", "synthetic"], default="git")
    parser.add_argument("--sizes", type=int, nargs="+")
    parser.add_argument("--seeds", type=int, nargs="+", default=[1])
    parser.add_argument(
        "--policies", nargs="+", choices=["final", "incremental"], default=["final", "incremental"]
    )
    parser.add_argument(
        "--ordering", choices=["canonical", "permutation", "guided"], default="permutation"
    )
    parser.add_argument("--density", choices=["sparse", "dense"], default="dense")
    parser.add_argument("--budget", type=int, default=24)
    parser.add_argument("--methods", nargs="+", choices=[*METHODS, *EXTRA], default=METHODS)
    args = parser.parse_args()
    sizes = args.sizes or ([6] if args.track == "git" else [20, 50, 100])
    if args.budget < 1:
        parser.error("Use a positive logical budget")
    if any(n < 12 and not (n == 6 and args.track == "git") for n in sizes):
        parser.error("Use sizes >=12 or the six-PR Git demo")
    version = git_version()
    for n in sizes:
        for seed in args.seeds:
            for policy in args.policies:
                methods = (["exact"] if n == 6 else []) + list(args.methods)
                rows = []
                for method in methods:
                    row = measure(
                        method=method,
                        track=args.track,
                        n=n,
                        seed=seed,
                        density=args.density if n > 6 else "demo",
                        policy=policy,
                        budget=args.budget,
                        ordering=args.ordering,
                    )
                    if rows and row["snapshot"] != rows[0]["snapshot"]:
                        raise RuntimeError("Unpaired snapshots")
                    if n == 6:
                        ref = rows[0] if rows else row
                        if (
                            ref["status"] != "OPTIMAL"
                            or not row["size"] <= ref["size"] <= row["upper"]
                        ):
                            raise RuntimeError("Bounds disagree with exhaustive reference")
                    rows.append(row)
                    print(
                        json.dumps({**row, "python": platform.python_version(), "git": version}),
                        flush=True,
                    )


if __name__ == "__main__":
    main()
