"""One-time ingestion: _KB/*.md -> chunks -> embeddings -> kb_chunks (pgvector).

Run with ``python scripts/ingest_kb.py`` (also the one-shot ``ingest`` job in
docker-compose). Running it again after a KB edit embeds only new or changed
chunks (content hash) and deletes chunks that no longer exist, in one transaction."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.harness.rag import vector_store
from app.agent.harness.rag.embeddings import Embedder
from app.agent.harness.rag.knowledge_base import KBChunk, KnowledgeBase

BATCH = 32


@dataclass
class IngestReport:
    documents: int
    chunks: int
    embedded: int
    unchanged: int
    deleted: int


def content_hash(c: KBChunk, model: str) -> str:
    raw = "\x1f".join((model, c.doc_id, c.title, c.section, c.category, c.priority, c.last_reviewed or "", c.text))
    return hashlib.sha256(raw.encode()).hexdigest()


def embed_text(c: KBChunk) -> str:
    """What gets embedded: the chunk prefixed with its document title and heading."""
    return f"{c.title}\n{c.section}\n\n{c.text}"


async def ingest(kb: KnowledgeBase, embedder: Embedder, session_factory: async_sessionmaker[AsyncSession]
                 ) -> IngestReport:
    async with session_factory() as db, db.begin():
        current = await vector_store.existing_hashes(db)
        todo = []
        for c in kb.chunks:
            h = content_hash(c, embedder.model)
            if current.get(c.chunk_id) != (h, embedder.model):
                todo.append((c, h))
        for i in range(0, len(todo), BATCH):
            batch = todo[i:i + BATCH]
            vectors = await embedder.embed_documents([embed_text(c) for c, _ in batch])
            await vector_store.upsert(db, [{
                "chunk_id": c.chunk_id, "doc_id": c.doc_id, "title": c.title, "section": c.section,
                "content": c.text, "category": c.category, "priority": c.priority,
                "last_reviewed": c.last_reviewed, "content_hash": h, "embedding_model": embedder.model,
                "embedding": v,
            } for (c, h), v in zip(batch, vectors, strict=True)])
        deleted = await vector_store.delete_missing(db, {c.chunk_id for c in kb.chunks})
    return IngestReport(kb.doc_count, len(kb.chunks), len(todo), len(kb.chunks) - len(todo), deleted)
