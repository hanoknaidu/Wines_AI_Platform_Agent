"""``decision_log.md``: every harness decision of every run, appended as one Markdown entry.

A second sink on the run recorder's events (the first is the database trace), so the two
never disagree. Off unless ``AGENT_DECISION_LOG_PATH`` is set. Every string passes through
``redact_text``; one locked write per run, so concurrent runs and workers cannot interleave.
Records harness decisions and model actions, never hidden reasoning."""
from __future__ import annotations

import fcntl
import os
from datetime import datetime
from pathlib import Path

from app.agent.harness.scratchpad import Scratchpad
from app.core.masking import redact_text

HEADER = "# Agent decision log\n\nOne entry per agent run, newest last. Generated; do not edit.\n"


def log_id(run_key: str, when: datetime) -> str:
    return f"RUN-{when:%Y%m%d}-{run_key.removeprefix('run_')[:6]}"


def _cell(text: object, limit: int = 240) -> str:
    s = redact_text(str(text if text is not None else "")) or ""
    s = " ".join(s.split()).replace("|", "\\|")
    return s if len(s) <= limit else s[: limit - 1] + "…"


def render(pad: Scratchpad, *, when: datetime, session_key: str, customer: str, question: str, meta: dict) -> str:
    lines = [
        f"## {log_id(pad.run_key, when)} · {when:%Y-%m-%d %H:%M:%S} UTC · {pad.request_name or 'unclassified'}",
        "",
        f"- Run: `{pad.run_key}` · session: `{session_key}` · customer: {customer} · model: {pad.model or '-'}",
        f"- Request: \"{_cell(question, 400)}\"",
        "",
        "| # | Stage | Decision | Status | Detail |",
        "|---|---|---|---|---|",
    ]
    for i, d in enumerate(pad.decisions, 1):
        lines.append(f"| {i} | {_cell(d.stage)} | {_cell(d.name)} | {_cell(d.status)} | {_cell(d.detail)} |")
    if pad.facts:
        facts = " · ".join(f"{k}={_cell(v, 60)}" for k, v in list(pad.facts.items())[:20])
        lines += ["", f"Facts (scratchpad): {facts}"]
    e = pad.exit
    lines += ["", (f"Exit: {e.get('status', '-')} · stop_reason: {e.get('stop_reason', '-')} · iterations "
                   f"{e.get('iterations', 0)}/{meta.get('max_iterations', '-')} · "
                   f"model calls {meta.get('llm_calls', 0)}"
                   f" · summarizer calls {pad.summarizer_calls} · tools {meta.get('tool_calls', 0)} · "
                   f"{meta.get('input_tokens', 0)} in / {meta.get('output_tokens', 0)} out tokens · "
                   f"{meta.get('duration_ms', 0) / 1000:.1f} s"), "", ""]
    return "\n".join(lines)


def append(path: Path, entry: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o640)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if os.fstat(fd).st_size == 0:
            os.write(fd, (HEADER + "\n").encode())
        os.write(fd, entry.encode())
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
