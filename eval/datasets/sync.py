"""Push golden_v1.jsonl to LangSmith as a new dataset version (EVAL_PLAN §4.4).

The JSONL in git is the source of truth. Example IDs are derived from scenario_id
(uuid5), so a re-sync updates examples in place instead of duplicating them, and
examples removed from the file are removed from the dataset. LangSmith versions the
dataset on every change; the file hash is also tagged so experiments can name it.

    python -m eval.datasets.sync            # validate + sync
    python -m eval.datasets.sync --check    # validate only (no network)
"""
from __future__ import annotations

import argparse
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from eval.config import DATASET_NAME, GOLDEN_FILE, file_sha, langsmith_configured, load_env  # noqa: E402
from eval.datasets.schema import load_golden  # noqa: E402

NAMESPACE = uuid.UUID("6f2b8f2e-6c1e-4c55-9a3e-1f0d7c3b9a11")


def example_id(scenario_id: str) -> uuid.UUID:
    return uuid.uuid5(NAMESPACE, scenario_id)


def sync(path: Path = GOLDEN_FILE, dataset: str = DATASET_NAME) -> dict:
    from langsmith.schemas import ExampleCreate

    from eval.tracing import make_client
    examples = load_golden(path)
    client = make_client()
    if client.has_dataset(dataset_name=dataset):
        ds = client.read_dataset(dataset_name=dataset)
    else:
        ds = client.create_dataset(dataset, description="Wines AI Platform Agent golden conversations "
                                                        "(eval/datasets/golden_v1.jsonl). One example = one "
                                                        "conversation; references are key facts, not answers.")
    existing = {str(e.id) for e in client.list_examples(dataset_id=ds.id)}
    wanted = {str(example_id(e.inputs.scenario_id)): e for e in examples}
    created = updated = 0
    new = []
    for eid, e in wanted.items():
        inputs = e.inputs.model_dump(mode="json")
        outputs = e.outputs.model_dump(mode="json", exclude_none=True)
        metadata = {**e.metadata.model_dump(mode="json", exclude_none=True), "scenario_id": e.inputs.scenario_id}
        if eid in existing:
            client.update_example(eid, inputs=inputs, outputs=outputs, metadata=metadata, split=e.metadata.splits,
                                  dataset_id=ds.id)
            updated += 1
        else:
            new.append(ExampleCreate(id=eid, inputs=inputs, reference_outputs=outputs, metadata=metadata,
                                     split=e.metadata.splits))
    for i in range(0, len(new), 50):
        client.create_examples(dataset_id=ds.id, examples=new[i:i + 50])
        created += len(new[i:i + 50])
    removed = sorted(existing - set(wanted))
    if removed:
        client.delete_examples(removed)
    tag = f"golden-{file_sha(path)}"
    try:
        client.update_dataset_tag(dataset_id=ds.id, as_of=datetime.now(UTC), tag=tag)
    except Exception as exc:  # noqa: BLE001 - tagging is a convenience
        print(f"warning: could not tag dataset version: {exc}", file=sys.stderr)
    return {"dataset": dataset, "created": created, "updated": updated, "removed": len(removed), "tag": tag,
            "examples": len(wanted)}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--check", action="store_true", help="validate the file only")
    ap.add_argument("--file", type=Path, default=GOLDEN_FILE)
    ap.add_argument("--dataset", default=DATASET_NAME)
    a = ap.parse_args()
    examples = load_golden(a.file)
    print(f"{a.file.name}: {len(examples)} examples valid (sha {file_sha(a.file)})")
    if a.check:
        return 0
    load_env()
    if not langsmith_configured():
        print("LANGSMITH_API_KEY is not set (environment or .env).", file=sys.stderr)
        return 2
    print(sync(a.file, a.dataset))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
