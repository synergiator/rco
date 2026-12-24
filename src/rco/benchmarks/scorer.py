"""Validate frozen witnesses against caller-supplied passing-order truth tables.

No search runs here; invalid orders, unsupported claims, out-of-bounds rows and false optimality
raise ``ValueError``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ALLOWED_STATUSES = frozenset(
    {"OPTIMAL", "FEASIBLE", "BUDGET_EXHAUSTED", "INFEASIBLE", "UNKNOWN", "UNSUPPORTED"}
)
CASE_KEYS = ("case_id", "id", "case", "name")
ORDER_KEYS = ("order", "selected_order", "selected", "selected_ids", "ordered_ids", "order_ids")
LOWER_KEYS = ("lower_bound", "lb", "lower")
UPPER_KEYS = ("upper_bound", "ub", "upper")
STATUS_KEYS = ("status", "optimization_status", "search_status", "result_status", "claim")
OUTCOME_KEYS = ("verification_outcome", "outcome", "verification_result")
ORACLE_KEYS = ("oracle_optimum", "optimum", "oracle", "true_optimum", "independent_optimum")
ID_KEYS = ("ids", "candidates", "population", "universe")
PASSING_KEYS = ("passing_orders", "passing", "valid_orders", "passing_order", "orders")
ROW_KEYS = ("rows", "cases", "results", "case_results", "case_rows", "records")
META_KEYS = frozenset(
    (*CASE_KEYS, *ORACLE_KEYS, *ID_KEYS, *PASSING_KEYS, "oracle_optima", "optima", "cases",
     "rows", "truth", "version", "schema_version", "metadata", "description")
)


def _first(row: dict[str, Any], keys: tuple[str, ...]) -> Any:
    return next((row[key] for key in keys if key in row), None)

def _order(value: Any) -> tuple[str, ...] | None:
    if value is None:
        return None
    if isinstance(value, dict):
        nested = _first(value, ORDER_KEYS)
        if nested is None:
            raise ValueError(f"invalid order: {value!r}")
        return _order(nested)
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("["):
            try:
                return _order(json.loads(text))
            except json.JSONDecodeError as error:
                raise ValueError(f"invalid order: {value!r}") from error
        return tuple(part.strip() for part in text.split(",") if part.strip())
    if isinstance(value, (list, tuple)) and all(isinstance(item, str) for item in value):
        return tuple(value)
    raise ValueError(f"invalid order: {value!r}")

def _orders(value: Any) -> set[tuple[str, ...]] | None:
    if value is None:
        return None
    if isinstance(value, dict):
        return {
            order for key, accepted in value.items()
            if accepted and (order := _order(key)) is not None
        }
    if isinstance(value, str):
        order = _order(value)
        return {order} if order is not None else set()
    if isinstance(value, (list, tuple)):
        if not value:
            return set()
        if all(isinstance(item, str) for item in value):
            return {tuple(value)}
        orders = set()
        for item in value:
            order = _order(item)
            if order is None:
                raise ValueError(f"invalid passing order: {item!r}")
            orders.add(order)
        return orders
    raise ValueError(f"invalid passing orders: {value!r}")

def _ids(value: Any) -> set[str] | None:
    if value is None:
        return None
    if not isinstance(value, (list, tuple, set)) or not all(
        isinstance(item, str) for item in value
    ):
        raise ValueError(f"invalid candidate ids: {value!r}")
    return set(value)

def _optimum(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"invalid oracle optimum: {value!r}")
    return value

def _truth(truth: dict[str, Any]) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    if not isinstance(truth, dict):
        raise ValueError("truth must be a mapping")
    source = truth["truth"] if isinstance(truth.get("truth"), dict) else truth
    defaults: dict[str, Any] = {"passing": None, "oracle": None, "ids": None}
    cases: dict[str, dict[str, Any]] = {}
    ids_value = _first(source, ID_KEYS)
    if ids_value is not None:
        defaults["ids"] = _ids(ids_value)
    passing_value = _first(source, PASSING_KEYS)
    if passing_value is not None:
        per_case = (
            isinstance(passing_value, dict)
            and not isinstance(source.get("cases"), dict)
            and any(isinstance(v, (list, tuple, dict, str)) for v in passing_value.values())
        )
        if per_case:
            for case_id, value in passing_value.items():
                cases.setdefault(str(case_id), {})["passing"] = _orders(value)
        else:
            defaults["passing"] = _orders(passing_value)
    oracle_value = _first(source, ORACLE_KEYS)
    if isinstance(oracle_value, dict):
        for case_id, value in oracle_value.items():
            cases.setdefault(str(case_id), {})["oracle"] = _optimum(value)
    elif oracle_value is not None:
        defaults["oracle"] = _optimum(oracle_value)
    if isinstance(source.get("cases"), dict):
        entries = source["cases"]
    elif isinstance(truth.get("cases"), dict):
        entries = truth["cases"]
    else:
        entries = {key: value for key, value in source.items() if key not in META_KEYS}
    for case_id, value in entries.items():
        entry = cases.setdefault(str(case_id), {})
        if isinstance(value, bool):
            raise ValueError(f"invalid truth entry: {value!r}")
        if isinstance(value, int):
            entry["oracle"] = value
        elif isinstance(value, dict):
            found = _first(value, PASSING_KEYS)
            if found is not None:
                entry["passing"] = _orders(found)
            found = _first(value, ORACLE_KEYS)
            if found is not None:
                entry["oracle"] = _optimum(found)
            found = _first(value, ID_KEYS)
            if found is not None:
                entry["ids"] = _ids(found)
            if (
                value
                and not any(key in value for key in (*PASSING_KEYS, *ORACLE_KEYS, *ID_KEYS))
                and all(isinstance(item, (bool, int)) for item in value.values())
            ):
                entry["passing"] = _orders(value)
        else:
            entry["passing"] = _orders(value)
    return defaults, cases

def _rows(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        rows = None
        for key in ROW_KEYS:
            if key in payload:
                value = payload[key]
                if isinstance(value, list):
                    rows = value
                elif isinstance(value, dict):
                    rows = [
                        {**item, "case_id": item.get("case_id", case_id)}
                        for case_id, item in value.items() if isinstance(item, dict)
                    ]
                else:
                    raise ValueError(f"invalid row collection under {key!r}")
                break
        if rows is None:
            for key in ("witness", "data", "run"):
                if key in payload:
                    return _rows(payload[key])
        row_markers = (*ORDER_KEYS, *LOWER_KEYS, *UPPER_KEYS, *STATUS_KEYS)
        if rows is None:
            if any(key in payload for key in row_markers):
                rows = [payload]
            else:
                raise ValueError("witness contains no rows")
    else:
        raise ValueError("witness must be a mapping or list")
    if not all(isinstance(row, dict) for row in rows):
        raise ValueError("invalid witness row")
    return rows

def _integer(row: dict[str, Any], keys: tuple[str, ...], name: str) -> int:
    value = _first(row, keys)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"row has missing or invalid {name}: {value!r}")
    return value

def _score_row(
    row: dict[str, Any], defaults: dict[str, Any], cases: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    raw_case = _first(row, CASE_KEYS)
    case_id = None if raw_case is None else str(raw_case)
    claims = [row[key] for key in STATUS_KEYS if key in row]
    for claim in claims:
        if isinstance(claim, dict):
            claim = _first(claim, ("status", "name", "value"))
        if not isinstance(claim, str) or claim.strip().upper() not in ALLOWED_STATUSES:
            raise ValueError(f"unsupported claim: {claim!r}")
    statuses = {claim.strip().upper() for claim in claims}
    if len(statuses) > 1:
        raise ValueError(f"conflicting claims in row: {sorted(statuses)!r}")
    status = next(iter(statuses), "UNKNOWN")
    resolved = dict(defaults)
    if case_id is not None and case_id in cases:
        resolved.update({key: value for key, value in cases[case_id].items() if value is not None})
    elif case_id is None and len(cases) == 1:
        only = next(iter(cases.values()))
        resolved.update({key: value for key, value in only.items() if value is not None})
    passing = resolved["passing"]
    oracle = resolved["oracle"]
    known_ids = resolved["ids"]
    if known_ids is None and passing:
        known_ids = {item for order in passing for item in order}
    if oracle is None and passing is not None:
        oracle = max((len(order) for order in passing), default=0)
    order = _order(_first(row, ORDER_KEYS))
    if order is None:
        if status not in {"INFEASIBLE", "UNSUPPORTED"}:
            raise ValueError(f"row {case_id!r} has no valid order")
        order = ()
    if len(set(order)) != len(order):
        raise ValueError(f"row {case_id!r} has duplicate ids in order {order!r}")
    if known_ids is not None and (unknown := [x for x in order if x not in known_ids]):
        raise ValueError(f"row {case_id!r} order contains unknown ids: {unknown!r}")
    if passing is not None and order not in passing and not (
        not order and status in {"INFEASIBLE", "UNSUPPORTED"}
    ):
        raise ValueError(f"row {case_id!r} has invalid passing order {order!r}")
    if not order and status in {"OPTIMAL", "FEASIBLE"} and (passing is None or () not in passing):
        raise ValueError(f"row {case_id!r} claims {status} without an order")
    lower_bound = _integer(row, LOWER_KEYS, "lower_bound")
    upper_bound = _integer(row, UPPER_KEYS, "upper_bound")
    if lower_bound > upper_bound:
        raise ValueError(
            f"row {case_id!r} has lower_bound {lower_bound} > upper_bound {upper_bound}"
        )
    if oracle is not None:
        if not lower_bound <= oracle <= upper_bound:
            raise ValueError(
                f"row {case_id!r} bounds {lower_bound}..{upper_bound} exclude optimum {oracle}"
            )
        if status == "OPTIMAL" and lower_bound != oracle:
            raise ValueError(
                f"row {case_id!r} claims OPTIMAL but lower_bound {lower_bound} != optimum {oracle}"
            )
    elif status == "OPTIMAL":
        raise ValueError(f"row {case_id!r} claims OPTIMAL without a known oracle optimum")
    outcome_present = any(key in row for key in OUTCOME_KEYS)
    outcome = _first(row, OUTCOME_KEYS)
    if outcome is None:
        verification_outcome = (
            None if outcome_present or status == "UNSUPPORTED" else "PASS"
        )
    elif isinstance(outcome, str):
        verification_outcome = outcome
    else:
        raise ValueError(f"invalid verification outcome: {outcome!r}")
    gap = None if oracle is None or oracle == 0 else 100.0 * (upper_bound - oracle) / oracle
    result = dict(row)
    result.update(
        case_id=case_id, order=list(order), lower_bound=lower_bound, upper_bound=upper_bound,
        status=status, verification_outcome=verification_outcome, oracle_optimum=oracle,
        oracle_gap_percent=gap,
    )
    return result

def score_frozen(witness_path: Path, truth: dict) -> dict[str, Any]:
    """Validate a frozen witness JSON file against an independent truth table."""
    payload = json.loads(Path(witness_path).read_text(encoding="utf-8"))
    rows = _rows(payload)
    defaults, cases = _truth(truth)
    scored = [_score_row(row, defaults, cases) for row in rows]
    statuses = {row["status"] for row in scored}
    outcomes = {row["verification_outcome"] for row in scored}
    gaps = [row["oracle_gap_percent"] for row in scored if row["oracle_gap_percent"] is not None]
    top_gap = scored[0]["oracle_gap_percent"] if len(scored) == 1 else (max(gaps) if gaps else None)
    return {
        "oracle_gap_percent": top_gap,
        "verification_outcome": (
            next(iter(outcomes)) if len(outcomes) == 1 else ("MIXED" if outcomes else "PASS")
        ),
        "status": (
            next(iter(statuses)) if len(statuses) == 1 else ("MIXED" if statuses else "UNKNOWN")
        ),
        "rows": scored,
    }
