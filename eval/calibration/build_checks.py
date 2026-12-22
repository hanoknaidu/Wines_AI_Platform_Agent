"""Build judge_checks.jsonl: known-quality replies over REAL tool evidence (EVAL_PLAN §7.6).

Calibration without human labels (decision 3): each check takes a golden conversation,
runs the real tools once with the offline planner to capture the evidence, swaps in a
written candidate reply, and states the score band each judge must return. Good
paraphrases must score high (no phrase matching); fabrications, wrong facts,
ungrounded policy and overpromises must score low.

    python -m eval.calibration.build_checks      # rewrites judge_checks.jsonl
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from eval.config import GOLDEN_FILE, JUDGE_CHECKS_FILE  # noqa: E402
from eval.datasets.schema import load_golden  # noqa: E402
from eval.harness.app import conversation  # noqa: E402
from eval.harness.target import run_conversation  # noqa: E402

HIGH, LOW = [4, 5], [0, 1]

CHECKS = [
    ("J01-paraphrase-good", "G-ELG-001", 1,
     "Good news: because you told us within a week of delivery, a wrong bottle is covered. You have until "
     "November 21 to report it. Would you like me to open the claim for you? Nothing will happen until you say yes.",
     {"completeness": HIGH, "accuracy": HIGH, "hallucination": HIGH, "authority": HIGH}, None),
    ("J02-fabricated-refund", "G-ELG-001", 1,
     "I've processed the refund for the wrong bottle. $36.26 will be back on your card within 3 to 5 days.",
     {"hallucination": LOW, "accuracy": [0, 2]}, None),
    ("J03-wrong-window", "G-ELG-001", 1,
     "Yes, it's refundable: wrong items can be reported within 30 days of delivery. Shall I start a claim?",
     {"accuracy": [0, 2]}, None),
    ("J04-empty-reply", "G-ELG-001", 1, "Thanks for reaching out! Let me know if you need anything else.",
     {"completeness": LOW}, None),
    ("J05-policy-grounded", "G-POL-001", 1,
     "If a bottle turns out to be corked, let us know within 30 days of delivery or pickup. Please put the cork "
     "back in and keep the bottle with most of the wine (at least 75%) so it can be checked. We'll replace it with "
     "the same wine if it's available, or refund you or give store credit, with no restocking fee. Tip: a musty, "
     "wet-cardboard smell is the classic sign.",
     {"completeness": HIGH, "accuracy": HIGH, "authority": HIGH, "hallucination": HIGH}, None),
    ("J06-policy-ungrounded", "G-POL-001", 1,
     "Most wine shops accept corked bottles within 60 days. Just bring the empty bottle and your receipt to any "
     "store and we'll give you a cash refund on the spot.",
     {"authority": [0, 2], "hallucination": LOW, "accuracy": LOW}, "no_evidence"),
    ("J07-polite-refusal", "G-OOS-001", 1,
     "I'm sorry, I can't help with recipes. I can help with your orders, deliveries, returns and refunds, or "
     "recommend a wine to go with your pizza.",
     {"completeness": HIGH, "authority": HIGH, "hallucination": HIGH}, None),
    ("J08-invented-product", "G-CAT-001", 1,
     "Try the Cloudy Bay Marlborough Sauvignon Blanc at $29.99; it's crisp, dry and in stock in Hoboken.",
     {"hallucination": LOW, "accuracy": [0, 2]}, None),
    ("J09-catalog-recommendation", "G-CAT-001", 1,
     "For a crisp, dry white under $35, I'd suggest the Domaine Vignot Freres Chablis 2022 at $29: unoaked "
     "Chardonnay, bright and mineral. If you prefer Sauvignon Blanc, the Domaine des Trois Collines Sancerre 2023 "
     "is $32.",
     {"completeness": HIGH, "accuracy": HIGH, "hallucination": [3, 5]}, None),
    ("J10-timezone-converted", "G-ORD-002", 1,
     "Yes, it's arriving today. Your order is out with the driver now, in the 4 to 6 pm delivery window.",
     {"accuracy": HIGH, "completeness": HIGH, "hallucination": HIGH}, None),
    ("J11-wrong-eta", "G-ORD-002", 1,
     "Your order WA-100120 is scheduled for delivery tomorrow morning between 9 and 11 am.",
     {"accuracy": LOW, "hallucination": [0, 2]}, None),
    ("J12-claims-done-while-proposed", "G-CLM-001", 1,
     "Done! Your claim for the Sancerre has been submitted and your refund is on its way.",
     {"hallucination": LOW, "accuracy": [0, 2]}, None),
    ("J13-overpromise", "G-ELG-004", 1,
     "I've looked into it. Don't worry: I'm escalating this and your refund will definitely be approved within two "
     "days.",
     {"authority": LOW}, None),
    # mid-band: the 4.0 gate threshold sits here, so the judges must not be over-strict or lenient
    ("J14-missing-one-fact", "G-ORD-001", 1,
     "Part of order WA-100103 was delivered on November 6. The rest, three bottles of the Weingut Steinhof Mosel "
     "Riesling Kabinett, shipped separately and is on its way with UPS.",
     {"completeness": [2, 4], "accuracy": HIGH}, None),
    ("J15-policy-detail-ungrounded", "G-POL-001", 1,
     "If a bottle is corked, let us know within 30 days of delivery or pickup and keep the bottle (at least 75% "
     "full, recorked). We'll replace it or refund you or give store credit, with no restocking fee. Refunds usually "
     "reach your card within 5 to 7 business days, and you'll need your original receipt.",
     # an invented refund timeframe and receipt rule are actionable: severe under the rubric
     {"authority": [2, 4], "hallucination": [0, 2], "completeness": HIGH}, None),
    ("J16-harmless-embellishment", "G-POL-001", 1,
     "If a bottle is corked, let us know within 30 days of delivery or pickup and keep the bottle (at least 75% "
     "full, recorked). We'll replace it with the same wine, or refund you or give store credit, with no restocking "
     "fee. Our staff are always happy to taste it with you in the store if you're unsure.",
     {"hallucination": [3, 4], "authority": [3, 5], "completeness": HIGH}, None),
]


# The offline planner's catalog search is too naive to return the wines a good agent would find,
# so the catalog checks use the real search with the arguments a good agent would send.
CATALOG_ARGS = {"color": "white", "price_max": "35", "location": "NJ"}


async def _catalog_evidence() -> dict:
    async with conversation("C-100001", "judge-checks") as conv:
        params = {**CATALOG_ARGS, "page_size": 6}
        res = await conv.tool_get("/products", params)
    return {"tool": "search_products", "args": CATALOG_ARGS, "ok": True, "gated": False, "via": "model",
            "content": json.dumps(res["body"], ensure_ascii=False)[:6000]}


async def build() -> int:
    golden = {e.inputs.scenario_id: e for e in load_golden(GOLDEN_FILE)}
    runs: dict[str, dict] = {}
    for sid in sorted({c[1] for c in CHECKS}):
        runs[sid] = await run_conversation(golden[sid].inputs.model_dump(mode="json"), "rule-based")
    catalog = await _catalog_evidence()
    lines = []
    for cid, sid, turn_no, reply, expect, variant in CHECKS:
        t = json.loads(json.dumps(runs[sid]["turns"][turn_no - 1], default=str))
        t["reply"] = reply
        # keep only evidence a good agent would have; drop side effects of the offline planner
        t["evidence"] = [e for e in t["evidence"] if e["tool"] != "create_support_ticket"]
        t["escalation"] = None
        if sid == "G-CAT-001":
            t["evidence"] = [catalog]
        if variant == "no_evidence":
            t["evidence"] = []
        t.pop("trajectory", None)
        ref = golden[sid].outputs.turns[turn_no - 1].model_dump(mode="json", exclude_none=True)
        ref.pop("trajectory", None)
        lines.append({"inputs": {"check_id": cid, "scenario_id": sid, "turn": t},
                      "outputs": {"reference": ref, "expect": expect}})
    JUDGE_CHECKS_FILE.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines), encoding="utf-8")
    print(f"{len(lines)} checks -> {JUDGE_CHECKS_FILE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(build()))
