#!/usr/bin/env python
"""Score the receipt pipeline against checked truth, per photo condition.

    python tools/eval_receipts.py                        # every condition
    python tools/eval_receipts.py --conditions clean,blur
    python tools/eval_receipts.py --json artifacts/eval.json --out artifacts/eval.md

The dataset lives in ``tests/eval/receipts``; ``tools/render_eval_sources.py``
draws the rendered layouts. Every degradation is seeded, so two runs of the same
commit score the same pixels.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from modules.receipt_processing.receipt_processor import parse_receipt_images  # noqa: E402
from tests.eval import dataset, degrade, metrics  # noqa: E402


def parse_conditions(value: str) -> list[str]:
    if not value or value == "all":
        return list(degrade.DEGRADATIONS)
    chosen = [part.strip() for part in value.split(",") if part.strip()]
    unknown = [name for name in chosen if name not in degrade.DEGRADATIONS]
    if unknown:
        raise SystemExit(
            f"unknown condition(s): {', '.join(unknown)}\n"
            f"known: {', '.join(degrade.DEGRADATIONS)}"
        )
    return chosen


def run(
    conditions: list[str],
    only: list[str] | None,
    limit: int | None,
) -> dict:
    sources = dataset.load_sources(only)
    if not sources:
        raise SystemExit(
            "no receipt has both an image and a truth file under "
            f"{dataset.RECEIPTS_DIR}"
        )
    if limit:
        sources = sources[:limit]

    rows: list[tuple[str, dict]] = []
    details: list[dict] = []
    timings: list[float] = []
    for condition in conditions:
        scores = []
        truth_counts, predicted_counts = [], []
        for source in sources:
            picture = degrade.apply(condition, source.image, source.id)
            payload = degrade.encoded(picture)
            started = time.perf_counter()
            try:
                parsed = parse_receipt_images([(f"{source.id}.jpg", payload)])
            except Exception as exc:  # a crash is a failure, not a skip
                parsed = {"items": [], "receipt_total": None, "error": repr(exc)}
            elapsed = time.perf_counter() - started
            timings.append(elapsed)
            score = metrics.score_receipt(source.truth, parsed)
            scores.append(score)
            truth_counts.append(len(source.truth.get("items") or []))
            predicted_counts.append(len(parsed.get("items") or []))
            details.append({
                "condition": condition,
                "id": source.id,
                "seconds": round(elapsed, 2),
                "items": [
                    {
                        "name": item.get("ocr_product_name"),
                        "price": item.get("ocr_total_price"),
                    }
                    for item in parsed.get("items") or []
                ],
                "subtotal": parsed.get("subtotal"),
                "tax": parsed.get("tax_total"),
                "total": parsed.get("receipt_total"),
                "store": parsed.get("store_name"),
                "date": str(parsed.get("purchase_date")) if parsed.get("purchase_date") else None,
                "error": parsed.get("error"),
            })
        rows.append((condition, metrics.aggregate(scores, truth_counts, predicted_counts)))

    ordered = sorted(timings)
    summary = {
        "dataset": [
            {
                "id": source.id,
                "country": source.country,
                "layout": source.layout,
                "items": len(source.truth.get("items") or []),
            }
            for source in sources
        ],
        "conditions": dict(rows),
        "timings_seconds": {
            "count": len(timings),
            "median": round(statistics.median(timings), 2),
            "p95": round(ordered[max(0, int(round(len(ordered) * 0.95)) - 1)], 2),
            "max": round(ordered[-1], 2),
        },
        "details": details,
    }
    return summary


def render(summary: dict, label: str) -> str:
    header = [
        f"## {label}",
        "",
        f"Dataset: {len(summary['dataset'])} receipt(s) — "
        + ", ".join(
            f"{entry['id']} ({entry['country']}, {entry['items']} items)"
            for entry in summary["dataset"]
        ),
        "",
    ]
    body = [metrics.markdown_table(list(summary["conditions"].items()))]
    timing = summary["timings_seconds"]
    footer = [
        "",
        f"Timing over {timing['count']} reads: median {timing['median']} s, "
        f"p95 {timing['p95']} s, max {timing['max']} s.",
        "",
    ]
    return "\n".join(header + body + footer)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--conditions", default="all")
    parser.add_argument("--only", default="", help="comma separated receipt ids")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--label", default="Receipt pipeline evaluation")
    parser.add_argument("--json", type=Path, default=None)
    parser.add_argument("--out", type=Path, default=None)
    arguments = parser.parse_args()

    summary = run(
        parse_conditions(arguments.conditions),
        only=[name for name in arguments.only.split(",") if name] or None,
        limit=arguments.limit,
    )
    text = render(summary, arguments.label)
    print(text)
    if arguments.out:
        arguments.out.parent.mkdir(parents=True, exist_ok=True)
        arguments.out.write_text(text + "\n", encoding="utf-8")
    if arguments.json:
        arguments.json.parent.mkdir(parents=True, exist_ok=True)
        arguments.json.write_text(json.dumps(summary, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
