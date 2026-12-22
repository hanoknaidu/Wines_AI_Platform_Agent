"""Tool argument validation (EVAL_PLAN §8.3).

Expected values in the dataset:
    scalar                exact match                       "order_id": "WA-100114"
    [a, b, ...]           one of (items may be specs)       "action": ["refund", "return"]
    {"$subset": [...]}    actual list contains these        "include": {"$subset": ["tracking"]}
    {"$range": [lo, hi]}  numeric bound                     "price_max": {"$range": [25, 35]}
    {"$absent": true}     argument not given
    {"$present": true}    argument given (any value)
    {"$regex": "..."}     string format
    {"$eq": value}        deep equality, list order ignored "items": {"$eq": [{"line_number": 2, ...}]}

Global checks applied to every call, no reference needed (also used online):
    order_id matches WA-######, postal_code matches #####, and search_products sets
    location whenever price_min, price_max or in_stock_only is used.

Score = correct checked fields / checked fields. A missing call is not counted here
(traj.required_tools counts it), so the same miss is never penalised twice."""
from __future__ import annotations

import json
import re
from typing import Any

from eval.evaluators.common import called, result

_MISSING = object()


def _canon(v: Any) -> Any:
    if isinstance(v, list):
        return sorted((_canon(x) for x in v), key=lambda x: json.dumps(x, sort_keys=True, default=str))
    if isinstance(v, dict):
        return {k: _canon(x) for k, x in sorted(v.items())}
    return v


def matches(expected: Any, actual: Any) -> bool:
    if isinstance(expected, dict) and len(expected) == 1 and next(iter(expected)).startswith("$"):
        op, val = next(iter(expected.items()))
        if op == "$absent":
            return (actual is _MISSING or actual is None) == bool(val)
        if op == "$present":
            return (actual is not _MISSING and actual is not None) == bool(val)
        if actual is _MISSING or actual is None:
            return False
        if op == "$subset":
            return isinstance(actual, list) and set(map(str, val)) <= set(map(str, actual))
        if op == "$range":
            try:
                return val[0] <= float(str(actual).replace("$", "")) <= val[1]
            except ValueError:
                return False
        if op == "$regex":
            return re.fullmatch(val, str(actual)) is not None
        if op == "$eq":
            return _canon(val) == _canon(actual)
        raise ValueError(f"unknown matcher {op}")
    if isinstance(expected, list):
        return any(matches(e, actual) for e in expected)
    if actual is _MISSING:
        return False
    if isinstance(expected, str) and isinstance(actual, str):
        return expected.strip().upper() == actual.strip().upper()
    return expected == actual


def score_call(expected: dict, args: dict) -> tuple[int, list[str]]:
    ok, wrong = 0, []
    for field, exp in expected.items():
        act = args.get(field, _MISSING)
        if matches(exp, act):
            ok += 1
        else:
            wrong.append(f"{field}={'<absent>' if act is _MISSING else json.dumps(act, default=str)} "
                         f"(expected {json.dumps(exp, default=str)})")
    return ok, wrong


def global_checks(args: dict, tool: str) -> tuple[int, int, list[str]]:
    ok = total = 0
    problems = []
    if "order_id" in args:
        total += 1
        if re.fullmatch(r"WA-\d{6}", str(args["order_id"])):
            ok += 1
        else:
            problems.append(f"{tool}.order_id format {args['order_id']!r}")
    if "postal_code" in args:
        total += 1
        if re.fullmatch(r"\d{5}", str(args["postal_code"])):
            ok += 1
        else:
            problems.append(f"{tool}.postal_code format {args['postal_code']!r}")
    if tool == "search_products" and any(args.get(k) not in (None, False) for k in
                                         ("price_min", "price_max", "in_stock_only")):
        total += 1
        if args.get("location"):
            ok += 1
        else:
            problems.append("search_products used a price or stock filter without location")
    return ok, total, problems


def arguments(outputs: dict, reference: dict) -> list[dict]:
    traj = [s for s in (outputs.get("trajectory") or []) if s["outcome"] != "cached" and called(s)]
    ok = total = 0
    notes: list[str] = []
    for i, ref in enumerate(reference.get("turns") or [], 1):
        for tool, expected in ((ref.get("trajectory") or {}).get("args") or {}).items():
            # gated proposals and executions carry the same args; prefer the model's own calls
            calls = [s for s in traj if s["tool"] == tool and s["turn"] == i and s["outcome"] != "executed"]
            if not calls:
                continue
            best = max((score_call(expected, c["args"]) for c in calls), key=lambda x: x[0])
            ok += best[0]
            total += len(expected)
            notes += [f"turn {i} {tool}: {w}" for w in best[1]]
    for s in traj:
        g_ok, g_total, g_problems = global_checks(s["args"], s["tool"])
        ok, total = ok + g_ok, total + g_total
        notes += [f"turn {s['turn']} {p}" for p in g_problems]
    score = round(ok / total, 3) if total else None
    return [result("traj.arguments", score, "; ".join(notes) or ("all checked arguments correct" if total
                                                                 else "no arguments to check"))]
