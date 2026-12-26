"""Deterministic synthetic benchmark fixtures with independent ground truth.

Explicitly local normalized test schema (not an external dataset format), generated offline.
"""

from __future__ import annotations

import hashlib
import itertools
import json
from collections.abc import Callable
from dataclasses import dataclass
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
