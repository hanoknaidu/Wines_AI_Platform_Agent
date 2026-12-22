"""LangSmith client with masking (EVAL_PLAN §10.4, decision 4).

Every string sent to LangSmith goes through the app's ``redact_text`` (card numbers,
SSNs, emails, phone numbers). Metadata keys that could carry runtime objects or
credentials (the graph's ``deps`` with the delegated agent token, tokens, auth
headers) are dropped. Offline runs use the synthetic seed; the same client is meant
for production tracing later."""
from __future__ import annotations

from typing import Any

from app.core.masking import redact_text

DROP_KEYS = {"deps", "token", "authorization", "api_key", "jwt", "secret", "password", "cookie"}


def _mask(value: Any, depth: int = 0) -> Any:
    if depth > 12:
        return value
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {k: ("[REDACTED]" if str(k).lower() in DROP_KEYS else _mask(v, depth + 1)) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask(v, depth + 1) for v in value]
    if isinstance(value, tuple):
        return tuple(_mask(v, depth + 1) for v in value)
    return value


def mask_inputs(inputs: dict) -> dict:
    return _mask(inputs)


def mask_outputs(outputs: dict) -> dict:
    return _mask(outputs)


def mask_metadata(metadata: dict) -> dict:
    return {k: _mask(v) for k, v in metadata.items() if str(k).lower() not in DROP_KEYS
            and not any(d in str(k).lower() for d in ("deps", "token", "secret"))}


def make_client():
    from langsmith import Client
    return Client(hide_inputs=mask_inputs, hide_outputs=mask_outputs, hide_metadata=mask_metadata)
