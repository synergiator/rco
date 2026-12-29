"""Command-line interface.

Every command either produces a real result or fails with a non-zero exit status. No command
substitutes a no-op when its inputs are unusable.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from rco import __version__
from rco.config import ConfigError, RunConfig, load_config
from rco.models import Outcome
from rco.runner import (
    RunError,
    inspect_repository,
    render_markdown,
    run_optimize,
    verify_candidate,
)


def _add_repo_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--repo", required=True,
        help="repository path or hosted project locator (see repository.provider)",
    )
    parser.add_argument("--base", default=None, help="base branch or commit (default: config)")
    parser.add_argument("--config", default=None, help="path to rco.yaml")
    parser.add_argument(
        "--output",
        default=".rco",
        help="output directory for reports, state and worktrees (default: .rco)",
    )
    parser.add_argument("--json", action="store_true", help="emit the report JSON on stdout")


def _load(args: argparse.Namespace) -> RunConfig:
    return load_config(args.config)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rco",
        description=(
            "Release Candidate Optimizer — deterministic discovery of the largest verified "
            "subset of concurrent pull requests under a declared merge and verification policy."
        ),
    )
    parser.add_argument("--version", action="version", version=f"rco {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    inspect_parser = sub.add_parser(
        "inspect", help="inspect repository, eligibility and verification readiness"
    )
    _add_repo_args(inspect_parser)

    optimize_parser = sub.add_parser(
        "optimize", help="search for the largest verified release candidate"
    )
    _add_repo_args(optimize_parser)
    optimize_parser.add_argument("--mode", choices=["exact", "budgeted"], default=None)
    optimize_parser.add_argument("--workers", type=int, default=None)
    optimize_parser.add_argument("--max-evaluations", type=int, default=None)
    optimize_parser.add_argument(
        "--no-cache", action="store_true", help="discard the persisted evidence cache first"
    )

    verify_parser = sub.add_parser(
        "verify", help="verify explicitly named ordered candidates"
    )
    _add_repo_args(verify_parser)
    verify_parser.add_argument(
        "--candidate",
        action="append",
        required=True,
        metavar="PR[,PR,...]",
        help="ordered PR ids; repeat for multiple candidates",
    )

    resume_parser = sub.add_parser(
        "resume",
        help="continue a checkpointed run from where it stopped instead of restarting",
        description=(
            "Continue a search from its durable journal against the pinned snapshot; committed "
            "evaluations replay and in-flight ones retry (at-least-once). Replay mismatches fail "
            "closed (--new-run starts fresh). --max-evaluations is the whole search size."
        ),
    )
    _add_repo_args(resume_parser)
    resume_parser.add_argument("--mode", choices=["exact", "budgeted"], default=None)
    resume_parser.add_argument("--workers", type=int, default=None)
    resume_parser.add_argument("--max-evaluations", type=int, default=None)
    resume_parser.add_argument("--new-run", action="store_true",
                               help="start an isolated new run instead of resuming a checkpoint")

    report_parser = sub.add_parser("report", help="render a persisted report")
    report_parser.add_argument(
        "--input",
        default=".rco/report.json",
        help="path to report.json (default: .rco/report.json)",
    )
    report_parser.add_argument("--json", action="store_true", help="emit the report JSON")

    return parser


def _print_inspection(payload: dict) -> None:
    print(f"repository : {payload['repository']}")
    print(f"path       : {payload['path']}")
    print(f"provider   : {payload.get('provider', 'local')}")
    print(f"base       : {payload['base_ref']} @ {payload['base_sha']}")
    print(
        f"candidates : {len(payload['eligible_prs'])} eligible "
        f"of {payload['total_open_prs']} refs"
    )
    for pr in payload["eligible_prs"]:
        print(f"  - {pr['id']:>6}  {pr['sha'][:12]}  {pr['title'][:60]}")
    for item in payload["ineligible"]:
        print(f"  x {item['id']:>6}  {item['reason']}")
    print(f"policies   : {payload['policies']}")
    gates = payload.get("gates")
    if gates:
        declared = [name for name in ("setup", "build", "test") if gates.get(name)]
        print(
            f"gates      : {', '.join(declared) or 'none'}; "
            f"coverage {gates.get('coverage_level', 'none')}"
        )
    if payload["findings"]:
        print("findings   :")
        for finding in payload["findings"]:
            print(f"  ! {finding}")
    if payload["blocking"]:
        print("blocking   :")
        for item in payload["blocking"]:
            print(f"  x {item}")
    else:
        print("ready      : yes")


def _release_candidate_verified(report: dict) -> bool:
    """Exit 0 only for a fresh PASS on an actual release candidate, never a base verdict."""
    candidate = report.get("release_candidate") or {}
    if not candidate.get("verified"):
        return False
    return report.get("verification_result") == str(Outcome.PASS)


def _run_report(args: argparse.Namespace) -> int:
    path = Path(args.input)
    if not path.is_file():
        print(f"rco: report not found: {path}", file=sys.stderr)
        return 2
    payload = json.loads(path.read_text(encoding="utf-8"))
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(render_markdown(payload))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 0

    if args.command == "report":
        return _run_report(args)

    try:
        config = _load(args)
    except ConfigError as exc:
        print(f"rco: configuration error: {exc}", file=sys.stderr)
        return 2

    output = Path(getattr(args, "output", ".rco"))

    try:
        if args.command == "inspect":
            payload = inspect_repository(args.repo, args.base, config)
            if args.json:
                print(json.dumps(payload, indent=2, sort_keys=True))
            else:
                _print_inspection(payload)
            return 0 if payload["ready"] else 3

        if args.command in {"optimize", "resume"}:
            report, result = run_optimize(
                repo_path=args.repo,
                base_ref=args.base,
                config=config,
                config_path=args.config,
                output_dir=output,
                mode_override=getattr(args, "mode", None),
                workers_override=getattr(args, "workers", None),
                max_evaluations_override=getattr(args, "max_evaluations", None),
                no_cache=getattr(args, "no_cache", False),
                resume=args.command == "resume",
                new_run=getattr(args, "new_run", False),
            )
            if args.json:
                print(json.dumps(report, indent=2, sort_keys=True, default=str))
            else:
                print(render_markdown(report))
            if not _release_candidate_verified(report):
                return 4
            return 0

        if args.command == "verify":
            candidates = [
                tuple(item for item in raw.split(",") if item.strip())
                for raw in args.candidate
            ]
            results = verify_candidate(
                repo_path=args.repo,
                base_ref=args.base,
                config=config,
                candidates=candidates,
                output_dir=output,
            )
            payload = [result.to_dict() for result in results]
            if args.json:
                print(json.dumps(payload, indent=2, sort_keys=True, default=str))
            else:
                for result in results:
                    order = " -> ".join(result.candidate.ordered_ids) or "<empty>"
                    print(f"{result.outcome:>22}  {order}")
                    if result.detail and result.outcome is not Outcome.PASS:
                        print(f"{'':>24}{result.detail}")
            return 0 if all(result.passed for result in results) else 4

        parser.error(f"unknown command {args.command!r}")
        return 2
    except (RunError, ConfigError) as exc:
        print(f"rco: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("rco: interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
