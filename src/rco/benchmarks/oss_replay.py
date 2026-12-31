"""Offline ``oss-replay`` adapter: replay a pinned PR queue without mutating the source repo."""

from __future__ import annotations

import json
import re
import shutil
import time
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from rco import git_ops
from rco.benchmarks import adapters as benchmark_adapters
from rco.benchmarks import fixtures as fx
from rco.config import Backend, OptimizationConfig, RunConfig
from rco.errors import ConfigError
from rco.models import Evaluation, Outcome, PullRequest, Snapshot
from rco.optimization import Relations
from rco.runner import EvaluatorStats, evaluate_candidate
from rco.store import Store
from rco.verification import BackendUnavailable, Verifier

OS_REPLAY_ADAPTER = "oss-replay"
SUPPORTED_ALGORITHMS = frozenset((*benchmark_adapters.ALGORITHMS, "exhaustive"))
_SHA = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_DIGEST = re.compile(r"^(?:.*@)?sha256:[0-9a-f]{64}$")
_INLINE_DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")
_GATE_CATEGORIES = ("setup", "build", "test")
#: Top-level optimization fields the replay owns. Budget, ordering and seed are the manifest's
#: own fields and workers are fixed to one so a row is reproducible; ``relations`` is oracle
#: input the blind runtime must never receive. An ``optimization`` block may not restate them.
_DERIVED_OPTIMIZATION_FIELDS = frozenset(
    ("max_evaluations", "ordering", "seed", "workers", "relations"))


def _optimization(raw: Any) -> dict[str, Any]:
    """Validate the manifest's optional optimization block and echo it back as plain JSON.

    The block configures the shared search stages introduced by the performance stack
    (``adaptive``, ``prefix_pruning``, ``object_integration`` and the rest of
    :class:`OptimizationConfig`). Fields the replay derives are rejected so two sources can
    never disagree. Validation runs against the real model, so an unknown or out-of-range
    option is refused before any repository write or gate runs.
    """
    if raw is None:
        return {}
    _require(isinstance(raw, Mapping), "oss-replay optimization must be an object")
    reserved = sorted(_DERIVED_OPTIMIZATION_FIELDS.intersection(raw))
    _require(not reserved, f"oss-replay optimization cannot set {', '.join(reserved)}")
    try:
        parsed = OptimizationConfig.model_validate(dict(raw))
    except (ConfigError, ValidationError) as exc:
        raise ValueError(f"oss-replay optimization invalid: {exc}") from exc
    return parsed.model_dump(mode="json", exclude_defaults=True)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _repo_ready(path: Path) -> bool:
    if not path.is_dir():
        return False
    return git_ops.run_git(["rev-parse", "--git-dir"], path, check=False).returncode == 0


def _commands(verification: Mapping[str, Any], key: str) -> list[str]:
    raw = verification.get(key) or []
    _require(isinstance(raw, list) and all(isinstance(c, str) and c.strip() for c in raw),
             f"oss-replay verification.{key} must be a list of non-empty commands")
    return list(raw)


def _identity(name: str, value: Any, repo: Path, ready: bool) -> str:
    _require(isinstance(value, str) and bool(_SHA.match(value)), f"bad {name} sha")
    if ready:
        _require(git_ops.commit_exists(repo, value), f"{name} sha absent from repo")
    return value


def validate_oss_replay_manifest(manifest: Any) -> dict[str, Any]:
    """Validate an oss-replay manifest before any repository write or gate execution."""
    _require(isinstance(manifest, Mapping), "oss-replay manifest must be an object")
    adapter = manifest.get("adapter")
    _require(isinstance(adapter, str) and adapter.strip().lower() == OS_REPLAY_ADAPTER,
             "bad adapter")
    version = manifest.get("version")
    _require(version == 1 and not isinstance(version, bool), "oss-replay version must be 1")
    _require(manifest.get("offline") is True, "oss-replay manifest must be offline")
    raw_repo = manifest.get("repository")
    _require(isinstance(raw_repo, str) and bool(raw_repo.strip()), "missing repository")
    repo = Path(raw_repo)
    if not repo.is_absolute():
        repo = Path(__file__).resolve().parents[3] / repo
    ready = _repo_ready(repo)
    base_sha = _identity("base_sha", manifest.get("base_sha"), repo, ready)
    raw_heads = manifest.get("pr_heads")
    _require(isinstance(raw_heads, Mapping) and bool(raw_heads), "need pr_heads")
    pr_heads: dict[str, str] = {}
    for pr_id, sha in raw_heads.items():
        _require(isinstance(pr_id, str) and bool(pr_id.strip()), f"bad pr id {pr_id!r}")
        pr_heads[pr_id] = _identity(f"pr_heads[{pr_id!r}]", sha, repo, ready)
    # JSON object key order is not a portable queue representation. Historical train
    # manifests explicitly record the observed queue independently of MR IIDs.
    queue_order = manifest.get("queue_order", list(pr_heads))
    _require(isinstance(queue_order, list) and all(isinstance(i, str) for i in queue_order)
             and len(queue_order) == len(pr_heads) and set(queue_order) == set(pr_heads),
             "oss-replay queue_order must be a permutation of pr_heads")
    pr_heads = {iid: pr_heads[iid] for iid in queue_order}
    verification = manifest.get("verification")
    _require(isinstance(verification, Mapping), "oss-replay manifest missing verification")
    _require("trusted_local" in verification and isinstance(verification["trusted_local"], bool),
             "oss-replay verification.trusted_local must be stated explicitly as a boolean")
    trusted_local = verification["trusted_local"]
    backend = verification.get("backend", "local")
    _require(isinstance(backend, str) and backend in {item.value for item in Backend},
             "bad backend")
    _require(not (backend == "local" and trusted_local is False),
             "oss-replay trusted_local=false refuses the local backend; pin an image")
    policy = verification.get("policy", "final")
    _require(isinstance(policy, str) and policy in {"final", "incremental"}, "bad policy")
    commands = {key: _commands(verification, key) for key in _GATE_CATEGORIES}
    image, image_digest = verification.get("image"), verification.get("image_digest")
    if image_digest is not None:
        _require(isinstance(image_digest, str) and bool(_DIGEST.match(image_digest.strip())),
                 f"oss-replay image_digest {image_digest!r} is not a sha256 digest pin")
        image_digest = image_digest.strip()
    if backend == "container":
        _require(isinstance(image, str) and bool(image.strip()), "oss-replay image required")
        image = image.strip()
        if image_digest is None:
            _require(bool(_INLINE_DIGEST.search(image)),
                     f"oss-replay image {image!r} is mutable; pin with sha256 digest")
            image_digest = image.split("@", 1)[1]
    ordering = manifest.get("ordering", "canonical")
    _require(ordering in {"canonical", "permutation"}, f"oss-replay bad ordering {ordering!r}")
    seed, budget = manifest.get("seed", fx.SMOKE_SEED), manifest.get("budget")
    _require(isinstance(seed, int) and not isinstance(seed, bool), "oss-replay bad seed")
    _require(type(budget) is int and budget > 0, "oss-replay budget must be positive")
    algorithms = manifest.get("algorithms")
    _require(isinstance(algorithms, list) and bool(algorithms)
             and all(isinstance(a, str) for a in algorithms)
             and {a.lower() for a in algorithms} <= SUPPORTED_ALGORITHMS, "bad algorithms")
    optimization = _optimization(manifest.get("optimization"))
    return {
        "repository": repo, "repository_ready": ready, "base_sha": base_sha,
        "pr_heads": pr_heads, "queue_order": list(queue_order),
        "backend": backend, "policy": policy,
        "trusted_local": trusted_local, "commands": commands, "image": image,
        "image_digest": image_digest, "ordering": ordering, "seed": seed, "budget": budget,
        "algorithms": [item.lower() for item in algorithms],
        "optimization": optimization,
        "declared_categories": [key for key in _GATE_CATEGORIES if commands[key]]}


def _config(validated: Mapping[str, Any]) -> RunConfig:
    # The replay owns budget, ordering, seed and worker count; the manifest's validated
    # optimization block supplies the only other fields (search stages, behavior switches).
    optimization = {
        **validated.get("optimization", {}),
        "ordering": validated["ordering"],
        "max_evaluations": validated["budget"], "seed": validated["seed"], "workers": 1,
    }
    return RunConfig.model_validate({
        "verification": {
            "backend": validated["backend"], "policy": validated["policy"],
            **validated["commands"], "image": validated["image"],
            "image_digest": validated["image_digest"],
            "allow_untrusted_local": not validated["trusted_local"]},
        "optimization": optimization})


def _snapshot(repo: Path, validated: Mapping[str, Any]) -> Snapshot:
    base = validated["base_sha"]
    prs = tuple(PullRequest(id=pid, ref=f"refs/heads/pr/{pid}", sha=sha,
                            title=git_ops.commit_subject(repo, sha),
                            changed_files=git_ops.changed_files(repo, base, sha),
                            changed_lines=git_ops.changed_lines(repo, base, sha))
                for pid, sha in validated["pr_heads"].items())
    return Snapshot(repo_path=str(repo), repo_identity=git_ops.repo_identity(repo),
                    base_ref="oss-replay", base_sha=base, prs=prs,
                    total_open_prs=len(prs), git_version=git_ops.git_version(repo))


def _clone_repository(repo: Path, clone: Path) -> None:
    out = git_ops.run_git(["rev-parse", "--git-common-dir"], repo, check=True).stdout.strip()
    git_dir = Path(out) if Path(out).is_absolute() else (repo / out).resolve()
    shutil.copytree(git_dir, clone / ".git", symlinks=True)
    stale = clone / ".git" / "worktrees"
    if stale.exists():
        shutil.rmtree(stale)
    git_ops.run_git(["config", "--unset", "core.worktree"], clone, check=False)


def _reproduce(manifest: Mapping[str, Any], output: Path) -> str:
    source = manifest.get("manifest_path") or manifest.get("path") or "<manifest.json>"
    return ("python -c \"import json; from pathlib import Path; from rco.benchmarks import "
            f"run_manifest; run_manifest(json.loads(Path({str(source)!r}).read_text()), "
            f"output_dir=Path({str(output)!r}))\"")


def _provenance(manifest: Mapping[str, Any], validated: Mapping[str, Any], output: Path,
                reproduce: str) -> dict[str, Any]:
    verification = {
        "backend": validated["backend"], "policy": validated["policy"],
        "trusted_local": validated["trusted_local"],
        **{key: validated["commands"][key] for key in _GATE_CATEGORIES},
        "image": validated["image"], "image_digest": validated["image_digest"],
        "declared_categories": validated["declared_categories"]}
    return {
        "manifest": manifest.get("name", ""), "adapter": OS_REPLAY_ADAPTER,
        "mode": "offline", "repository": str(validated["repository"]),
        "base_sha": validated["base_sha"], "pr_heads": dict(validated["pr_heads"]),
        "queue_order": list(validated["queue_order"]),
        "observation": manifest.get("observation"),
        "seed": validated["seed"], "budget": validated["budget"],
        "ordering": validated["ordering"], "algorithms": list(validated["algorithms"]),
        "optimization": dict(validated.get("optimization", {})),
        "verification": verification, "output_dir": str(output),
        "oracle_source": "none: real history has no independent oracle; certified bounds only"}


def _write(output: Path, report: dict[str, Any]) -> None:
    from rco.benchmarks.api import REPORT_SCHEMA_VERSION, _write_report_csv, _write_report_markdown

    report["schema_version"] = REPORT_SCHEMA_VERSION
    (output / "report.json").write_text(json.dumps(report, indent=2, sort_keys=True))
    _write_report_csv(output / "report.csv", report)
    _write_report_markdown(output / "report.md", report)


def _blocked_report(manifest: Mapping[str, Any], validated: Mapping[str, Any], output: Path,
                    reproduce: str, reason: str, next_step: str) -> dict[str, Any]:
    report = {
        "schema_version": 1, "adapter": OS_REPLAY_ADAPTER, "status": "BLOCKED", "blocked": True,
        "reason": reason, "next_step": next_step, "results": [], "reproduce_command": reproduce,
        "oracle_optimum": None, "oracle_gap_percent": None,
        "provenance": _provenance(manifest, validated, output, reproduce)}
    _write(output, report)
    return report


def _run_algorithm_row(algorithm: str, manifest: Mapping[str, Any],
                       validated: Mapping[str, Any], config: RunConfig, verifier: Verifier,
                       clone: Path, snapshot: Snapshot, output: Path) -> dict[str, Any]:
    adapter = benchmark_adapters.get_adapter(algorithm)
    budget = validated["budget"]
    allocator = git_ops.WorktreeAllocator(
        work_root=output / "worktrees", run_id=f"oss-{algorithm}", namespace="ossreplay")
    cache: dict[tuple[str, ...], Evaluation] = {}
    coverage = {key: False for key in validated["declared_categories"]}
    # The per-row evaluator supplies the same seams the production runner does: a scoped
    # stats recorder and a prefix store, so object previews (which require one) and prefix
    # reuse can actually engage when the manifest opts in. The store lives beside this row's
    # output and is discarded with it, keeping rows independent and reproducible.
    stats = EvaluatorStats()
    prefix_store = Store(output / f"prefix-{algorithm}.sqlite3")

    def evaluate(order: tuple[str, ...]) -> Evaluation:
        key = tuple(order)
        if key in cache:
            return replace(cache[key], from_cache=True)
        evaluation = evaluate_candidate(
            repo=clone, snapshot=snapshot, config=config, verifier=verifier, allocator=allocator,
            order=key, stats=stats, prefix_store=prefix_store)
        coverage.update({s.category: True for s in evaluation.steps
                         if s.category in coverage and not s.start_failed})
        cache[key] = evaluation
        return evaluation

    case_id = str(manifest.get("case") or manifest.get("name") or "oss-replay")
    context = benchmark_adapters.AdapterContext(
        case_id=case_id,
        fixture={"case": case_id, "base": {"sha": validated["base_sha"], "passes": True}},
        snapshot=snapshot, ids=snapshot.canonical_ids, config=config, evaluate=evaluate,
        relations=Relations(), budget=budget, seed=validated["seed"],
        ordering=validated["ordering"], cache_mode="cold")
    started_at, started_cpu = time.perf_counter(), time.process_time()
    try:
        result = adapter.run(context)
    finally:
        prefix_store.close()
    elapsed = max(time.perf_counter() - started_at, 0.0)
    cpu_seconds = max(time.process_time() - started_cpu, 0.0)
    selected = tuple(getattr(result, "selected", ()) or ())
    lower = int(getattr(result, "lower_bound", len(selected)))
    raw_upper = getattr(result, "upper_bound", None)
    upper = max(lower, len(snapshot.canonical_ids) if raw_upper is None else int(raw_upper))
    evaluations = int(getattr(result, "evaluations", 0))
    if evaluations > budget:
        raise RuntimeError(f"adapter {algorithm!r} reported {evaluations} > budget {budget}")
    status = getattr(result, "status", None)
    status_value = status.value if hasattr(status, "value") else str(status or "UNKNOWN")
    evaluation = cache.get(selected)
    tree_sha = evaluation.tree_sha if evaluation is not None else None
    if evaluation is None and not selected:
        base_tree = git_ops.run_git(
            ["rev-parse", f"{validated['base_sha']}^{{tree}}"], clone, check=False)
        tree_sha = base_tree.stdout.strip() or None
    outcome = evaluation.outcome.value if evaluation is not None else Outcome.UNRESOLVED.value
    return {
        "case": case_id, "algorithm": algorithm, "status": status_value,
        "verification_outcome": outcome, "verification_coverage": dict(coverage),
        "selected_ids": list(selected), "lower_bound": lower, "upper_bound": upper,
        "certified_bound": {"lower": lower, "upper": upper},
        "oracle_optimum": None, "oracle_gap_percent": None,
        "evaluations": evaluations, "budget": budget, "cache_mode": "cold",
        "cache_hits": int(getattr(result, "cache_hits", 0) or 0),
        "tree_sha": tree_sha, "cpu_seconds": round(cpu_seconds, 6),
        "elapsed_seconds": round(elapsed, 6), "derived": False,
        "git_merges": stats.git_merges,
        "test_executions": stats.test_executions,
        "object_candidates": stats.object_candidates,
        "object_steps": stats.object_steps,
        "object_fallbacks": stats.object_fallbacks,
        "object_rechecks": stats.object_rechecks,
        "prefix_reuses": stats.prefix_reuses,
        "prefix_steps_reused": stats.prefix_steps_reused,
        "orders_pruned": sum(
            p["pruned"] for p in getattr(result, "proofs", []) or []
            if p.get("kind") == "ordered_prefix"
        ),
        "adaptive": {
            key: value for key, value in (getattr(result, "adaptive", None) or {}).items()
            if key in {"scorer", "sampler", "trials", "improvements", "operators", "observations"}
        },
        "reasons": {
            "oracle_optimum": "no independent oracle for real history; never invented",
            "oracle_gap_percent": "oracle optimum is unknown",
            "tree_sha": "real Git integration tree of the selected order"}}


def run_oss_replay(manifest: Mapping[str, Any], *, output_dir: Path) -> dict[str, Any]:
    """Replay the pinned queue described by ``manifest`` into ``output_dir``."""
    validated = validate_oss_replay_manifest(manifest)
    output = Path(output_dir)
    reproduce = _reproduce(manifest, output)
    output.mkdir(parents=True, exist_ok=True)
    repo = validated["repository"]
    if not validated["repository_ready"]:
        return _blocked_report(manifest, validated, output, reproduce,
                               f"blocked: no repository {repo}", "provide repository and rerun")
    try:
        config = _config(validated)
        verifier = Verifier(config, workdir_root=output / "verifier")
    except BackendUnavailable as exc:
        return _blocked_report(manifest, validated, output, reproduce, f"blocked: {exc}",
                               "install a container engine or trust the local backend")
    clone, worktrees = output / "replay-repo", output / "worktrees"
    for stale in (clone, worktrees):
        shutil.rmtree(stale, ignore_errors=True)
    try:
        _clone_repository(repo, clone)
    except (OSError, git_ops.GitError) as exc:
        return _blocked_report(manifest, validated, output, reproduce,
                               f"blocked: cannot clone {repo}: {exc}", "retry after fixing repo")
    snapshot = _snapshot(clone, validated)
    results = [_run_algorithm_row(a, manifest, validated, config, verifier, clone, snapshot,
                                  output) for a in validated["algorithms"]]
    report = {
        "schema_version": 1, "adapter": OS_REPLAY_ADAPTER, "status": "COMPLETE", "blocked": False,
        "results": results, "provenance": _provenance(manifest, validated, output, reproduce),
        "reproduce_command": reproduce, "oracle_optimum": None, "oracle_gap_percent": None}
    _write(output, report)
    return report
