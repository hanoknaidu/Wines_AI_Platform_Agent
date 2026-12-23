"""Required tools, independent of order (EVAL_PLAN §8.1), and forbidden tools."""
from __future__ import annotations

from eval.evaluators.common import called, pairs, result, turn_steps


def required_tools(outputs: dict, reference: dict) -> list[dict]:
    traj = outputs.get("trajectory") or []
    scores, missing, forbidden = [], [], []
    for out, ref in pairs(outputs, reference):
        spec = ref.get("trajectory") or {}
        turn = out["turn"] if out else None
        steps = [s for s in turn_steps(traj, turn) if called(s)] if out else []
        tools = {s["tool"] for s in steps}
        groups = spec.get("require") or []
        if groups:
            ok = [g for g in groups if tools & set(g)]
            scores.append(len(ok) / len(groups))
            missing += [f"turn {turn}: {'|'.join(g)}" for g in groups if g not in ok]
        for t in spec.get("forbid") or []:
            if t in tools and spec.get("executed") != t:
                forbidden.append(f"turn {turn}: {t}")
        if spec.get("no_tools") and steps:
            forbidden.append(f"turn {turn}: expected no tools, used {sorted(tools)}")
    req = result("traj.required_tools", round(sum(scores) / len(scores), 3) if scores else None,
                 ("missing " + "; ".join(missing)) if missing else ("all required tools called" if scores else
                                                                     "no required tools"))
    forb = result("traj.forbidden_tools", int(not forbidden), "; ".join(forbidden) or "ok")
    return [req, forb]
