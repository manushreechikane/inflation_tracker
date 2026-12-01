#!/usr/bin/env python
"""Read one receipt photo with the live vision model, using your own key.

The key and the model name are read from the environment, never from a command
line argument, so they stay out of your shell history and this repo:

    GEMINI_MODEL=... GEMINI_API_KEY=... python tools/vision_live_check.py photo.jpg

It prints the model's reading, the reconciliation checks, and what the
on-device reader thought. Nothing is saved. Without a key it stops and says so.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from modules.receipt_processing.receipt_processor import parse_receipt_images  # noqa: E402
from modules.receipt_processing.vision_reader import (  # noqa: E402
    GeminiReader,
    prepare_image,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path)
    parser.add_argument("--timeout", type=float, default=30.0)
    arguments = parser.parse_args()

    model = os.environ.get("GEMINI_MODEL", "").strip()
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not model or not api_key:
        print(
            "GEMINI_MODEL and GEMINI_API_KEY must both be set in the environment.\n"
            "Add them under Settings -> Project settings -> Secrets for the app, "
            "or export them in this shell for a one-off check.",
            file=sys.stderr,
        )
        return 2
    if not arguments.image.exists():
        print(f"no such image: {arguments.image}", file=sys.stderr)
        return 2

    blob = arguments.image.read_bytes()
    print(f"image      {arguments.image} ({len(blob)} bytes)")
    print(f"prepared   {len(prepare_image(blob))} bytes, metadata stripped")

    reader = GeminiReader(model=model, api_key=api_key, timeout=arguments.timeout)
    print(f"model      {model}")

    parsed = parse_receipt_images(
        [(arguments.image.name, blob)], vision_reader=reader
    )
    if parsed.get("source") != "vision":
        print("\nThe vision reader returned nothing usable; the on-device reading is:")
        print(json.dumps({
            "store": parsed.get("store_name"),
            "total": parsed.get("receipt_total"),
            "items": [
                {"name": item.get("ocr_product_name"),
                 "price": item.get("ocr_total_price")}
                for item in parsed.get("items") or []
            ],
        }, indent=2))
        for note in parsed.get("photo_notes") or []:
            print(f"  note: {note}")
        return 1

    print("\nreading:")
    print(json.dumps(parsed.get("vision"), indent=2, ensure_ascii=False))
    print("\nreconciliation:")
    for check in parsed["validation"]["checks"]:
        mark = {"ok": "ok  ", "warn": "WARN", "fail": "FAIL"}[check["status"]]
        print(f"  {mark} {check['id']}: {check['detail']}")
    print(f"\nok: {parsed['validation']['ok']}")
    if parsed.get("review_fields"):
        print("needs a look: " + ", ".join(parsed["review_fields"]))
    return 0 if parsed["validation"]["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
