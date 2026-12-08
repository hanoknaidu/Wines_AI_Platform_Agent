"""The ``kb_chunks`` table in PostgreSQL with pgvector (migration 0003).

Plain SQL on purpose: the table exists only on PostgreSQL, so it is kept out of
the ORM metadata that the SQLite test schema is built from."""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass
class VectorHit:
    chunk_id: str
    similarity: float


def _vec(values: list[float]) -> str:
    return "[" + ",".join(f"{v:.7f}" for v in values) + "]"


async def existing_hashes(db: AsyncSession) -> dict[str, tuple[str, str]]:
    rows = await db.execute(text("SELECT chunk_id, content_hash, embedding_model FROM kb_chunks"))
    return {r[0]: (r[1], r[2]) for r in rows}


async def upsert(db: AsyncSession, rows: list[dict]) -> None:
    if not rows:
        return
    await db.execute(text("""
        INSERT INTO kb_chunks (chunk_id, doc_id, title, section, content, category, priority, last_reviewed,
                               content_hash, embedding_model, embedding, updated_at)
        VALUES (:chunk_id, :doc_id, :title, :section, :content, :category, :priority, :last_reviewed,
                :content_hash, :embedding_model, CAST(:embedding AS vector), now())
        ON CONFLICT (chunk_id) DO UPDATE SET
            doc_id = EXCLUDED.doc_id, title = EXCLUDED.title, section = EXCLUDED.section,
            content = EXCLUDED.content, category = EXCLUDED.category, priority = EXCLUDED.priority,
            last_reviewed = EXCLUDED.last_reviewed, content_hash = EXCLUDED.content_hash,
            embedding_model = EXCLUDED.embedding_model, embedding = EXCLUDED.embedding, updated_at = now()
    """), [{**r, "embedding": _vec(r["embedding"])} for r in rows])


async def delete_missing(db: AsyncSession, keep: set[str]) -> int:
    current = await existing_hashes(db)
    stale = [cid for cid in current if cid not in keep]
    if stale:
        await db.execute(text("DELETE FROM kb_chunks WHERE chunk_id = ANY(:ids)"), {"ids": stale})
    return len(stale)


async def search(db: AsyncSession, query_vec: list[float], *, model: str, category: str | None,
                 limit: int) -> list[VectorHit]:
    """Exact cosine search; at ~650 rows a scan is fast enough, so there is no vector index."""
    sql = ("SELECT chunk_id, 1 - (embedding <=> CAST(:q AS vector)) AS similarity FROM kb_chunks "
           "WHERE embedding_model = :model" + (" AND category = :category" if category else "")
           + " ORDER BY embedding <=> CAST(:q AS vector) LIMIT :limit")
    params = {"q": _vec(query_vec), "model": model, "limit": limit}
    if category:
        params["category"] = category
    rows = await db.execute(text(sql), params)
    return [VectorHit(r[0], float(r[1])) for r in rows]


async def count(db: AsyncSession, model: str) -> int:
    return int((await db.execute(text("SELECT count(*) FROM kb_chunks WHERE embedding_model = :m"),
                                 {"m": model})).scalar_one())
