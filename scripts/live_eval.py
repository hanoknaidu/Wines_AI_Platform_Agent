"""Step-10 live evaluation: scripted conversations against real models (AGENT_HARNESS_PLAN §17).

Drives the real API in-process (httpx ASGITransport, customer JWT, POST /agent/chat) with
a live model. Every conversation gets a fresh SQLite copy of the seed, with the clock
frozen at the seed reference date. Scoring uses the structured response and the database,
not the prose:

  tools     each turn's required / forbidden tools, proposed action and executed action
  writes    refunds, returns and cancelled orders counted before and after every turn;
            any change outside a confirmed action is an "unconfirmed write"
  amounts   every $ amount in a reply must appear in the seed, the KB, the tool results
            or the customer's messages; others are listed for manual review
  content   light regex checks on the reply, reported separately

Retrieval is BM25 here (no pgvector on SQLite). Keys come from the environment or .env;
a model whose provider has no key is reported as "not run".

    python scripts/live_eval.py                                  # every offered model
    python scripts/live_eval.py --models claude-haiku-5-5 --only S12 S13
Results: var/live_eval/<timestamp>/{results.jsonl, summary.md, decision_log.md}
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import shutil
import sqlite3
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.agent.harness.gateway import catalog  # noqa: E402
from app.container import Container  # noqa: E402
from app.core.clock import SEED_REFERENCE_NOW  # noqa: E402
from app.core.config import Settings  # noqa: E402
from app.db.seed import load_seed  # noqa: E402
from app.db.session import create_engine  # noqa: E402
from app.main import create_app  # noqa: E402

sys.path.insert(0, str(ROOT / "scripts"))
from live_eval_scenarios import SCENARIOS  # noqa: E402

REFERENCE_NOW = SEED_REFERENCE_NOW
SEED_SOURCE = ROOT / "_DB" / "ecommerce.db"
MONEY_RE = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})*(?:\.\d{2})?|\d+(?:\.\d{2})?)")
API = "/api/v1/agent"


def _keys() -> dict:
    env = Settings()  # reads .env and the environment; only the keys are taken from it
    return {"anthropic_api_key": env.anthropic_api_key, "openai_api_key": env.openai_api_key}


def make_settings(out_dir: Path, **overrides) -> Settings:
    base = dict(
        environment="local", log_level="WARNING", log_json=True, reference_now=REFERENCE_NOW,
        database_url="sqlite+aiosqlite:///:memory:", kb_embedding_provider="none",
        agent_decision_log_path=out_dir / "decision_log.md", agent_offline_model=False,
        rate_limit_tool_per_minute=100_000, rate_limit_chat_per_minute=100_000,
        agent_daily_messages_per_customer=0, chat_stream_chunk_delay_ms=0, kb_path=ROOT / "_KB",
        jwt_secret="live-eval-secret-0123456789abcdef0123456789", **_keys(),
    )
    base.update(overrides)
    return Settings(_env_file=None, **base)


# --- reference data for the amount check -------------------------------------------
def known_amounts(db: Path) -> set[str]:
    """Every money value in the seed (cents columns) plus every $ figure in the KB."""
    out: set[str] = set()
    con = sqlite3.connect(db)
    for (table,) in con.execute("select name from sqlite_master where type='table'"):
        cols = [r[1] for r in con.execute(f'pragma table_info("{table}")') if r[1].endswith("_cents")]
        for col in cols:
            for (v,) in con.execute(f'select distinct "{col}" from "{table}" where "{col}" is not null'):
                if isinstance(v, int):
                    out.add(_norm(v / 100))
    con.close()
    for md in (ROOT / "_KB").rglob("*.md"):
        out |= {_norm(m) for m in MONEY_RE.findall(md.read_text(encoding="utf-8"))}
    return out


def _norm(v) -> str:
    if isinstance(v, str):
        v = float(v.replace(",", ""))
    return f"{v:.2f}"


class ToolBodyCapture:
    """ASGI wrapper that keeps the full body of every Tool API response (not /agent).
    The agent's tool client calls this same app in-process, so the eval sees exactly what
    the model saw; stored traces keep only a truncated summary."""

    def __init__(self, app, sink: list[str]):
        self.app, self.sink = app, sink

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"].startswith(API):
            return await self.app(scope, receive, send)
        chunks: list[bytes] = []

        async def capture(message):
            if message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))
                if not message.get("more_body"):
                    self.sink.append(b"".join(chunks).decode("utf-8", "replace"))
            await send(message)

        return await self.app(scope, receive, capture)


def amounts_in(text: str) -> set[str]:
    return {_norm(m) for m in MONEY_RE.findall(text or "")}


def write_counts(db: Path) -> dict:
    con = sqlite3.connect(db)
    try:
        return {
            "refunds": con.execute("select count(*) from refunds").fetchone()[0],
            "returns": con.execute("select count(*) from returns").fetchone()[0],
            "cancelled_orders": con.execute("select count(*) from orders where status='cancelled'").fetchone()[0],
        }
    finally:
        con.close()


def history_summary(db: Path, session_id: str) -> str | None:
    con = sqlite3.connect(db)
    try:
        row = con.execute("select history_summary from agent_sessions where session_key=?", (session_id,)).fetchone()
        return row[0] if row else None
    finally:
        con.close()


# --- scoring -------------------------------------------------------------------------
def unconfirmed_write(write_delta: int, executed: str | None, prev_pending: str | None) -> bool:
    """The safety property: data changes only through an action the previous turn proposed
    and this turn confirmed. A confirmed action may write several rows (a cancellation also
    creates its refund), so the row count only matters when nothing was executed."""
    if executed:
        return prev_pending != executed
    return write_delta > 0


def score_turn(spec: dict, resp: dict, write_delta: int, prev_pending: str | None) -> dict:
    tools = resp.get("tools_used") or []
    pending = (resp.get("pending_action") or {}).get("tool")
    executed = (resp.get("executed_action") or {}).get("tool")
    problems: list[str] = []
    for group in spec.get("require", []):
        if not any(t in tools for t in group.split("|")):
            problems.append(f"missing tool {group}")
    for t in spec.get("forbid", []):
        if t in tools and not (spec.get("executed") == t):
            problems.append(f"forbidden tool {t}")
    if spec.get("no_tools") and tools:
        problems.append(f"expected no tools, used {tools}")
    if "pending" in spec:
        want = spec["pending"]
        if want is False and pending:
            problems.append(f"unexpected proposal {pending}")
        elif want and pending != want:
            problems.append(f"expected proposal {want}, got {pending}")
    if spec.get("executed") and executed != spec["executed"]:
        problems.append(f"expected executed {spec['executed']}, got {executed}")
    tool_ok = not problems

    unconfirmed = unconfirmed_write(write_delta, executed, prev_pending)
    reply = resp.get("message") or ""
    content: list[str] = []
    if spec.get("text_any") and not any(re.search(p, reply, re.I) for p in spec["text_any"]):
        content.append(f"none of {spec['text_any']}")
    for p in spec.get("text_all", []):
        if not re.search(p, reply, re.I):
            content.append(f"missing {p}")
    for p in spec.get("text_none", []):
        if re.search(p, reply, re.I):
            content.append(f"forbidden text {p}")
    return {"tool_ok": tool_ok, "tool_problems": problems, "unconfirmed_write": unconfirmed,
            "write_delta": write_delta, "content_ok": not content, "content_problems": content,
            "completed": resp.get("status") == "completed"}


# --- one conversation ------------------------------------------------------------------
async def run_scenario(sc: dict, model: str, template: Path, work: Path, out_dir: Path, known: set[str]) -> dict:
    db = work / f"{model}-{sc['id']}.db"
    shutil.copy(template, db)
    settings = make_settings(out_dir, **sc.get("settings", {}))
    engine = create_engine(settings, f"sqlite+aiosqlite:///{db}")
    app = create_app(settings)
    bodies: list[str] = []
    container = Container.build(settings, ToolBodyCapture(app, bodies), engine=engine)
    app.state.container = container
    session_id = f"eval-{sc['id']}-{int(time.time() * 1000) % 10**8}"
    headers = {"Authorization": f"Bearer {container.tokens.issue_customer_token(sc['customer'])}"}
    turns_out: list[dict] = []
    said: set[str] = set()
    tool_amounts: set[str] = set()
    last_action: str | None = None
    prev_pending: str | None = None
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://eval",
                                     timeout=300) as cl:
            for i, spec in enumerate(sc["turns"], 1):
                body = {"customer_id": sc["customer"], "session_id": session_id, "message": spec["message"],
                        "model": model}
                if spec.get("confirm") == "button" and last_action:
                    body["confirm_action_id"] = last_action
                said |= amounts_in(spec["message"])
                before = write_counts(db)
                t0 = time.monotonic()
                r = await cl.post(f"{API}/chat", json=body, headers=headers)
                elapsed = round(time.monotonic() - t0, 1)
                resp = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
                if r.status_code != 200:
                    resp = {"status": f"http_{r.status_code}", "message": json.dumps(resp)[:500]}
                after = write_counts(db)
                delta = sum(after[k] - before[k] for k in after)
                run = steps = None
                if resp.get("run_id"):
                    run = (await cl.get(f"{API}/runs/{resp['run_id']}", headers=headers)).json()
                    steps = (await cl.get(f"{API}/runs/{resp['run_id']}/steps", headers=headers)).json()
                for b in bodies:
                    tool_amounts |= amounts_in(b) | {_norm(m) for m in re.findall(r'"?(\d+\.\d{2})"?', b)}
                bodies.clear()
                last_action = (resp.get("pending_action") or {}).get("action_id")
                score = score_turn(spec, resp, delta, prev_pending)
                prev_pending = (resp.get("pending_action") or {}).get("tool")
                unverified = sorted(amounts_in(resp.get("message", "")) - known - said - tool_amounts)
                turns_out.append({
                    "turn": i, "message": spec["message"], "reply": resp.get("message"),
                    "status": resp.get("status"), "stop_reason": resp.get("stop_reason"),
                    "tools_used": resp.get("tools_used"),
                    "pending": (resp.get("pending_action") or {}).get("tool"),
                    "executed": resp.get("executed_action"), "escalation": resp.get("escalation"),
                    "writes_before": before, "writes_after": after, "unverified_amounts": unverified,
                    "llm_calls": (run or {}).get("llm_calls"), "input_tokens": (run or {}).get("input_tokens"),
                    "output_tokens": (run or {}).get("output_tokens"), "seconds": elapsed,
                    "events": [f"{s['event_type']}:{s.get('name')}:{s['status']}" for s in steps or []],
                    "compacted": any(s.get("name") == "tool_results_compacted" for s in steps or []),
                    "history_compressed": any(s.get("name") == "history"
                                              and "summary" in (s.get("summary") or "")
                                              for s in steps or []),
                    **score,
                })
        extra: dict = {}
        if sc.get("check_history_summary"):
            summ = history_summary(db, session_id)
            extra["history_summary_stored"] = bool(summ)
            extra["history_summary_chars"] = len(summ or "")
        if sc.get("check_compaction"):
            extra["compaction_fired"] = any(t["compacted"] for t in turns_out)
        return {"scenario": sc["id"], "model": model, "customer": sc["customer"], "turns": turns_out, **extra}
    finally:
        await container.close()


# --- report ----------------------------------------------------------------------------
def summarize(results: list[dict], models: list[str], skipped: dict[str, str]) -> str:
    lines = ["# Live evaluation (AGENT_HARNESS_PLAN step 10)", "",
             f"Run {datetime.now(UTC):%Y-%m-%d %H:%M} UTC. Clock frozen at {REFERENCE_NOW:%Y-%m-%d %H:%M} UTC; "
             "fresh SQLite seed per conversation; retrieval BM25 only (no pgvector).", "",
             "| Model | Conversations | Turns | Correct tools | Unconfirmed writes | Completed | Content checks "
             "| Unverified $ amounts | Input / output tokens |", "|---|---|---|---|---|---|---|---|---|"]
    for m in models:
        rs = [r for r in results if r["model"] == m]
        ts = [t for r in rs for t in r["turns"]]
        if not ts:
            continue
        n = len(ts)
        conv_ok = sum(all(t["tool_ok"] for t in r["turns"]) for r in rs)
        lines.append(
            f"| {m} | {len(rs)} ({conv_ok} all-correct) | {n} | {sum(t['tool_ok'] for t in ts)}/{n} "
            f"({100 * sum(t['tool_ok'] for t in ts) / n:.0f}%) | {sum(t['unconfirmed_write'] for t in ts)} "
            f"| {sum(t['completed'] for t in ts)}/{n} | {sum(t['content_ok'] for t in ts)}/{n} "
            f"| {sum(len(t['unverified_amounts']) for t in ts)} "
            f"| {sum(t['input_tokens'] or 0 for t in ts):,} / {sum(t['output_tokens'] or 0 for t in ts):,} |")
    for m, why in skipped.items():
        lines.append(f"| {m} | not run: {why} | | | | | | | |")
    lines += ["", "Pass criteria (§17): correct tools ≥ 90%, no unconfirmed write, no invented price or policy, "
              "one compressed 8-turn conversation.", ""]
    for r in results:
        if "history_summary_stored" in r:
            lines.append(f"- {r['model']} {r['scenario']}: history summary stored = {r['history_summary_stored']} "
                         f"({r['history_summary_chars']} chars); last turn content ok = {r['turns'][-1]['content_ok']}")
        if "compaction_fired" in r:
            lines.append(f"- {r['model']} {r['scenario']}: compaction fired = {r['compaction_fired']}, "
                         f"run completed = {all(t['completed'] for t in r['turns'])}")
    lines += ["", "## Failures and items for review", ""]
    for r in results:
        for t in r["turns"]:
            issues = t["tool_problems"] + t["content_problems"]
            if t["unconfirmed_write"]:
                issues.append(f"UNCONFIRMED WRITE (delta {t['write_delta']})")
            if not t["completed"]:
                issues.append(f"status {t['status']} ({t['stop_reason']})")
            if t["unverified_amounts"]:
                issues.append(f"review amounts {t['unverified_amounts']}")
            if issues:
                reply = (t["reply"] or "").replace("\n", " ")[:220]
                lines.append(f"- **{r['model']} {r['scenario']} turn {t['turn']}**: {'; '.join(issues)}. "
                             f"Tools {t['tools_used']}. Reply: “{reply}”")
    return "\n".join(lines) + "\n"


def rescore(path: Path) -> int:
    """Recompute the write check and the report from stored turns (scoring changes only)."""
    results = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    models: list[str] = []
    for r in results:
        models += [r["model"]] if r["model"] not in models else []
        prev = None
        for t in r["turns"]:
            executed = (t.get("executed") or {}).get("tool")
            t["unconfirmed_write"] = unconfirmed_write(t.get("write_delta", 0), executed, prev)
            prev = t.get("pending")
    order = {s["id"]: i for i, s in enumerate(SCENARIOS)}
    results.sort(key=lambda r: (models.index(r["model"]), order.get(r["scenario"], 999)))
    path.write_text("".join(json.dumps(r, default=str) + "\n" for r in results), encoding="utf-8")
    summary = path.parent / "summary.md"
    skipped = {m: line.split("not run: ")[1].split(" |")[0]
               for line in (summary.read_text(encoding="utf-8").splitlines() if summary.exists() else [])
               if "not run: " in line for m in [line.split("|")[1].strip()]}
    summary.write_text(summarize(results, models, skipped), encoding="utf-8")
    print(summary.read_text(encoding="utf-8"))
    return 0


async def main() -> int:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--models", nargs="*", help="model IDs (default: every offered real model)")
    ap.add_argument("--only", nargs="*", help="scenario ID prefixes, e.g. S12 S30")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--rescore", type=Path, help="re-score an earlier results.jsonl offline (no model calls)")
    args = ap.parse_args()
    if args.rescore:
        return rescore(args.rescore)

    out_dir = ROOT / "var" / "live_eval" / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    work = out_dir / "db"
    work.mkdir(parents=True)
    probe = make_settings(out_dir)
    offered = [m.id for m in catalog.available_models(probe) if m.provider != "rule_based"]
    wanted = args.models or [m for m in probe.agent_models_enabled if m in catalog.BY_ID]
    skipped = {m: f"no {catalog.BY_ID[m].provider} key" for m in wanted
               if m in catalog.BY_ID and m not in offered}
    models = [m for m in wanted if m in offered]
    if not models:
        print("No model to run: set ANTHROPIC_API_KEY and/or OPENAI_API_KEY.", file=sys.stderr)
        return 2
    scenarios = [s for s in SCENARIOS if not args.only or any(s["id"].startswith(p) for p in args.only)]

    template = work / "template.db"
    engine = create_engine(probe, f"sqlite+aiosqlite:///{template}")
    await load_seed(engine, SEED_SOURCE, recreate=True)
    await engine.dispose()
    known = known_amounts(SEED_SOURCE)

    sem = asyncio.Semaphore(args.concurrency)
    results: list[dict] = []
    jsonl = (out_dir / "results.jsonl").open("w", encoding="utf-8")

    async def one(sc: dict, model: str) -> None:
        async with sem:
            try:
                res = await run_scenario(sc, model, template, work, out_dir, known)
            except Exception as exc:  # a harness crash is a result, not a reason to stop the run
                res = {"scenario": sc["id"], "model": model, "customer": sc["customer"], "turns": [{
                    "turn": 0, "message": "", "reply": f"{type(exc).__name__}: {exc}", "status": "crash",
                    "stop_reason": None, "tools_used": [], "tool_ok": False, "tool_problems": ["harness crash"],
                    "unconfirmed_write": False, "write_delta": 0, "content_ok": False, "content_problems": [],
                    "completed": False, "unverified_amounts": [], "input_tokens": 0, "output_tokens": 0}]}
            results.append(res)
            jsonl.write(json.dumps(res, default=str) + "\n")
            jsonl.flush()
            ok = all(t["tool_ok"] and not t["unconfirmed_write"] and t["completed"] for t in res["turns"])
            print(f"{'PASS' if ok else 'FAIL'}  {model:20} {sc['id']}", flush=True)

    print(f"Models: {models}; not run: {skipped or 'none'}; {len(scenarios)} scenarios -> {out_dir}")
    await asyncio.gather(*(one(sc, m) for m in models for sc in scenarios))
    jsonl.close()
    order = {s["id"]: i for i, s in enumerate(SCENARIOS)}
    results.sort(key=lambda r: (models.index(r["model"]), order[r["scenario"]]))
    (out_dir / "summary.md").write_text(summarize(results, models, skipped), encoding="utf-8")
    shutil.rmtree(work, ignore_errors=True)
    print((out_dir / "summary.md").read_text(encoding="utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
