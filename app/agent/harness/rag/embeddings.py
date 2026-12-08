"""Embeddings for RAG: LangChain's ``OllamaEmbeddings`` with a local ``nomic-embed-text`` model.

No API key is needed, whichever chat model the customer selects (decision Q8).
nomic expects task prefixes: ``search_document: `` when indexing and
``search_query: `` when searching."""
from __future__ import annotations

import asyncio
from typing import Protocol

from app.core.config import Settings


class Embedder(Protocol):
    model: str
    dim: int

    async def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    async def embed_query(self, text: str) -> list[float]: ...


class OllamaEmbedder:
    def __init__(self, settings: Settings) -> None:
        from langchain_ollama import OllamaEmbeddings

        self.model = settings.kb_embedding_model
        self.dim = settings.kb_embedding_dim
        self._timeout = settings.kb_embedding_timeout_s
        self._lc = OllamaEmbeddings(model=self.model, base_url=settings.ollama_base_url,
                                    client_kwargs={"timeout": settings.kb_embedding_timeout_s})

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return await self._lc.aembed_documents([f"search_document: {t}" for t in texts])

    async def embed_query(self, text: str) -> list[float]:
        return await asyncio.wait_for(self._lc.aembed_query(f"search_query: {text}"), timeout=self._timeout)


def build_embedder(settings: Settings) -> Embedder | None:
    return OllamaEmbedder(settings) if settings.kb_embedding_provider == "ollama" else None
