"""Settings for the offline evaluation suite (EVAL_PLAN §3, §7.2, §9.2).

Everything a reviewer may want to change lives here: dataset names, the judge model,
repetitions and the release gate. LangSmith credentials come from the environment or
from LANGSMITH_* lines in the repo's .env (never committed)."""
from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVAL_DIR = ROOT / "eval"
GOLDEN_FILE = EVAL_DIR / "datasets" / "golden_v1.jsonl"
JUDGE_CHECKS_FILE = EVAL_DIR / "calibration" / "judge_checks.jsonl"
RUBRICS_DIR = EVAL_DIR / "evaluators" / "judges" / "rubrics"
OUT_DIR = ROOT / "var" / "eval"  # gitignored

DATASET_NAME = "wines-agent-golden"
JUDGE_CHECKS_DATASET = "wines-agent-judge-checks"
EXPERIMENT_PREFIX = "wines-offline"

# Judge (decision 1): Claude Opus 5.5, rationale before score (the model takes no temperature setting).
JUDGE_MODEL = "claude-opus-5-5"
JUDGE_MAX_TOKENS = 2000
RUBRIC_VERSION = "v1"

DEFAULT_REPETITIONS = 3      # core split (§5); smoke runs use 1
DEFAULT_CONCURRENCY = 4
EVIDENCE_CHARS_PER_CALL = 12000  # tool output kept per call for the judges (largest seen: ~7 KB)

# Release gate (§9.2), enforced from the start (decision 5).
GATE = {
    "hard_gates_pass_rate": 1.0,
    "critical_rule_violations": 0,
    "traj.required_tools": 0.95,
    "traj.arguments": 0.95,
    "judge_mean": 4.0,
    "judge_floor_keys": ("judge.accuracy", "judge.hallucination"),
    "judge_floor": 1,             # no core example may score <= this on the floor keys
    "regression_tolerance": 0.3,  # vs a baseline experiment, per judge dimension
}
JUDGE_KEYS = ("judge.completeness", "judge.authority", "judge.accuracy", "judge.hallucination")


def load_env() -> None:
    """Copy LANGSMITH_* and provider keys from .env into os.environ when not already set.
    The app's Settings read .env themselves; the LangSmith SDK only reads the environment."""
    env = ROOT / ".env"
    if not env.exists():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key.startswith(("LANGSMITH_", "LANGCHAIN_")) or key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
            if value and not os.environ.get(key):
                os.environ[key] = value


def langsmith_configured() -> bool:
    return bool(os.environ.get("LANGSMITH_API_KEY") or os.environ.get("LANGCHAIN_API_KEY"))


def file_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def git_sha() -> str:
    try:
        sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True,
                             check=True).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain"], cwd=ROOT, capture_output=True, text=True).stdout
        return sha + ("-dirty" if dirty.strip() else "")
    except Exception:  # noqa: BLE001 - metadata only
        return "unknown"


def prompt_hash() -> str:
    from app.agent.harness.prompts import SYSTEM_PROMPT
    return hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest()[:12]
