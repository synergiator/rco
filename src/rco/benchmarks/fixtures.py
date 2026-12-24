from __future__ import annotations

import hashlib
import itertools
import json
from dataclasses import asdict, dataclass

REVISION, LICENSE = "rco-synthetic-fixtures-v1", "MIT"
INF = "INFRASTRUCTURE_FAILURE"
P2, P3 = ("p1", "p2"), ("p1", "p2", "p3")


@dataclass(frozen=True)
class Fixture:
    id: str
    prs: tuple[str, ...]
    passing: tuple[tuple[str, ...], ...] = ()
    unknown: tuple[tuple[tuple[str, ...], str], ...] = ()
    verification_outcome: str = "PASS"
    default: str = "TEST_FAILURE"
    gates: bool = True


def _o(*items: str):
    return tuple(tuple(item.split()) for item in items)


def _u(*pairs: tuple[str, str]):
    return tuple((tuple(order.split()), outcome) for order, outcome in pairs)


def _all(prs: tuple[str, ...]):
    return tuple(c for size in range(1, len(prs) + 1) for c in itertools.combinations(prs, size))


F = Fixture
FIXTURES = (
    F("all-compatible", P3, _all(P3)),
    F("one-pr-blocks-many", P3, _o("p1", "p2", "p3", "p2 p3")),
    F("pairwise-textual-conflict", P2, _o("p1", "p2")),
    F("pairwise-semantic-conflict", P3, _o("p1", "p2", "p3", "p1 p3")),
    F("three-way-semantic-conflict", P3, _o("p1", "p2", "p3", "p1 p2", "p1 p3", "p2 p3")),
    F("dependencies", P2, _o("p2", "p1 p2")),
    F("cycles", P2),
    F("duplicates", P2, _all(P2)),
    F("non-monotonic-repair-by-addition", P2, _o("p1 p2")),
    F("individually-failing-succeed-together", P3, _o("p1 p2")),
    F("order-dependent-feasibility", P2, _o("p1 p2")),
    F("final-pass-intermediate-failure", P3, _o("p1", "p2", "p3", "p1 p2 p3")),
    F("flaky-test", P2, _o("p2"), _u(("p1", "FLAKY"), ("p1 p2", "FLAKY")), "FLAKY"),
    F("infrastructure-failure", P2, (), _u(("p1", INF), ("p2", INF), ("p1 p2", INF)), INF),
    F("failing-base", P2, (), (), "UNSUPPORTED", gates=False),
    F("multiple-equally-optimal-subsets", P3, _o("p1", "p2", "p3", "p1 p2", "p2 p3")),
    F("timeout", P2, (), _u(("p1", "TIMEOUT"), ("p2", "TIMEOUT"), ("p1 p2", "TIMEOUT")), "TIMEOUT"),
    F("stale-cache", P2, _o("p2")),
    F("resume", P3, _all(P3)),
)

FIXTURES_BY_ID = {fixture.id: fixture for fixture in FIXTURES}
REQUIRED_CASES = tuple(fixture.id for fixture in FIXTURES)


def fixture_digest(fixture: Fixture) -> str:
    payload = {**asdict(fixture), "license": LICENSE, "revision": REVISION}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def oracle_optimum(fixture: Fixture) -> int | None:
    if fixture.unknown:
        return None
    return max((len(order) for order in fixture.passing), default=0)
