"""Offline token estimate: characters / 3, rounded up.

Deliberately conservative (it overestimates o200k by about 50%), so it also covers
tokenizers that count more. No tokenizer dependency and no network call per iteration."""
from __future__ import annotations

import json
import math
from typing import Any

from langchain_core.messages import BaseMessage

CHARS_PER_TOKEN = 3


def estimate(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN) if text else 0


def content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return json.dumps(content, default=str, separators=(",", ":"))


def message_tokens(msg: BaseMessage) -> int:
    return estimate(content_text(msg.content))


def tools_tokens(tool_definitions: list[dict]) -> int:
    return estimate(json.dumps(tool_definitions, separators=(",", ":")))
