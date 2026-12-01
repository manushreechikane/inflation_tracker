#!/usr/bin/env python
"""Draw the rendered till layouts into tests/eval/receipts.

The real photograph is a fixture in its own right; the three rendered layouts
give the harness clean sources with hand-checked truth for the US and Indian
papers, so a degradation can be compared against the layout it came from.

    python tools/render_eval_sources.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests.eval.dataset import RECEIPTS_DIR  # noqa: E402
from tests.receipt_fixtures import render_layout  # noqa: E402

SOURCES = {
    "layout_whole_foods": "whole-foods",
    "layout_discount_summary": "discount-summary",
    "layout_multi_column": "multi-column",
}


def main() -> None:
    RECEIPTS_DIR.mkdir(parents=True, exist_ok=True)
    for name, layout in SOURCES.items():
        destination = RECEIPTS_DIR / f"{name}.png"
        destination.write_bytes(render_layout(layout))
        print(f"{destination.relative_to(RECEIPTS_DIR.parents[2])} ({destination.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
