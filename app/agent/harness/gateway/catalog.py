"""Model registry: which models exist, which are offered, and which is the default.

Adding a model is one entry here. Adding a provider is one entry in
``PROVIDER_PACKAGES`` plus its key in Settings. A model is offered only when it
is on the approved list (``AGENT_MODELS_ENABLED``) and its provider has a key.
The offline rule-based planner is offered outside production when enabled; it
is an explicit choice, never a silent fallback.

Local models (provider ``ollama``) are not hard-coded: each name in
``OLLAMA_CHAT_MODELS`` becomes an entry, served by the Ollama at ``OLLAMA_BASE_URL``.
They cost nothing per token and keep every message on this machine."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from app.core.config import Settings

Provider = Literal["anthropic", "openai", "ollama", "rule_based"]
OFFLINE_MODEL = "rule-based"


@dataclass(frozen=True)
class ModelSpec:
    id: str
    provider: Provider
    label: str
    context_window: int
    input_usd_per_mtok: float
    output_usd_per_mtok: float


# Prices and windows from the Anthropic and OpenAI model pages, read 2026-11-25 (AGENT_DESIGN §4.3).
CATALOG: tuple[ModelSpec, ...] = (
    ModelSpec("claude-sonnet-5-5", "anthropic", "Claude Sonnet 5.5", 1_000_000, 2.0, 10.0),
    ModelSpec("claude-opus-5-5", "anthropic", "Claude Opus 5.5", 1_000_000, 4.0, 20.0),
    ModelSpec("claude-haiku-5-5", "anthropic", "Claude Haiku 5.5", 1_000_000, 0.10, 0.50),
    ModelSpec("gpt-6.2-sol", "openai", "GPT-6.2 Sol", 1_050_000, 2.0, 10.0),
    ModelSpec("gpt-6.2-astra", "openai", "GPT-6.2 Astra", 1_050_000, 8.0, 40.0),
    ModelSpec("gpt-6-luna", "openai", "GPT-6 Luna", 1_050_000, 0.10, 0.50),
    ModelSpec(OFFLINE_MODEL, "rule_based", "Offline planner (no model)", 1_000_000, 0.0, 0.0),
)
BY_ID = {m.id: m for m in CATALOG}


def local_models(settings: Settings) -> list[ModelSpec]:
    """One entry per configured Ollama model; the model's tag is its catalog ID."""
    return [ModelSpec(name, "ollama", f"{name} (local)", settings.ollama_context_window, 0.0, 0.0)
            for name in settings.ollama_chat_models]


def provider_configured(settings: Settings, provider: Provider) -> bool:
    if provider == "anthropic":
        return settings.anthropic_api_key is not None
    if provider == "openai":
        return settings.openai_api_key is not None
    if provider == "ollama":
        return bool(settings.ollama_chat_models)
    return settings.agent_offline_model and not settings.is_production


def available_models(settings: Settings) -> list[ModelSpec]:
    """Offered to customers: approved hosted models with a key, then local models, then the offline planner."""
    approved = set(settings.agent_models_enabled) | {OFFLINE_MODEL}
    hosted = [m for m in CATALOG if m.id in approved and provider_configured(settings, m.provider)]
    offline = [m for m in hosted if m.provider == "rule_based"]
    return [m for m in hosted if m.provider != "rule_based"] + local_models(settings) + offline


def default_model(settings: Settings) -> ModelSpec | None:
    offered = available_models(settings)
    for m in offered:
        if m.id == settings.agent_default_model:
            return m
    # Local models become the default only when named: one without tool calling cannot run the loop.
    hosted = [m for m in offered if m.provider not in ("rule_based", "ollama")]
    return (hosted or [m for m in offered if m.provider == "rule_based"] or offered or [None])[0]


def resolve(settings: Settings, model_id: str | None) -> ModelSpec | None:
    """The requested model if it is offered; the default when none was requested; None if unavailable."""
    if model_id is None:
        return default_model(settings)
    return next((m for m in available_models(settings) if m.id == model_id), None)


def smallest_window(settings: Settings) -> int:
    """For the system-prompt budget: the smallest window of any model we may call."""
    return min(m.context_window for m in CATALOG if m.provider != "rule_based")
