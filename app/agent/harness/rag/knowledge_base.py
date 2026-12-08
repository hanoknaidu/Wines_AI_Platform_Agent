"""Knowledge Base retrieval over _KB/**/*.md.

Each document's YAML frontmatter (id, title, category, intents, priority,
status, last_reviewed) becomes chunk metadata; bodies are split at `## `
headings. Retrieval is BM25 with small boosts for title/section matches,
intent match and document priority. It is dependency-free and deterministic.

The same chunker feeds the vector store (``ingest.py``), so BM25 and pgvector
share chunk IDs and the hybrid retriever (``retriever.py``) can fuse them.
Ingestion rules (AGENT_DESIGN §7.1):
* keep documents whose ``audience`` includes ``agent``; skip READMEs, templates and
  four internal documents (operating principles, tool reference, intent taxonomy, persona);
* split on ``## ``; a section over ~700 tokens is split on paragraphs or table rows,
  repeating the table header, and every chunk is prefixed with title and heading;
* tool names the agent does not have are mapped to real tools or to plain words."""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import structlog

log = structlog.get_logger(__name__)

_TOKEN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)?")
STOPWORDS = frozenset(
    "a an and are as at be been but by can could do does for from had has have how i if in into is it its "
    "me my of on or our so than that the their them then there these they this to was we were what when "
    "where which who why will with would you your yours about any".split()
)
EXCLUDED_FILES = {"kb-authoring-and-maintenance-standards.md", "research-references.md", "README.md",
                  "tool-reference.md", "brand-profile-template.md"}
# Internal documents: operating principles, tool reference, intent taxonomy, persona (KB-SYS-002/004/005/007).
# They describe the agent itself; the system prompt covers them.
INTERNAL_DOCS = {"KB-SYS-002", "KB-SYS-004", "KB-SYS-005", "KB-SYS-007"}
MAX_CHUNK_CHARS = 2_100  # ~700 tokens at ~3 characters per token

# KB workflows name tools from an older design. Map them to the 13 tools the agent has,
# or to plain words, so retrieved text never tells the model to call a tool it lacks.
TOOL_RENAMES = {
    "check_inventory": "search_products", "create_return_request": "submit_claim",
    "escalate_to_human": "create_support_ticket", "get_fulfillment_options": "get_delivery_estimate",
    "get_order_status": "get_order", "get_price": "search_products", "get_return_status": "get_order",
    "issue_refund": "submit_claim", "list_orders": "list_customer_orders", "track_shipment": "get_order",
    "get_loyalty_account": "get_account", "request_refund": "submit_claim",
    "check_refund_eligibility": "check_eligibility", "check_return_eligibility": "check_eligibility",
    "check_cancellation_eligibility": "check_eligibility", "get_account_summary": "get_account",
    "get_order_tracking": "get_order", "get_order_refunds": "get_order", "get_order_returns": "get_order",
    "list_support_tickets": "get_support_tickets", "get_support_ticket": "get_support_tickets",
}
NO_TOOL = {  # no such capability: describe it instead
    "log_event": "an internal note", "get_active_promotions": "the current promotions (ask the team)",
    "validate_promo_code": "a promo-code check by the team", "get_gift_card_balance": "a gift-card balance check",
    "adjust_loyalty_points": "a loyalty adjustment by the team", "lock_account": "an account lock by the team",
    "manage_address": "an address change in account settings", "modify_order": "an order change by the team",
    "redeem_reward": "a reward redemption at checkout", "respond_to_substitution": "a substitution reply",
    "send_password_reset": "a password reset from the sign-in page",
    "submit_price_match_request": "a price-match request ticket",
    "submit_privacy_request": "a privacy request ticket", "submit_product_request": "a product request ticket",
    "subscribe_back_in_stock": "a back-in-stock alert", "get_similar_products": "a similar-products search",
    "update_communication_preferences": "a preferences change in account settings",
    "update_customer_profile": "a profile change in account settings",
    "request_evidence_upload": "the photo upload link from the claim",
}
_TOOL_CALL = re.compile(r"`?\b(" + "|".join(sorted({*TOOL_RENAMES, *NO_TOOL}, key=len, reverse=True))
                        + r")\b(\([^)`]*\))?`?")


def normalize_tool_names(text: str) -> str:
    def swap(m: re.Match) -> str:
        name = m.group(1)
        if name in TOOL_RENAMES:
            return f"`{TOOL_RENAMES[name]}`"
        return NO_TOOL[name]

    return _TOOL_CALL.sub(swap, text)


def split_section(text: str, limit: int = MAX_CHUNK_CHARS) -> list[str]:
    """Split an oversize section on blank lines, then on table rows (repeating the header)."""
    if len(text) <= limit:
        return [text]
    units: list[str] = []
    for block in re.split(r"\n\s*\n", text):
        lines = block.splitlines()
        if len(block) > limit and len(lines) > 3 and lines[0].lstrip().startswith("|"):
            header = "\n".join(lines[:2])
            rows, cur = lines[2:], []
            for row in rows:
                if cur and len(header) + sum(len(r) + 1 for r in cur) + len(row) > limit:
                    units.append(header + "\n" + "\n".join(cur))
                    cur = []
                cur.append(row)
            if cur:
                units.append(header + "\n" + "\n".join(cur))
        elif len(block) > limit:
            units += [block[i:i + limit] for i in range(0, len(block), limit)]
        else:
            units.append(block)
    out, cur = [], ""
    for u in units:
        if cur and len(cur) + len(u) + 2 > limit:
            out.append(cur)
            cur = u
        else:
            cur = f"{cur}\n\n{u}" if cur else u
    if cur:
        out.append(cur)
    return out
PRIORITY_BOOST = {"critical": 1.15, "high": 1.05}


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Line-based `key: value` parser, same rules as scripts/validate_kb.py (the KB
    frontmatter is not strict YAML: titles may contain colons)."""
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end == -1:
        return {}, text
    meta: dict[str, str] = {}
    for line in text[4:end].splitlines():
        m = re.match(r"^([a-z_]+):\s*(.*)$", line)
        if m:
            meta[m.group(1)] = m.group(2).strip()
    return meta, text[end + 5 :]


def as_list(value: str) -> list[str]:
    value = value.strip()
    if value.startswith("[") and value.endswith("]"):
        return [x.strip().strip('"').strip("'") for x in value[1:-1].split(",") if x.strip()]
    return [value] if value else []


_SUFFIXES = ("ations", "ation", "ions", "ion", "ings", "ing", "ed", "es", "s")


def stem(word: str) -> str:
    """Tiny suffix stripper: refunds/refunded -> refund, rejected/rejection -> reject."""
    for suffix in _SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[: -len(suffix)]
    return word


def tokenize(text: str) -> list[str]:
    return [stem(t) for t in _TOKEN.findall(text.lower()) if t not in STOPWORDS and len(t) > 1]


@dataclass
class KBChunk:
    chunk_id: str
    doc_id: str
    title: str
    section: str
    text: str
    category: str
    intents: list[str]
    priority: str
    last_reviewed: str | None
    path: str
    tokens: Counter = field(repr=False, default_factory=Counter)
    length: int = 0


@dataclass
class KBHit:
    chunk_id: str
    doc_id: str
    title: str
    section: str
    text: str
    score: float
    category: str
    last_reviewed: str | None
    path: str

    def as_dict(self, max_chars: int = 1500) -> dict:
        text = self.text if len(self.text) <= max_chars else self.text[:max_chars].rsplit(" ", 1)[0] + " …"
        return {"id": self.doc_id, "title": self.title, "section": self.section, "text": text,
                "score": round(self.score, 3), "last_reviewed": self.last_reviewed}


class KnowledgeBase:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.chunks: list[KBChunk] = []
        self.doc_count = 0
        self._df: Counter = Counter()
        self._avgdl = 1.0

    # ------------------------------------------------------------------ loading
    @classmethod
    def load(cls, root: Path) -> KnowledgeBase:
        kb = cls(root)
        if not root.exists():
            log.warning("kb_missing", path=str(root))
            return kb
        for path in sorted(root.rglob("*.md")):
            if path.name in EXCLUDED_FILES:
                continue
            kb._add_document(path)
        kb._index()
        log.info("kb_loaded", documents=kb.doc_count, chunks=len(kb.chunks))
        return kb

    def _add_document(self, path: Path) -> None:
        meta, body = parse_frontmatter(path.read_text(encoding="utf-8"))
        if meta.get("status") in ("retired", "deprecated"):
            return
        audience = {a.strip() for a in re.split(r"[,|]", meta.get("audience", "agent"))}
        if "agent" not in audience or "template" in path.name or meta.get("id") in INTERNAL_DOCS:
            return
        doc_id = meta.get("id") or path.stem
        title = meta.get("title") or path.stem
        last_reviewed = meta.get("last_reviewed") or None
        intents = as_list(meta.get("intents", ""))
        sections = re.split(r"(?m)^## ", body)
        intro = sections[0].strip()
        parts = []
        if intro:
            parts.append(("Overview", re.sub(r"(?m)^# .*$", "", intro).strip()))
        for sec in sections[1:]:
            heading, _, text = sec.partition("\n")
            parts.append((heading.strip(), text.strip()))
        self.doc_count += 1
        for i, (heading, section_text) in enumerate(parts):
            if len(section_text) < 40:
                continue
            pieces = split_section(normalize_tool_names(section_text))
            for j, text in enumerate(pieces):
                # title and heading count twice: they are strong relevance signals
                tokens = Counter(tokenize(f"{title} {title} {heading} {heading} {text}"))
                self.chunks.append(KBChunk(
                    chunk_id=f"{doc_id}#{i}" + (f".{j}" if len(pieces) > 1 else ""), doc_id=doc_id, title=title,
                    section=heading, text=text, category=str(meta.get("category", "")), intents=intents,
                    priority=str(meta.get("priority", "")), last_reviewed=last_reviewed,
                    path=str(path.relative_to(self.root.parent)), tokens=tokens, length=sum(tokens.values()),
                ))

    def _index(self) -> None:
        self._df = Counter()
        for c in self.chunks:
            self._df.update(set(c.tokens))
        self._avgdl = sum(c.length for c in self.chunks) / max(len(self.chunks), 1)

    # ------------------------------------------------------------------ search
    def search(self, query: str, *, top_k: int = 4, category: str | None = None,
               intent: str | None = None) -> list[KBHit]:
        q = tokenize(query)
        if not q or not self.chunks:
            return []
        n = len(self.chunks)
        k1, b = 1.5, 0.75
        scored: list[tuple[float, KBChunk]] = []
        for c in self.chunks:
            if category and c.category != category:
                continue
            s = 0.0
            for t in q:
                tf = c.tokens.get(t)
                if not tf:
                    continue
                idf = math.log(1 + (n - self._df[t] + 0.5) / (self._df[t] + 0.5))
                s += idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * c.length / self._avgdl))
            if s <= 0:
                continue
            if intent and (intent in c.intents or intent.split(".")[0] in {i.split(".")[0] for i in c.intents}):
                s *= 1.25
            s *= PRIORITY_BOOST.get(c.priority, 1.0)
            scored.append((s, c))
        scored.sort(key=lambda x: x[0], reverse=True)
        hits, per_doc = [], Counter()
        for s, c in scored:
            if per_doc[c.doc_id] >= 2:  # diversity: at most two sections per document
                continue
            per_doc[c.doc_id] += 1
            hits.append(KBHit(c.chunk_id, c.doc_id, c.title, c.section, c.text, s, c.category, c.last_reviewed, c.path))
            if len(hits) >= top_k:
                break
        return hits

    def stats(self) -> dict:
        return {"documents": self.doc_count, "chunks": len(self.chunks)}
