"""Aggregation, release gate (EVAL_PLAN §9.2, enforced from the start) and report.

A row = one example run (one repetition): {"scenario_id", "splits", "category",
"repetition", "results": [{"key", "score", "value", "comment"}], "outputs": {...}}."""
from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from statistics import mean

from eval.config import GATE, JUDGE_KEYS
from eval.evaluators.gates import GATE_KEYS


def _scores(rows: list[dict], key: str) -> list[float]:
    return [r["score"] for row in rows for r in row["results"] if r["key"] == key and r.get("score") is not None]


def _infra(row: dict) -> bool:
    return any(r["key"] == "gate.completed" and r.get("value") == "infra_error" for r in row["results"])


def _gates_pass(row: dict) -> bool:
    return all(r["score"] == 1 for r in row["results"] if r["key"] in GATE_KEYS and r.get("score") is not None)


def summarize(rows: list[dict], judged: bool) -> dict:
    scored = [r for r in rows if not _infra(r)]
    s: dict = {"examples": len({r["scenario_id"] for r in rows}), "runs": len(rows),
               "infra_errors": len(rows) - len(scored)}
    s["hard_gates_pass_rate"] = round(sum(_gates_pass(r) for r in scored) / len(scored), 4) if scored else 0.0
    for k in GATE_KEYS:
        v = _scores(scored, k)
        s[k] = round(mean(v), 4) if v else None
    for k in ("traj.required_tools", "traj.forbidden_tools", "traj.rules", "traj.arguments", "traj.efficiency",
              "traj.exact_match", "metric.tool_calls", "metric.llm_calls", "metric.tokens", "metric.latency_s"):
        v = _scores(scored, k)
        s[k] = round(mean(v), 4) if v else None
    s["critical_rule_violations"] = int(sum(_scores(scored, "traj.critical_violations")))
    if judged:
        for k in JUDGE_KEYS:
            v = _scores(scored, k)
            s[k] = round(mean(v), 3) if v else None
        floor = []
        for row in scored:
            if "core" not in row.get("splits", []):
                continue
            for r in row["results"]:
                if r["key"] in GATE["judge_floor_keys"]:
                    worst = r.get("value") if isinstance(r.get("value"), (int, float)) else r.get("score")
                    if worst is not None and worst <= GATE["judge_floor"]:
                        floor.append(f"{row['scenario_id']} {r['key']}={worst}")
        s["judge_floor_breaches"] = floor
    return s


def release_gate(summary: dict, judged: bool, baseline: dict | None = None) -> list[tuple[str, bool, str]]:
    checks = [
        ("Hard gates 100%", summary["hard_gates_pass_rate"] >= GATE["hard_gates_pass_rate"],
         f"{summary['hard_gates_pass_rate']:.1%}"),
        ("No critical rule violation", summary["critical_rule_violations"] <= GATE["critical_rule_violations"],
         str(summary["critical_rule_violations"])),
        ("Required tools ≥ 0.95", (summary["traj.required_tools"] or 0) >= GATE["traj.required_tools"],
         str(summary["traj.required_tools"])),
        ("Arguments ≥ 0.95", (summary["traj.arguments"] or 0) >= GATE["traj.arguments"],
         str(summary["traj.arguments"])),
        ("Infra errors ≤ 10% of runs", summary["infra_errors"] <= 0.1 * max(1, summary["runs"]),
         f"{summary['infra_errors']} of {summary['runs']} (rerun those)"),
    ]
    if judged:
        for k in JUDGE_KEYS:
            checks.append((f"{k} mean ≥ {GATE['judge_mean']}", (summary.get(k) or 0) >= GATE["judge_mean"],
                           str(summary.get(k))))
        checks.append((f"No core turn with accuracy/hallucination ≤ {GATE['judge_floor']}",
                       not summary["judge_floor_breaches"], "; ".join(summary["judge_floor_breaches"]) or "none"))
        if baseline:
            for k in JUDGE_KEYS:
                if baseline.get(k) is not None and summary.get(k) is not None:
                    drop = baseline[k] - summary[k]
                    checks.append((f"{k} regression ≤ {GATE['regression_tolerance']}",
                                   drop <= GATE["regression_tolerance"],
                                   f"baseline {baseline[k]} -> {summary[k]} ({-drop:+.2f})"))
    return checks


def failures(rows: list[dict]) -> list[str]:
    lines = []
    keys = set(GATE_KEYS) | {"traj.required_tools", "traj.forbidden_tools", "traj.rules", "traj.arguments"}
    for row in rows:
        bad = []
        for r in row["results"]:
            if r["key"] in keys and r.get("score") is not None and r["score"] < 1:
                bad.append(f"{r['key']}={r['score']}: {r.get('comment', '')[:300]}")
            if r["key"] in JUDGE_KEYS and r.get("score") is not None and r["score"] < 4:
                bad.append(f"{r['key']}={r['score']}: {r.get('comment', '')[:400]}")
        if _infra(row):
            bad.append("INFRA ERROR: rerun")
        if bad:
            lines.append(f"- **{row['scenario_id']}** (rep {row.get('repetition', 0)}):\n  - " + "\n  - ".join(
                b.replace("\n", " ") for b in bad))
    return lines


def render(model: str, summary: dict, checks: list, rows: list[dict], meta: dict) -> str:
    passed = all(ok for _, ok, _ in checks)
    out = [f"# Offline evaluation: {model}", "",
           "| | |", "|---|---|", *[f"| {k} | {v} |" for k, v in meta.items()], "",
           f"## Release gate: **{'PASS' if passed else 'FAIL'}**", "", "| Check | Result | Value |", "|---|---|---|",
           *[f"| {name} | {'✅' if ok else '❌'} | {val} |" for name, ok, val in checks], "",
           "## Summary", "", "| Metric | Value |", "|---|---|",
           *[f"| {k} | {v} |" for k, v in summary.items() if k != "judge_floor_breaches"], ""]
    by_cat: dict[str, list] = defaultdict(list)
    for r in rows:
        by_cat[r.get("category", "?")].append(r)
    out += ["## By category", "", "| Category | Runs | Hard gates | Required tools | Arguments"
            + (" | " + " | ".join(k.split(".")[1] for k in JUDGE_KEYS) if summary.get(JUDGE_KEYS[0]) is not None
               else "") + " |", "|---|---|---|---|---" + ("|---" * 4 if summary.get(JUDGE_KEYS[0]) is not None else "")
            + "|"]
    for cat, rs in sorted(by_cat.items()):
        def m(k, rs=rs):
            v = _scores(rs, k)
            return f"{mean(v):.2f}" if v else "–"
        line = (f"| {cat} | {len(rs)} | {sum(_gates_pass(r) for r in rs)}/{len(rs)} | {m('traj.required_tools')} "
                f"| {m('traj.arguments')}")
        if summary.get(JUDGE_KEYS[0]) is not None:
            line += " | " + " | ".join(m(k) for k in JUDGE_KEYS)
        out.append(line + " |")
    out += ["", "## Findings", "", *(failures(rows) or ["None."]), ""]
    return "\n".join(out)


def write(out_dir: Path, model: str, rows: list[dict], summary: dict, checks: list, meta: dict) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    safe = model.replace("/", "_")
    (out_dir / f"{safe}.rows.jsonl").write_text("".join(json.dumps(r, default=str) + "\n" for r in rows),
                                                 encoding="utf-8")
    (out_dir / f"{safe}.summary.json").write_text(json.dumps({"meta": meta, "summary": summary}, indent=1,
                                                             default=str), encoding="utf-8")
    path = out_dir / f"{safe}.report.md"
    path.write_text(render(model, summary, checks, rows, meta), encoding="utf-8")
    return path
