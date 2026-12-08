"""Retrieval behind ``search_kb``.

* ``BM25Retriever``: in-process keyword search. Used in tests (SQLite) and as the fallback.
* ``HybridRetriever``: pgvector cosine search fused with BM25 by reciprocal rank fusion.
  BM25 catches exact names (SKUs, producers); vectors catch paraphrases. A result is
  returned only when the best vector match clears ``KB_MIN_SIMILARITY``; otherwise the
  tool says there is no confirmed answer. If Ollama or the vector store is unavailable,
  it falls back to BM25 (``mode = bm25_fallback``): the tool never fails the run.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Protocol

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.harness.rag import vector_store
from app.agent.harness.rag.embeddings import Embedder
from app.agent.harness.rag.knowledge_base import PRIORITY_BOOST, KBHit, KnowledgeBase

log = structlog.get_logger(__name__)
CANDIDATES = 12
RRF_K = 60


@dataclass
class RetrievalResult:
    hits: list[KBHit]
    mode: str  # bm25 | hybrid | bm25_fallback


class Retriever(Protocol):
    kb: KnowledgeBase

    async def search(self, query: str, *, top_k: int = 4, category: str | None = None,
                     intent: str | None = None) -> RetrievalResult: ...

    def stats(self) -> dict: ...


class BM25Retriever:
    def __init__(self, kb: KnowledgeBase) -> None:
        self.kb = kb

    async def search(self, query: str, *, top_k: int = 4, category: str | None = None,
                     intent: str | None = None) -> RetrievalResult:
        return RetrievalResult(self.kb.search(query, top_k=top_k, category=category, intent=intent), "bm25")

    def stats(self) -> dict:
        return {**self.kb.stats(), "mode": "bm25"}


class HybridRetriever:
    def __init__(self, kb: KnowledgeBase, embedder: Embedder, session_factory: async_sessionmaker[AsyncSession],
                 min_similarity: float) -> None:
        self.kb = kb
        self.embedder = embedder
        self.session_factory = session_factory
        self.min_similarity = min_similarity
        self._by_id = {c.chunk_id: c for c in kb.chunks}

    async def search(self, query: str, *, top_k: int = 4, category: str | None = None,
                     intent: str | None = None) -> RetrievalResult:
        keyword = self.kb.search(query, top_k=CANDIDATES, category=category, intent=intent)
        try:
            qvec = await self.embedder.embed_query(query)
            async with self.session_factory() as db:
                vector = await vector_store.search(db, qvec, model=self.embedder.model, category=category,
                                                   limit=CANDIDATES)
        except Exception as exc:  # noqa: BLE001 - any embedder/DB failure degrades to keyword search
            log.warning("kb_vector_search_failed", error=type(exc).__name__)
            return RetrievalResult(keyword[:top_k], "bm25_fallback")
        if not vector:  # nothing ingested for this embedding model
            return RetrievalResult(keyword[:top_k], "bm25_fallback")
        vector = [v for v in vector if v.similarity >= self.min_similarity]
        if not vector:
            return RetrievalResult([], "hybrid")  # nothing relevant enough: no confirmed answer

        scores: Counter = Counter()
        sims = {v.chunk_id: v.similarity for v in vector}
        for rank, v in enumerate(vector):
            scores[v.chunk_id] += 1 / (RRF_K + rank + 1)
        for rank, h in enumerate(keyword):
            scores[h.chunk_id] += 1 / (RRF_K + rank + 1)
        hits, per_doc = [], Counter()
        for chunk_id, score in sorted(scores.items(), key=lambda kv: kv[1] * PRIORITY_BOOST.get(
                getattr(self._by_id.get(kv[0]), "priority", ""), 1.0), reverse=True):
            c = self._by_id.get(chunk_id)
            if c is None or per_doc[c.doc_id] >= 2:
                continue
            per_doc[c.doc_id] += 1
            hits.append(KBHit(c.chunk_id, c.doc_id, c.title, c.section, c.text, sims.get(chunk_id, score),
                              c.category, c.last_reviewed, c.path))
            if len(hits) >= top_k:
                break
        return RetrievalResult(hits, "hybrid")

    def stats(self) -> dict:
        return {**self.kb.stats(), "mode": "hybrid", "embedding_model": self.embedder.model}
