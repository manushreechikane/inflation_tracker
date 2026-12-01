#!/usr/bin/env python3
"""Print every stage of the real receipt pipeline for one photo.

The app's path for an upload is:

    bytes -> imaging.open_image -> imaging.prepare -> Tesseract -> line rebuild
          -> parse_receipt_lines -> validation

This script runs exactly that path on a file and prints what each stage
produced, with the Tesseract config spelled out, so a wrong reading can be
placed at the stage that produced it rather than guessed at.

It also runs the reference experiment (3x cubic upscale, 51 px median-blur
background, divide) so the pipeline's own raw text can be compared with a
stronger reading of the same pixels, and prints which expected strings each
text contains.

Usage:
    .venv/bin/python tools/receipt_pipeline_diag.py [IMAGE] [--out DIR]

Default IMAGE: tests/fixtures/receipts/whole_foods_01.jpg
Exit codes: 0 ran, 2 image missing, 3 image unreadable.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import cv2
import numpy as np
import pytesseract
from PIL import Image

from config import settings
from modules.receipt_processing import imaging
from modules.receipt_processing import receipt_processor as rp

DEFAULT_IMAGE = ROOT / "tests" / "fixtures" / "receipts" / "whole_foods_01.jpg"
DEFAULT_EXPECTED = ROOT / "tests" / "fixtures" / "receipts" / "whole_foods_01.expected.json"

# What the paper in this photo actually prints. Used only to say which text
# contains it; the values come from the ground-truth JSON next door.
FALLBACK_TOKENS = [
    "WHOLE", "FOODS", "13.87", "0.29", "14.16",
    "3.29", "2.59", "4.99", "3.00", "Sold", "Items", "90.23",
]


def hr(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def tokens_found(text: str, tokens: list[str]) -> dict[str, bool]:
    lowered = text.lower()
    return {token: token.lower() in lowered for token in tokens}


def report_coverage(label: str, text: str, tokens: list[str]) -> dict[str, bool]:
    found = tokens_found(text, tokens)
    missing = [token for token, seen in found.items() if not seen]
    hits = len(found) - len(missing)
    print(f"{label}: {hits}/{len(found)} expected strings present")
    if missing:
        print(f"  missing: {', '.join(missing)}")
    return found


def dump_words(data: dict, limit: int = 400) -> None:
    """Every word Tesseract reported, with its box and confidence."""
    words = [
        (data["text"][i], data["conf"][i], data["left"][i], data["top"][i],
         data["width"][i], data["height"][i])
        for i in range(len(data.get("text", [])))
        if (data["text"][i] or "").strip()
    ]
    print(f"image_to_data: {len(words)} words")
    print(f"{'text':<22}{'conf':>6}{'left':>7}{'top':>7}{'w':>6}{'h':>6}")
    for text, conf, left, top, width, height in words[:limit]:
        print(f"{text:<22}{conf:>6}{left:>7}{top:>7}{width:>6}{height:>6}")
    if len(words) > limit:
        print(f"... {len(words) - limit} more words not shown")


def reference_text(path: Path, psm: int) -> str:
    """The reference experiment, verbatim: 3x cubic, 51 px median background."""
    img = cv2.imread(str(path))
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    up = cv2.resize(gray, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
    background = cv2.medianBlur(up, 51)
    flat = cv2.divide(up, background, scale=255)
    return pytesseract.image_to_string(flat, config=f"--oem 1 --psm {psm}")


def expected_tokens(expected: dict) -> list[tuple[str, str]]:
    """Every string the printed paper carries, with the name it is checked as.

    Names are matched by their last word (the product noun), the money by its
    two decimal places. A token table of whole lines would only say "no" for
    both a missing product and a single damaged letter.
    """
    tokens: list[tuple[str, str]] = []
    store = (expected.get("store_name") or "").split()
    if store:
        tokens.append((f"store {store[0]}", store[0]))
        if store[-1] != store[0]:
            tokens.append((f"store {store[-1]}", store[-1]))
    for item in expected.get("items", []):
        word = item["name"].split()[-1]
        tokens.append((f"name {word}", word))
    for item in expected.get("items", []):
        tokens.append((f"price {item['price']:.2f}", f"{item['price']:.2f}"))
    for key in ("subtotal", "tax_total", "receipt_total"):
        value = expected.get(key)
        if value is not None:
            tokens.append((f"{key} {value:.2f}", f"{value:.2f}"))
    tokens.append(("count Sold", "Sold"))
    tokens.append(("count Items", "Items"))
    return tokens


def coverage_table(texts: dict[str, str], tokens: list[tuple[str, str]]) -> None:
    """Which expected string survived into each text, one row per string."""
    labels = list(texts)
    widths = [max(len(name), 12) for name in labels]
    header = "".join(f"{name[:width]:>{width}}" for name, width in zip(labels, widths))
    print(f"{'expected string':<22}{header}")
    for label, token in tokens:
        needle = token.lower()
        marks = "".join(
            f"{('yes' if needle in texts[name].lower() else '-'):>{width}}"
            for name, width in zip(labels, widths)
        )
        print(f"{label:<22}{marks}")
    hits = "".join(
        f"{sum(1 for _, t in tokens if t.lower() in texts[name].lower()):>{width}}"
        for name, width in zip(labels, widths)
    )
    print(f"{'found':<22}{hits}  of {len(tokens)}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", nargs="?", default=str(DEFAULT_IMAGE))
    parser.add_argument("--expected", default=str(DEFAULT_EXPECTED))
    parser.add_argument("--out", default="/tmp/receipt-diag",
                        help="where the prepared images are written")
    parser.add_argument("--no-reference", action="store_true",
                        help="skip the 3x / median-blur reference experiment")
    parser.add_argument("--words", type=int, default=400,
                        help="how many image_to_data words to print")
    args = parser.parse_args()
    # The raw stages below call Tesseract directly, so point pytesseract at the
    # same binary the app would use before anything is printed.
    rp._configure_tesseract()

    path = Path(args.image)
    hr("STAGE 0  the file")
    if not path.exists():
        print(f"MISSING: {path}")
        print("The pipeline cannot be run: the file is not on disk.")
        print(f"Expected a {DEFAULT_IMAGE.name}, 400x1026, at that exact path.")
        return 2
    data = path.read_bytes()
    print(f"path      {path}")
    print(f"bytes     {len(data)}")
    print(f"sha256    {hashlib.sha256(data).hexdigest()}")
    with Image.open(path) as probe:
        print(f"size      {probe.size[0]}x{probe.size[1]} {probe.mode} {probe.format}")
        try:
            print(f"exif ori  {probe.getexif().get(0x0112, 1)}")
        except Exception as exc:  # pragma: no cover - exotic EXIF
            print(f"exif ori  unreadable ({exc})")

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    hr("STAGE 1  upload decode  (imaging.open_image)")
    image, orientation_notes = imaging.open_image(data)
    print(f"decoded   {image.size[0]}x{image.size[1]} {image.mode}")
    print(f"notes     {orientation_notes or '[]'}")

    hr("STAGE 2  preprocess  (imaging.prepare)")
    prepared = imaging.prepare(image)
    print(f"prepared  {prepared.image.size[0]}x{prepared.image.size[1]}")
    print(f"scale     {prepared.image.size[0] / image.size[0]:.2f}x wide, "
          f"{prepared.image.size[1] / image.size[1]:.2f}x tall")
    print(f"boundary  {prepared.boundary}")
    print(f"crop      {prepared.crop}")
    print(f"variants  {[name for name, _ in prepared.variants]}")
    print("notes")
    for note in prepared.notes:
        print(f"  - {note}")
    for name, picture in prepared.variants:
        target = out / f"variant-{name}.png"
        picture.save(target)
        print(f"saved     {target}  {picture.size[0]}x{picture.size[1]}")

    hr("STAGE 3  Tesseract raw output  (the config the pipeline uses)")
    print(f"tesseract {pytesseract.get_tesseract_version()}")
    print(f"cmd       {pytesseract.pytesseract.tesseract_cmd}")
    raw_by_variant: dict[str, str] = {}
    reference_by_psm: dict[int, str] = {}
    if not args.no_reference:
        for psm in (4, 6):
            reference_by_psm[psm] = reference_text(path, psm)
    for name, picture in prepared.variants:
        config = "--psm 6"
        print(f"\n--- variant '{name}'  config='{config}'")
        raw = pytesseract.image_to_string(picture, config=config)
        raw_by_variant[name] = raw
        print(f"image_to_string returned {len(raw)} characters, "
              f"{len(raw.splitlines())} lines")
        print("---8<--- raw text ---8<---")
        print(raw)
        print("---8<--- end raw text ---8<---")
        word_data = pytesseract.image_to_data(
            picture, config=config, output_type=pytesseract.Output.DICT
        )
        dump_words(word_data, args.words)

    hr("STAGE 3b  which expected strings survived into each raw text")
    columns = {f"{name[0].upper()}{name[1:]} psm6": text
               for name, text in raw_by_variant.items()}
    columns.update({f"ref{psm}x3 psm{psm}": text
                    for psm, text in reference_by_psm.items()})
    truth_path = Path(args.expected)
    tokens = FALLBACK_TOKENS
    if truth_path.exists():
        tokens = expected_tokens(json.loads(truth_path.read_text()))
    coverage_table(columns, tokens)

    hr("STAGE 4  line rebuild  (_read_lines: word boxes clustered by centre)")
    for name, picture in prepared.variants:
        lines = rp._read_lines(picture, "--psm 6")
        print(f"\n--- variant '{name}': {len(lines)} lines")
        for index, line in enumerate(lines):
            print(f"{index:>3}  conf={line.confidence!s:>5}  "
                  f"top={line.top:>6.0f}  |{line.text}")

    hr("STAGE 5  the reading the app keeps  (ocr_document_from_bytes)")
    document = rp.ocr_document_from_bytes(path.name, data)
    print(f"chosen reading: {len(document['lines'])} lines")
    print(f"meta: {json.dumps(document['meta'], default=str, indent=2)}")
    print("---8<--- lines the parser is given ---8<---")
    print("\n".join(line.text for line in document["lines"]))
    print("---8<--- end ---8<---")

    hr("STAGE 6  parser  (parse_receipt_images: roles, items, money, validation)")
    parsed = rp.parse_receipt_images([(path.name, data)])
    print("line roles")
    for row in parsed["line_roles"]:
        print(f"  {row['role']:<12} |{row['text']}")
    print("\nfields")
    for key in (
        "store_name", "purchase_date", "subtotal", "tax_total", "discount_total",
        "receipt_total", "total_strength", "items_total", "payment_total",
        "line_item_gap", "currency", "missing", "unclear", "review_fields",
    ):
        print(f"  {key:<16} {parsed.get(key)!r}")
    print("items")
    for item in parsed["items"]:
        print(f"  {item['ocr_total_price']:>8.2f}  qty={item['quantity']:<5} "
              f"|{item['ocr_product_name']}  "
              f"(name {item['ocr_name_confidence']}, price {item['ocr_price_confidence']}, "
              f"review={item['needs_review']})")
    print("sections")
    for name, state in parsed["sections"].items():
        print(f"  {name:<12} {state['status']:<11} {state['detail']}")
    print("validation")
    for check in parsed["validation"]["checks"]:
        print(f"  {check['status']:<5} {check['id']:<18} {check['detail']}")
    print(f"  ok={parsed['validation']['ok']} "
          f"needs_confirmation={parsed['validation']['needs_confirmation']}")
    print(f"confidence.total {parsed['confidence']['total']}")

    hr("STAGE 7  ground truth comparison")
    expected: dict = {}
    expected_path = Path(args.expected)
    if expected_path.exists():
        expected = json.loads(expected_path.read_text())
    tokens = FALLBACK_TOKENS
    store = expected.get("store_name")
    tokens = list(dict.fromkeys(
        ([store.split()[0], store.split()[-1]] if store else [])
        + [f"{price:.2f}" for price in [
            *(item["price"] for item in expected.get("items", [])),
            expected.get("subtotal") or 0, expected.get("tax_total") or 0,
            expected.get("receipt_total") or 0,
        ]]
        + ["Sold", "Items", "90.23"]
    )) or FALLBACK_TOKENS
    pipeline_text = "\n".join(line.text for line in document["lines"])
    print("expected strings, in the text the parser was actually given:")
    report_coverage("pipeline raw text", pipeline_text, tokens)
    for name, raw in raw_by_variant.items():
        report_coverage(f"variant '{name}' raw psm 6", raw, tokens)

    if expected:
        print("\nfield by field")
        pairs = [
            ("store_name", parsed.get("store_name"), expected.get("store_name")),
            ("purchase_date",
             str(parsed.get("purchase_date")) if parsed.get("purchase_date") else None,
             expected.get("purchase_date")),
            ("subtotal", parsed.get("subtotal"), expected.get("subtotal")),
            ("discount_total", parsed.get("discount_total"), expected.get("discount_total")),
            ("tax_total", parsed.get("tax_total"), expected.get("tax_total")),
            ("receipt_total", parsed.get("receipt_total"), expected.get("receipt_total")),
            ("items count", len(parsed.get("items", [])),
             len(expected.get("items", []))),
        ]
        for label, got, want in pairs:
            mark = "OK  " if got == want else "DIFF"
            print(f"  {mark} {label:<16} read={got!r} truth={want!r}")
        prices = sorted(item["ocr_total_price"] for item in parsed.get("items", []))
        truth_prices = sorted(item["price"] for item in expected.get("items", []))
        print(f"  {'OK  ' if prices == truth_prices else 'DIFF'} item prices      "
              f"read={prices} truth={truth_prices}")

    if not args.no_reference:
        hr("STAGE 8  reference experiment  (3x cubic, medianBlur 51, divide)")
        print("img = cv2.imread(path); g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)")
        print("up = cv2.resize(g, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)")
        print("bg = cv2.medianBlur(up, 51); flat = cv2.divide(up, bg, scale=255)")
        for psm in (4, 6):
            config = f"--oem 1 --psm {psm}"
            print(f"\n--- reference config='{config}'")
            text = reference_by_psm.get(psm) or reference_text(path, psm)
            print(f"image_to_string returned {len(text)} characters, "
                  f"{len(text.splitlines())} lines")
            print("---8<--- reference raw text ---8<---")
            print(text)
            print("---8<--- end reference raw text ---8<---")
            print("expected strings in this text:")
            report_coverage(f"reference psm {psm}", text, tokens)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
