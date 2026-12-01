"""
Run the vision reader on one receipt image with YOUR key and print what it read.

Windows (cmd):
    pip install requests pillow
    set GEMINI_API_KEY=your_key_here
    set GEMINI_MODEL=the_flash_model_name_shown_in_AI_Studio
    python tools/vision_live_check.py whole_foods_01.jpg [truth.json]

Optional truth.json: {"store":..., "subtotal":..., "tax":..., "total":...,
                      "items":[{"name":..., "price":...}, ...]}
(keys price/line_price, tax/tax_total, total/receipt_total are all accepted)
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from modules.receipt_processing import vision_reader as vr  # noqa: E402


def pick(d, *keys):
    for k in keys:
        if k in d:
            return d[k]
    return None


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    key, model = os.environ.get("GEMINI_API_KEY"), os.environ.get("GEMINI_MODEL")
    if not key or not model:
        sys.exit("Set GEMINI_API_KEY and GEMINI_MODEL first (see top of this file).")
    res = vr.read_receipt(open(sys.argv[1], "rb").read(), key, model)

    print(f"STATUS: {res.status}   ok={res.ok}   needs_confirmation={res.needs_confirmation}")
    if res.error:
        print("ERROR:", res.error)
        return
    d = res.data
    print(f"store={d['store_name']!r} date={d['date']} currency={d['currency']}")
    for i in d["items"]:
        print(f"  {i['line_price']!s:>8}  {i['name']}   [{i['legibility']}] {i['detail'] or ''}")
    print(f"subtotal={d['subtotal']} discount={d['discount_total']} tax={d['tax_total']} "
          f"total={d['receipt_total']} printed_count={d['item_count_printed']} "
          f"paid={d['payment']['amount']}")
    print("CHECKS:")
    for c in res.checks:
        print(f"  [{c['status']:^4}] {c['name']}: {c['detail']}")
    for w in res.warnings:
        print("WARNING:", w)

    if len(sys.argv) > 2:
        t = json.load(open(sys.argv[2]))
        prices_read = sorted(i["line_price"] for i in d["items"] if i["line_price"] is not None)
        prices_true = sorted(pick(i, "price", "line_price") for i in t.get("items", []))
        rows = [
            ("subtotal", d["subtotal"], pick(t, "subtotal")),
            ("tax", d["tax_total"], pick(t, "tax", "tax_total")),
            ("total", d["receipt_total"], pick(t, "total", "receipt_total")),
            ("item prices", prices_read, prices_true),
        ]
        print("TRUTH COMPARISON:")
        for name, got, want in rows:
            print(f"  {'OK ' if got == want else 'DIFF'} {name}: read={got} truth={want}")


if __name__ == "__main__":
    main()
