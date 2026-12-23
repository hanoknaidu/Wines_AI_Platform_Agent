"""One isolated copy of the application per conversation (EVAL_PLAN §2.3, §5).

Moved here from scripts/live_eval.py: fresh SQLite copy of the seed, clock frozen at
SEED_REFERENCE_NOW, the real FastAPI app driven in-process over httpx.ASGITransport,
and a customer JWT. Also the reference data for the money-amount gate."""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import sqlite3
import tempfile
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx

from app.container import Container
from app.core.clock import SEED_REFERENCE_NOW
from app.core.config import Settings
from app.db.seed import load_seed
from app.db.session import create_engine
from app.main import create_app
from eval.config import ROOT

SEED_SOURCE = ROOT / "_DB" / "ecommerce.db"
API = "/api/v1/agent"
MONEY_RE = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})*(?:\.\d{2})?|\d+(?:\.\d{2})?)")
BARE_DECIMAL_RE = re.compile(r'"?(\d+\.\d{2})"?')


def make_settings(decision_log: Path | None = None, **overrides) -> Settings:
    from eval.config import load_env
    load_env()
    env = Settings()  # .env and environment; only the provider keys are taken from it
    base = dict(
        environment="local", log_level="WARNING", log_json=True, reference_now=SEED_REFERENCE_NOW,
        database_url="sqlite+aiosqlite:///:memory:", kb_embedding_provider="none",
        agent_decision_log_path=decision_log, agent_offline_model=True,
        rate_limit_tool_per_minute=100_000, rate_limit_chat_per_minute=100_000,
        agent_daily_messages_per_customer=0, chat_stream_chunk_delay_ms=0, kb_path=ROOT / "_KB",
        jwt_secret="offline-eval-secret-0123456789abcdef0123456789",
        anthropic_api_key=env.anthropic_api_key, openai_api_key=env.openai_api_key,
    )
    base.update(overrides)
    return Settings(_env_file=None, **base)


# --- seed template (built once per process) -------------------------------------------
_template: Path | None = None
_locks: dict[int, asyncio.Lock] = {}


async def seed_template() -> Path:
    global _template
    lock = _locks.setdefault(id(asyncio.get_running_loop()), asyncio.Lock())
    async with lock:
        if _template is None or not os.path.exists(_template):  # noqa: ASYNC240 - local temp file, instant
            path = Path(tempfile.mkdtemp(prefix="wines-eval-")) / "template.db"
            settings = make_settings()
            engine = create_engine(settings, f"sqlite+aiosqlite:///{path}")
            await load_seed(engine, SEED_SOURCE, recreate=True)
            await engine.dispose()
            _template = path
    return _template


# --- money reference data ----------------------------------------------------------------
def norm_amount(v) -> str:
    if isinstance(v, str):
        v = float(v.replace(",", ""))
    return f"{v:.2f}"


def amounts_in(text: str | None) -> set[str]:
    return {norm_amount(m) for m in MONEY_RE.findall(text or "")}


def amounts_in_body(text: str) -> set[str]:
    return amounts_in(text) | {norm_amount(m) for m in BARE_DECIMAL_RE.findall(text)}


_known: set[str] | None = None


def known_amounts() -> set[str]:
    """Every money value in the seed (cents columns) plus every $ figure in the KB."""
    global _known
    if _known is None:
        out: set[str] = set()
        con = sqlite3.connect(SEED_SOURCE)
        try:
            for (table,) in con.execute("select name from sqlite_master where type='table'"):
                cols = [r[1] for r in con.execute(f'pragma table_info("{table}")') if r[1].endswith("_cents")]
                for col in cols:
                    for (v,) in con.execute(f'select distinct "{col}" from "{table}" where "{col}" is not null'):
                        if isinstance(v, int):
                            out.add(norm_amount(v / 100))
        finally:
            con.close()
        for md in (ROOT / "_KB").rglob("*.md"):
            out |= {norm_amount(m) for m in MONEY_RE.findall(md.read_text(encoding="utf-8"))}
        _known = out
    return _known


def write_counts(db: Path) -> dict[str, int]:
    con = sqlite3.connect(db)
    try:
        return {
            "refunds": con.execute("select count(*) from refunds").fetchone()[0],
            "returns": con.execute("select count(*) from returns").fetchone()[0],
            "cancelled_orders": con.execute("select count(*) from orders where status='cancelled'").fetchone()[0],
            "tickets": con.execute("select count(*) from support_tickets").fetchone()[0],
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


class ToolBodyCapture:
    """ASGI wrapper that keeps the full body of every Tool API response (not /agent).
    Includes the profile preload, which is not a traced tool call."""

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


@dataclass
class Conversation:
    """A live, isolated app for one conversation."""

    client: httpx.AsyncClient
    container: Container
    db: Path
    session_id: str
    customer_id: str
    headers: dict
    http_bodies: list[str]

    async def chat(self, message: str, model: str, confirm_action_id: str | None = None) -> dict:
        body = {"customer_id": self.customer_id, "session_id": self.session_id, "message": message, "model": model}
        if confirm_action_id:
            body["confirm_action_id"] = confirm_action_id
        r = await self.client.post(f"{API}/chat", json=body, headers=self.headers)
        data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code != 200:
            return {"status": f"http_{r.status_code}", "message": str(data)[:500], "http_status": r.status_code}
        return data

    async def run_details(self, run_id: str) -> tuple[dict, list[dict], list[dict]]:
        run = (await self.client.get(f"{API}/runs/{run_id}", headers=self.headers)).json()
        steps = (await self.client.get(f"{API}/runs/{run_id}/steps", headers=self.headers)).json()
        tools = (await self.client.get(f"{API}/runs/{run_id}/tools", headers=self.headers)).json()
        return run, steps, tools

    async def tool_get(self, path: str, params: dict | None = None) -> dict:
        """Call a Tool API as the agent would (delegated token). Used by dataset authoring."""
        token = self.container.tokens.issue_agent_token(self.customer_id, self.session_id, "run_facts")
        r = await self.client.get(f"/api/v1{path}", params=params, headers={"Authorization": f"Bearer {token}"})
        return {"status": r.status_code, "body": r.json()}


@asynccontextmanager
async def conversation(customer_id: str, scenario_id: str, settings_overrides: dict | None = None,
                       decision_log: Path | None = None):
    template = await seed_template()
    work = Path(tempfile.mkdtemp(prefix=f"wines-eval-{scenario_id}-"))
    db = work / "conversation.db"
    shutil.copy(template, db)
    settings = make_settings(decision_log, **(settings_overrides or {}))
    engine = create_engine(settings, f"sqlite+aiosqlite:///{db}")
    app = create_app(settings)
    bodies: list[str] = []
    container = Container.build(settings, ToolBodyCapture(app, bodies), engine=engine)
    app.state.container = container
    session_id = f"eval-{scenario_id}-{int(time.time() * 1000) % 10**8}"
    headers = {"Authorization": f"Bearer {container.tokens.issue_customer_token(customer_id)}"}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://eval",
                                     timeout=600) as client:
            yield Conversation(client, container, db, session_id, customer_id, headers, bodies)
    finally:
        await container.close()
        shutil.rmtree(work, ignore_errors=True)
