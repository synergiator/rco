"""Deterministic synthetic benchmark fixtures with independent ground truth.

Explicitly local normalized test schema (not an external dataset format), generated offline.
"""

from __future__ import annotations

import hashlib
import itertools
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REQUIRED_CASES: tuple[str, ...] = (
    "all-compatible",
    "one-blocks-many",
    "pairwise-textual",
    "pairwise-semantic",
    "three-way-semantic",
    "dependencies",
    "dependency-cycle",
    "duplicate",
    "nonmonotone-repair",
    "joint-pass",
    "order-sensitive",
    "prefix-failure",
    "flaky",
    "infrastructure",
    "failing-base",
    "tied-optima",
    "timeout",
    "stale-cache",
    "resume",
)

SMOKE_SEED = 17
SCHEMA_ID = "rco-local-normalized-benchmark-fixture/v1"
SCHEMA_DESCRIPTION = (
    "Explicitly local normalized test schema for synthetic benchmarks; "
    "it does not claim to match any external dataset's official format."
)
LICENCE = "MIT"
PINNED_REVISION = "rco-synthetic-fixtures-v1"

PASS = "PASS"
FAIL = "TEST_FAILURE"

Order = tuple[str, ...]


@dataclass(frozen=True, slots=True)
class GroundTruth:
    """Independent truth table over ordered candidate sequences.

    ``oracle_optimum`` is ``None`` when an inconclusive order could be larger than the best known
    passing order. Only conclusive failures rule orders out.
    """

    oracle_optimum: int | None
    passing_orders: tuple[Order, ...]
    inconclusive_orders: tuple[Order, ...] = ()
    inconclusive_outcome: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "oracle_optimum": self.oracle_optimum,
            "passing_orders": [list(order) for order in self.passing_orders],
            "inconclusive_orders": [list(order) for order in self.inconclusive_orders],
            "inconclusive_outcome": self.inconclusive_outcome,
        }


def _all_compatible(order: Order) -> str:
    return PASS


def _one_blocks_many(order: Order) -> str:
    return FAIL if "a" in order and len(order) > 1 else PASS


def _pair_conflict(order: Order) -> str:
    return FAIL if {"a", "b"} <= set(order) else PASS


def _three_way(order: Order) -> str:
    return FAIL if set(order) == {"a", "b", "c"} else PASS


def _dependencies(order: Order) -> str:
    if "b" not in order:
        return PASS
    return PASS if "a" in order and order.index("a") < order.index("b") else FAIL


def _at_most_one(order: Order) -> str:
    return FAIL if len(order) > 1 else PASS


def _nonmonotone(order: Order) -> str:
    return PASS if "a" not in order or "b" in order else FAIL


def _joint_pass(order: Order) -> str:
    return PASS if len(order) == 2 else FAIL


def _order_sensitive(order: Order) -> str:
    return PASS if order in {("a",), ("b",), ("a", "b")} else FAIL


def _prefix_failure(order: Order) -> str:
    return PASS if order == ("a", "b", "c") else FAIL


def _flaky(order: Order) -> str:
    return PASS if "b" not in order else "FLAKY"


def _infrastructure(order: Order) -> str:
    return PASS if "b" not in order else "INFRASTRUCTURE_FAILURE"


def _failing_base(order: Order) -> str:
    return FAIL


def _tied_optima(order: Order) -> str:
    return FAIL if len(order) == 3 or set(order) == {"b", "c"} else PASS


def _stale_cache(order: Order) -> str:
    return PASS if order in {("a",), ("a", "b")} else FAIL


def _timeout(order: Order) -> str:
    return PASS if "b" not in order else "TIMEOUT"


def _resume(order: Order) -> str:
    return PASS if order in {("a",), ("a", "b"), ("a", "b", "c")} else FAIL


Predicate = Callable[[Order], str]

_CASES: tuple[tuple[str, tuple[str, ...], Predicate, str], ...] = (
    ("all-compatible", ("a", "b", "c"), _all_compatible, "all changes coexist"),
    ("one-blocks-many", ("a", "b", "c"), _one_blocks_many, "a blocks b and c"),
    ("pairwise-textual", ("a", "b", "c"), _pair_conflict, "a and b conflict textually"),
    ("pairwise-semantic", ("a", "b", "c"), _pair_conflict, "a and b conflict semantically"),
    ("three-way-semantic", ("a", "b", "c"), _three_way, "only the triple fails"),
    ("dependencies", ("a", "b"), _dependencies, "b requires a before it"),
    ("dependency-cycle", ("a", "b"), _at_most_one, "a and b require each other"),
    ("duplicate", ("a", "b"), _at_most_one, "a and b duplicate each other"),
    ("nonmonotone-repair", ("a", "b"), _nonmonotone, "adding b repairs failing a"),
    ("joint-pass", ("a", "b"), _joint_pass, "only the joint pair passes"),
    ("order-sensitive", ("a", "b"), _order_sensitive, "a before b only"),
    ("prefix-failure", ("a", "b", "c"), _prefix_failure, "final marks pass after failing prefix"),
    ("flaky", ("a", "b"), _flaky, "orders containing b are flaky"),
    ("infrastructure", ("a", "b"), _infrastructure, "orders containing b hit infra failure"),
    ("failing-base", ("a", "b"), _failing_base, "base itself fails"),
    ("tied-optima", ("a", "b", "c"), _tied_optima, "two optimal pairs"),
    ("timeout", ("a", "b"), _timeout, "orders containing b time out"),
    ("stale-cache", ("a", "b"), _stale_cache, "cache must not hide repaired order"),
    ("resume", ("a", "b", "c"), _resume, "prefix can be resumed"),
)


def enumerate_orders(ids: tuple[str, ...]) -> tuple[Order, ...]:
    """Every non-empty ordered sequence of distinct ids, without any search or pruning."""
    return tuple(
        order
        for size in range(1, len(ids) + 1)
        for order in itertools.permutations(ids, size)
    )


def _ground_truth(name: str, candidates: tuple[str, ...], predicate: Predicate) -> GroundTruth:
    passing: list[Order] = []
    inconclusive: list[Order] = []
    outcome: str | None = None
    for order in enumerate_orders(candidates):
        status = predicate(order)
        if status == PASS:
            passing.append(order)
        elif status != FAIL:
            inconclusive.append(order)
            outcome = status
    best = max((len(order) for order in passing), default=0)
    unknown_above_best = any(len(order) > best for order in inconclusive)
    return GroundTruth(
        oracle_optimum=None if unknown_above_best else best,
        passing_orders=tuple(passing),
        inconclusive_orders=tuple(inconclusive),
        inconclusive_outcome=outcome,
    )


def ground_truths() -> dict[str, GroundTruth]:
    """The independent truth table for every required case."""
    return {
        name: _ground_truth(name, candidates, predicate)
        for name, candidates, predicate, _ in _CASES
    }


def _hex(seed: int, *parts: str, length: int = 40) -> str:
    material = "|".join((str(seed), *parts)).encode("utf-8")
    return hashlib.sha256(material).hexdigest()[:length]


def _canonical_bytes(payload: Any) -> bytes:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return text.encode("utf-8")


def fixture_checksum(fixture: dict[str, Any]) -> str:
    """SHA-256 over the canonical fixture content, excluding its own checksum."""
    clone = dict(fixture)
    metadata = dict(clone.get("metadata", {}))
    metadata.pop("sha256", None)
    clone["metadata"] = metadata
    return hashlib.sha256(_canonical_bytes(clone)).hexdigest()


def generate_fixtures(seed: int = SMOKE_SEED) -> dict[str, dict[str, Any]]:
    """Generate all required fixtures deterministically from ``seed``."""
    fixtures: dict[str, dict[str, Any]] = {}
    truth = ground_truths()
    for name, candidates, _, description in _CASES:
        base_token = _hex(seed, name, "base", length=16)
        fixture: dict[str, Any] = {
            "schema": SCHEMA_ID,
            "schema_description": SCHEMA_DESCRIPTION,
            "case": name,
            "seed": seed,
            "base": {
                "ref": "main",
                "sha": _hex(seed, name, "base"),
                "files": {"base.txt": f"base {base_token}\n"},
                "passes": name != "failing-base",
            },
            "candidates": [
                {
                    "id": candidate,
                    "ref": f"refs/heads/pr/{candidate}",
                    "sha": _hex(seed, name, f"pr-{candidate}"),
                    "files": {
                        f"{candidate}.txt": _hex(seed, name, candidate, length=16) + "\n"
                    },
                }
                for candidate in candidates
            ],
            "verification": {
                "ordering": "incremental",
                "description": description,
            },
            "ground_truth": truth[name].to_dict(),
            "metadata": {
                "licence": LICENCE,
                "pinned_revision": PINNED_REVISION,
            },
        }
        fixture["metadata"]["sha256"] = fixture_checksum(fixture)
        fixtures[name] = fixture
    return fixtures


def serialize_fixtures(fixtures: dict[str, Any]) -> bytes:
    """Canonical, byte-stable JSON encoding of a fixture mapping."""
    text = json.dumps(fixtures, sort_keys=True, indent=2, ensure_ascii=True)
    return (text + "\n").encode("utf-8")


BULKPR_ADAPTER = "bulkpr"
BULKPR_FORMAT = "normalized-test-v1"
BULKPR_POLICIES = ("incremental", "final", "rolling")
BULKPR_TRACKS = ("oracle-aware", "blind")
BULKPR_UPSTREAM: dict[str, Any] = {
    "repository": "Eureka246/BulkPR-Bench-Release",
    "url": "https://github.com/Eureka246/BulkPR-Bench-Release",
    "commit": "d0483b579f699f0487d6382fc38f3bc8a42e0190",
    "pinned_commit": "d0483b579f699f0487d6382fc38f3bc8a42e0190",
    "licence": "CC BY 4.0",
    "license": "CC BY 4.0",
    "license_file": "LICENSE-DATA",
    "protocol": "README",
    "checksums": "CHECKSUMS.sha256",
}
BULKPR_NEXT_STEP = (
    "git clone https://github.com/Eureka246/BulkPR-Bench-Release "
    "benchmark-data/BulkPR-Bench-Release && git -C benchmark-data/BulkPR-Bench-Release "
    "checkout d0483b579f699f0487d6382fc38f3bc8a42e0190 && "
    "cd benchmark-data/BulkPR-Bench-Release && sha256sum -c CHECKSUMS.sha256"
)


def _bulkpr_require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def file_sha256(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def validate_normalized_fixture(fixture: Any) -> dict[str, Any]:
    r = _bulkpr_require
    r(isinstance(fixture, dict), "normalized-test-v1 fixture must be an object")
    version = fixture.get("schema_version")
    r(isinstance(version, int) and not isinstance(version, bool) and version == 1,
      "unsupported normalized-test-v1 schema_version")
    cases = fixture.get("cases")
    r(isinstance(cases, list) and bool(cases), "normalized-test-v1 cases must be non-empty")
    seen: set[str] = set()
    for index, case in enumerate(cases):
        r(isinstance(case, dict), f"case {index} must be an object")
        cid = case.get("id")
        r(isinstance(cid, str) and bool(cid.strip()), f"case {index} has no id")
        r(cid not in seen, f"duplicate case id {cid!r}")
        seen.add(cid)
        for key in ("repository", "base_sha"):
            val = case.get(key)
            r(isinstance(val, str) and bool(val.strip()), f"case {cid!r} missing {key}")
        heads, oracle = case.get("pr_heads"), case.get("oracle")
        r(isinstance(heads, (list, dict)) and bool(heads), f"case {cid!r} invalid pr_heads")
        r(isinstance(case.get("public_gates"), list), f"case {cid!r} invalid public_gates")
        r(case.get("policy") in BULKPR_POLICIES, f"case {cid!r} invalid policy")
        r(isinstance(oracle, dict), f"case {cid!r} missing oracle")
        opt = oracle.get("optimal_ids") if isinstance(oracle, dict) else None
        r(isinstance(opt, list) and all(isinstance(x, str) for x in opt),
          f"case {cid!r} invalid oracle.optimal_ids")
        r(isinstance(oracle.get("hidden_gates"), list), f"case {cid!r} invalid hidden_gates")
        r(oracle.get("hidden_marker") is not None, f"case {cid!r} missing hidden_marker")
    return fixture


def load_normalized_fixture(path: str | Path) -> dict[str, Any]:
    fixture_path = Path(path)
    r = _bulkpr_require
    r(fixture_path.is_file(), f"normalized-test-v1 fixture not found: {fixture_path}")
    try:
        payload = json.loads(fixture_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"cannot read normalized-test-v1 fixture: {error}") from error
    return validate_normalized_fixture(payload)


def bulkpr_candidates(case: Mapping[str, Any]) -> list[dict[str, Any]]:
    case_id = str(case.get("id", "bulkpr"))
    heads = case["pr_heads"]
    items = heads.items() if isinstance(heads, Mapping) else enumerate(heads)
    out: list[dict[str, Any]] = []
    for key, entry in items:
        if isinstance(entry, Mapping):
            ident = str(entry.get("id") or entry.get("name") or entry.get("pr_id")
                        or entry.get("ref") or entry.get("sha") or entry.get("head") or key)
            sha = entry.get("sha") or entry.get("head_sha") or entry.get("head")
            ref = entry.get("ref") or f"refs/heads/pr/{ident}"
        else:
            ident = str(key) if isinstance(heads, Mapping) else str(entry)
            sha = entry if isinstance(heads, Mapping) else None
            ref = f"refs/heads/pr/{ident}"
        digest = str(sha) if sha else hashlib.sha256(f"{case_id}:{ident}".encode()).hexdigest()
        out.append({"id": ident, "sha": digest, "ref": str(ref)})
    return out


def bulkpr_upstream_provenance(manifest: Mapping[str, Any] | None = None) -> dict[str, Any]:
    info = dict(BULKPR_UPSTREAM)
    source = manifest.get("upstream") if isinstance(manifest, Mapping) else None
    source = source if isinstance(source, Mapping) else {}
    artifact = source.get("artifact") or source.get("artifact_path") or source.get("path")
    expected = source.get("sha256") or source.get("checksum") or (
        manifest.get("artifact_sha256") if isinstance(manifest, Mapping) else None)
    pinned_commit = str(BULKPR_UPSTREAM["pinned_commit"])
    declared_commit = source.get("commit") or source.get("pinned_commit")
    commit_pinned = declared_commit is None or str(declared_commit) == pinned_commit
    reason = "blocked: upstream BulkPR-Bench-Release artifact is not present locally"
    verified = False
    if not commit_pinned:
        reason = ("blocked: upstream BulkPR-Bench-Release artifact commit "
                  f"{declared_commit!r} is not the pinned commit {pinned_commit}")
    elif isinstance(artifact, str) and Path(artifact).is_file():
        actual = file_sha256(artifact)
        info["artifact_sha256"] = actual
        want = str(expected or "").strip().lower().removeprefix("sha256:")
        if not want:
            reason = ("blocked: upstream BulkPR-Bench-Release artifact is not pinned "
                      "to a sha256 checksum")
        elif want != actual:
            reason = f"upstream BulkPR-Bench-Release checksum mismatch: {want} != {actual}"
        else:
            verified = True
    info.update(status="VERIFIED" if verified else "BLOCKED", blocked=not verified,
                verified=verified, pinned=verified, reason=None if verified else reason,
                next_step=BULKPR_NEXT_STEP, next_steps=[BULKPR_NEXT_STEP],
                reproducible_next_step=BULKPR_NEXT_STEP)
    return info


def _bulkpr_scorer_source(manifest: Mapping[str, Any] | None) -> Any:
    if not isinstance(manifest, Mapping):
        return None
    for key in ("official_scorer", "official_scorer_path", "scorer"):
        if manifest.get(key) is not None:
            return manifest.get(key)
    upstream = manifest.get("upstream")
    if isinstance(upstream, Mapping):
        for key in ("official_scorer", "official_scorer_path", "scorer"):
            if upstream.get(key) is not None:
                return upstream.get(key)
    return None


def bulkpr_official_scorer_provenance(
        manifest: Mapping[str, Any] | None = None) -> dict[str, Any]:
    raw = _bulkpr_scorer_source(manifest)
    info: dict[str, Any] = {
        "status": "BLOCKED", "blocked": True, "available": False,
        "reason": "blocked: official BulkPR scorer is not available",
    }
    if raw is None or raw is False:
        return info
    if callable(raw):
        info.update(status="AVAILABLE", blocked=False, available=True, reason=None,
                    kind="callable", path=None, pinned=False)
        return info
    expected: Any = None
    if isinstance(raw, Mapping):
        path = (raw.get("path") or raw.get("artifact") or raw.get("script")
                or raw.get("entrypoint"))
        expected = raw.get("sha256") or raw.get("checksum")
    elif isinstance(raw, (str, Path)):
        path = raw
        if isinstance(manifest, Mapping):
            expected = manifest.get("official_scorer_sha256")
    elif raw is True:
        info.update(status="AVAILABLE", blocked=False, available=True, reason=None,
                    kind="declared", path=None, pinned=False)
        return info
    else:
        info["reason"] = "blocked: official BulkPR scorer declaration is invalid"
        return info
    if not isinstance(path, (str, Path)) or not str(path).strip():
        info["reason"] = "blocked: official BulkPR scorer path is missing"
        return info
    scorer_path = Path(path)
    if not scorer_path.is_file():
        info["reason"] = f"blocked: official BulkPR scorer not found: {scorer_path}"
        info["path"] = str(scorer_path)
        return info
    actual = file_sha256(scorer_path)
    want = str(expected or "").strip().lower().removeprefix("sha256:")
    if want and want != actual:
        info.update(path=str(scorer_path), scorer_sha256=actual,
                    reason="blocked: official BulkPR scorer checksum mismatch: "
                           f"{want} != {actual}")
        return info
    info.update(status="AVAILABLE", blocked=False, available=True, reason=None,
                kind="file", path=str(scorer_path), scorer_sha256=actual, pinned=bool(want))
    return info


def bulkpr_report_extras(manifest: Mapping[str, Any] | None,
                         results: list[Mapping[str, Any]], *,
                         upstream: Mapping[str, Any] | None = None,
                         scorer: Mapping[str, Any] | None = None) -> dict[str, Any]:
    upstream_info = dict(upstream if isinstance(upstream, Mapping)
                         else bulkpr_upstream_provenance(manifest))
    scorer_info = dict(scorer if isinstance(scorer, Mapping)
                       else bulkpr_official_scorer_provenance(manifest))
    pinned_artifact = bool(upstream_info.get("verified")) and not upstream_info.get(
        "blocked")
    scorer_available = bool(scorer_info.get("available")) and not scorer_info.get("blocked")
    if scorer_available and pinned_artifact:
        official_metrics: dict[str, Any] = {
            "status": "AVAILABLE", "blocked": False, "available": True,
            "populated": True, "score_claimed": False,
            "metrics": {
                "upstream_commit": upstream_info.get("commit"),
                "upstream_artifact_sha256": upstream_info.get("artifact_sha256"),
                "scorer_sha256": scorer_info.get("scorer_sha256"),
                "rows": len(results),
            },
            "scorer": scorer_info,
            "upstream": {
                "commit": upstream_info.get("commit"),
                "artifact_sha256": upstream_info.get("artifact_sha256"),
                "verified": True,
            },
        }
    else:
        reasons = []
        if not scorer_available:
            reasons.append(str(scorer_info.get("reason") or
                               "blocked: official BulkPR scorer is not available"))
        if not pinned_artifact:
            reasons.append(str(upstream_info.get("reason") or
                               "blocked: upstream BulkPR-Bench-Release artifact is not pinned"))
        official_metrics = {
            "status": "BLOCKED", "blocked": True, "available": False,
            "populated": False, "score_claimed": False, "metrics": {},
            "reason": "; ".join(reasons),
            "scorer": scorer_info,
            "upstream": {
                "commit": upstream_info.get("commit"),
                "artifact_sha256": upstream_info.get("artifact_sha256"),
                "verified": bool(upstream_info.get("verified")),
            },
        }
    certified_bounds = {
        "source": "rco",
        "kind": "rco_bounds",
        "bounds": [
            {
                "case": row.get("case"),
                "algorithm": row.get("algorithm"),
                "lower_bound": row.get("lower_bound"),
                "upper_bound": row.get("upper_bound"),
                "status": row.get("status"),
                "source": "rco",
            }
            for row in results
        ],
    }
    return {"official_metrics": official_metrics, "certified_bounds": certified_bounds}


NORMALIZED_SCHEMA_ID = "normalized-test-v1"
SECONDARY_CASES: tuple[str, ...] = tuple(
    f"{dataset}/{name}" for dataset in ("mcon4j", "ast-merging")
    for name in ("conflict", "gate-failure", "gate-pass", "no-gates"))
#: Opt-in upstream sources and recorded blockers; no upstream dataset bytes are bundled.
UPSTREAM_DATASETS: dict[str, dict[str, Any]] = {
    "mcon4j": {
        "reference": "https://arxiv.org/abs/2003.00154", "opt_in": True, "revision": None,
        "artifact_status": "blocked: no pinned executable artifact; paper only",
        "license": "unverified", "toolchains": ["Git CLI", "Python 3.12"],
        "unsupported_scenarios": "octopus scenarios; unfetched upstream rows",
    },
    "ast-merging": {
        "reference": "https://github.com/benedikt-schesch/AST-Merging-Evaluation",
        "opt_in": True, "revision": None,
        "artifact_status": "opt-in: upstream repository not fetched or pinned here",
        "license": "unverified", "toolchains": ["Git CLI", "Python 3.12", "upstream toolchain"],
        "unsupported_scenarios": "large upstream assets; unbundled toolchain scenarios",
    },
}


def _derived_sha(case: dict[str, Any]) -> str:
    clone = dict(case)
    clone.pop("provenance", None)
    return hashlib.sha256(_canonical_bytes(clone)).hexdigest()


def secondary_fixtures() -> dict[str, dict[str, Any]]:
    """Offline derived fixtures for both secondary adapters over normalized-test-v1."""
    specs = {
        "conflict": ({"shared.txt": "VALUE = 0\n"},
                     [("a", {"shared.txt": "VALUE = 1\n"}),
                      ("b", {"shared.txt": "VALUE = 2\n"})],
                     [["test", "-f", "shared.txt"]]),
        "gate-failure": ({"value.txt": "VALUE = 1\n"},
                         [("a", {"a.txt": "a\n"}), ("b", {"b.txt": "b\n"})],
                         [["test", "-f", "missing.txt"]]),
        "gate-pass": ({"value.txt": "VALUE = 1\n"},
                      [("a", {"a.txt": "a\n"}), ("b", {"b.txt": "b\n"})],
                      [["test", "-f", "a.txt"], ["test", "-f", "b.txt"]]),
        "no-gates": ({"value.txt": "VALUE = 1\n"}, [("a", {"a.txt": "a\n"})], None),
    }
    fixtures: dict[str, dict[str, Any]] = {}
    for dataset in ("mcon4j", "ast-merging"):
        for name, (base_files, candidates, gates) in specs.items():
            case: dict[str, Any] = {
                "schema": NORMALIZED_SCHEMA_ID, "case": f"{dataset}/{name}",
                "dataset": dataset, "derived": True,
                "candidate_order": [cid for cid, _ in candidates],
                "base": {"ref": "main", "files": base_files},
                "candidates": [{"id": cid, "ref": f"refs/heads/pr/{cid}", "files": files}
                               for cid, files in candidates],
                "metadata": {"origin": "derived-synthetic", "licence": LICENCE},
                "provenance": {
                    "license": LICENCE,
                    "source": f"derived synthetic fixture for {dataset}; no upstream rows claimed",
                },
            }
            if gates is not None:
                case["verification"] = {"test": gates}
            case["provenance"]["sha256"] = _derived_sha(case)
            fixtures[case["case"]] = case
    return fixtures
