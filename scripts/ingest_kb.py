"""Ingest the Knowledge Base into pgvector (runs once; re-runs embed only changes).

    python scripts/ingest_kb.py

Needs PostgreSQL with migration 0003 applied and Ollama serving nomic-embed-text
(`ollama pull nomic-embed-text`)."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.agent.harness.rag.embeddings import OllamaEmbedder  # noqa: E402
from app.agent.harness.rag.ingest import ingest  # noqa: E402
from app.agent.harness.rag.knowledge_base import KnowledgeBase  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.db.session import create_engine, create_session_factory  # noqa: E402


async def main() -> int:
    settings = get_settings()
    if not settings.database_url.startswith("postgresql"):
        print("ingest_kb: the vector store needs PostgreSQL (DATABASE_URL)", file=sys.stderr)
        return 2
    engine = create_engine(settings)
    try:
        report = await ingest(KnowledgeBase.load(settings.kb_path), OllamaEmbedder(settings),
                              create_session_factory(engine))
    finally:
        await engine.dispose()
    print(f"ingest_kb: {report.documents} documents, {report.chunks} chunks; embedded {report.embedded}, "
          f"unchanged {report.unchanged}, deleted {report.deleted}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
