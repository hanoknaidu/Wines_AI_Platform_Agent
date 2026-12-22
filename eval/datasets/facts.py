"""Dataset authoring aid: print what the Tool APIs return for a customer (EVAL_PLAN §4.4).

Every key fact in golden_v1.jsonl must match these outputs, read from the seed with
the clock frozen, exactly as the agent sees them. No model is called.

    python -m eval.datasets.facts C-100005                     # account, orders, tickets
    python -m eval.datasets.facts C-100005 --orders WA-100114  # + order detail and eligibility
    python -m eval.datasets.facts C-100001 --products "crisp white" --location NJ
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from eval.harness.app import conversation  # noqa: E402


def _show(title: str, res: dict, limit: int) -> None:
    text = json.dumps(res["body"], indent=1, default=str)
    print(f"\n=== {title} [{res['status']}] ===\n{text[:limit]}")


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("customer")
    ap.add_argument("--orders", nargs="*", default=[])
    ap.add_argument("--products", help="catalog query")
    ap.add_argument("--location", choices=["NJ", "NY"])
    ap.add_argument("--stores", action="store_true")
    ap.add_argument("--limit", type=int, default=6000)
    a = ap.parse_args()
    async with conversation(a.customer, "facts") as conv:
        c = a.customer
        _show("account", await conv.tool_get(f"/customers/{c}/account"), a.limit)
        _show("orders", await conv.tool_get(f"/customers/{c}/orders", {"limit": 20}), a.limit)
        _show("tickets", await conv.tool_get(f"/customers/{c}/tickets"), a.limit)
        for o in a.orders:
            _show(f"{o} order", await conv.tool_get(f"/orders/{o}"), a.limit)
            _show(f"{o} tracking", await conv.tool_get(f"/orders/{o}/tracking"), a.limit)
            _show(f"{o} refunds", await conv.tool_get(f"/orders/{o}/refunds"), a.limit)
            _show(f"{o} returns", await conv.tool_get(f"/orders/{o}/returns"), a.limit)
            for kind in ("refund", "return", "cancellation"):
                _show(f"{o} {kind} eligibility", await conv.tool_get(f"/orders/{o}/{kind}-eligibility"), a.limit)
        if a.products:
            params = {"query": a.products, **({"location": a.location} if a.location else {})}
            _show("products", await conv.tool_get("/products", params), a.limit)
        if a.stores:
            _show("stores", await conv.tool_get("/stores"), a.limit)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
