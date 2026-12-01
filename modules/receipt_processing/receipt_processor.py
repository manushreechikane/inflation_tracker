"""Receipt file handling, OCR, extraction and financial validation.

The pipeline is deliberately staged so a bad photo still produces something a
person can correct:

    image -> imaging.prepare()  (orientation, perspective, light, noise)
          -> Tesseract word boxes -> lines (rebuilt from geometry)
          -> parse_receipt_lines() (roles, amounts, totals, confidence)
          -> validation (does the arithmetic reconcile?)

Parsing is heuristic: there is no universal receipt format. Nothing here
invents a value that was not read; a missing field stays missing and is
reported as missing.
"""
from __future__ import annotations

import hashlib
import io
import re
from dataclasses import dataclass
from datetime import date, datetime
from difflib import SequenceMatcher
from pathlib import Path

import pytesseract
from PIL import Image

from config import settings
from config.constants import (
    ALLOWED_EXTENSIONS,
    CATEGORY_KEYWORDS,
    COUNT_UNITS,
    MASS_UNITS,
    RECEIPT_KEYWORDS,
    VOLUME_UNITS,
)
from modules.receipt_processing import imaging, ocr_runtime


# --------------------------------------------------------------------------- #
# OCR
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class OcrLine:
    """One visual line of text.

    ``words`` keeps Tesseract's geometry and per-word confidence so later
    stages can tell a confident price from a guess, and so a name and a price
    printed in separate columns can be put back together.
    """

    text: str
    confidence: float | None = None
    words: tuple = ()
    top: float = 0.0
    bottom: float = 0.0


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _configure_tesseract() -> None:
    """Point Tesseract at the configured binary and bundled language data."""
    ocr_runtime.configure()


def _resolve_config(config: str | None) -> str:
    """Fill in the pinned engine mode and language data around a page mode."""
    if not config:
        return ocr_runtime.format_config(6)
    if "--oem" in config and "--tessdata-dir" in config:
        return config
    match = re.search(r"--psm\s+(\d+)", config)
    psm = int(match.group(1)) if match else 6
    return ocr_runtime.format_config(psm)


def _lines_from_variant(
    image: Image.Image, config: str | None = None
) -> list[OcrLine]:
    """Read one prepared image into rows of words.

    ``--psm 6`` (one uniform block of text) keeps a printed row together far
    better than the default page segmentation, which reads the description
    column and the price column as separate blocks. The parameter exists so a
    different segmentation can be tried without copying the row rebuild.
    """
    return _read_lines(image, config)


def _read_lines(image: Image.Image, config: str | None = None) -> list[OcrLine]:
    """Rebuild lines from word boxes instead of trusting Tesseract's blocks.

    ``--psm 6`` keeps the page as one column, but Tesseract's own line grouping
    still splits a receipt into a name block and a price block when the printed
    gap is wide. Clustering words by their vertical centre puts a product and
    its price back on the same line.
    """
    _configure_tesseract()
    data = pytesseract.image_to_data(
        image, config=_resolve_config(config), output_type=pytesseract.Output.DICT
    )
    words = []
    for index, word in enumerate(data.get("text", [])):
        word = (word or "").strip()
        if not word:
            continue
        try:
            confidence = float(data["conf"][index])
        except (TypeError, ValueError):
            confidence = -1.0
        words.append({
            "text": word,
            "conf": confidence,
            "left": float(data["left"][index]),
            "top": float(data["top"][index]),
            "width": float(data["width"][index]),
            "height": float(data["height"][index]),
        })
    if not words:
        return []

    heights = sorted(w["height"] for w in words if w["height"] > 0)
    median_height = heights[len(heights) // 2] if heights else 12.0
    tolerance = max(6.0, median_height * 0.6)

    rows: list[dict] = []
    for word in sorted(words, key=lambda w: w["top"] + w["height"] / 2):
        centre = word["top"] + word["height"] / 2
        for row in rows:
            if abs(row["centre"] - centre) <= tolerance:
                row["words"].append(word)
                row["centre"] = (row["centre"] * row["count"] + centre) / (row["count"] + 1)
                row["count"] += 1
                break
        else:
            rows.append({"centre": centre, "words": [word], "count": 1})

    lines: list[OcrLine] = []
    for row in rows:
        ordered = sorted(row["words"], key=lambda w: w["left"])
        text = re.sub(r"\s+", " ", " ".join(w["text"] for w in ordered)).strip()
        if not text:
            continue
        scores = [w["conf"] for w in ordered if w["conf"] > 0]
        lines.append(OcrLine(
            text=text,
            confidence=round(sum(scores) / len(scores), 1) if scores else None,
            words=tuple(
                (w["text"], w["conf"], w["left"], w["top"], w["width"], w["height"])
                for w in ordered
            ),
            top=min(w["top"] for w in ordered),
            bottom=max(w["top"] + w["height"] for w in ordered),
        ))
    lines.sort(key=lambda line: line.top)
    return lines


def _good_enough(parsed: dict) -> bool:
    """A read worth stopping at: nothing important is missing or doubtful."""
    return (
        parsed.get("receipt_total") is not None
        and parsed.get("purchase_date") is not None
        and len(parsed.get("items", [])) >= 3
        and not any(item.get("needs_review") for item in parsed.get("items", []))
        and (parsed.get("confidence", {}).get("total", {}).get("level") != "low")
    )


def _parse_score(parsed: dict) -> int:
    """How much useful structure a reading produced. Used to pick a variant."""
    score = 3 * len(parsed.get("items", []))
    score += 4 if parsed.get("receipt_total") is not None else 0
    score += 2 if parsed.get("subtotal") is not None else 0
    score += 1 if parsed.get("purchase_date") else 0
    score += 1 if parsed.get("store_name") else 0
    low = sum(
        1 for item in parsed.get("items", [])
        if item.get("ocr_price_confidence") is not None
        and item["ocr_price_confidence"] < 60
    )
    return score - 2 * low


def _ocr_page(image: Image.Image) -> tuple[list[OcrLine], imaging.Prepared]:
    """Try the prepared image variants, keep whichever reads best."""
    prepared = imaging.prepare(image)
    best_lines: list[OcrLine] = []
    best_score = -10_000
    best_parsed: dict | None = None
    for variant in prepared.variants:
        # Variants are ordered cheapest-first; a clean read stops the search,
        # a doubtful one is retried on the next binarisation.
        _, picture = variant
        lines = _lines_from_variant(picture)
        if not lines:
            continue
        parsed = parse_receipt_lines(lines)
        score = _parse_score(parsed)
        if score > best_score:
            best_lines, best_score, best_parsed = lines, score, parsed
        if _good_enough(parsed):
            break
    if best_parsed is not None and not _good_enough(best_parsed):
        # A small crop can still be too soft at the size the pipeline chose, so
        # one larger read is tried before giving up on the photo.
        larger = imaging.enlarge(prepared.variants[-1][1], 1.5)
        lines = _lines_from_variant(larger)
        if lines:
            parsed = parse_receipt_lines(lines)
            score = _parse_score(parsed)
            if score > best_score:
                best_lines, best_parsed = lines, parsed
                prepared.notes.append(
                    "read again at 1.5× because the first reading was doubtful"
                )
    return best_lines, prepared


def ocr_document_from_bytes(
    file_name: str, data: bytes, vision_reader=None
) -> dict:
    """OCR one upload and return its lines together with what was corrected.

    Passing a vision reader attaches its reading as ``document["vision"]``; the
    lines stay the on-device ones, so every existing caller is unaffected.
    """
    suffix = Path(file_name).suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        raise ValueError("Supported formats: JPG, PNG, and PDF")
    if suffix == ".pdf":
        try:
            from pdf2image import convert_from_bytes

            pages = convert_from_bytes(
                data, poppler_path=settings.POPPLER_PATH or None, dpi=220
            )
        except Exception as exc:  # pragma: no cover - depends on Poppler
            raise RuntimeError(f"Could not open PDF: {exc}") from exc
        lines: list[OcrLine] = []
        notes: list[str] = []
        for page in pages:
            page_lines, prepared = _ocr_page(page)
            lines.extend(page_lines)
            notes.extend(prepared.notes)
        meta = {
            "notes": notes,
            "boundary": {"found": False},
            "crop": {"top": False, "bottom": False, "left": False,
                     "right": False, "known": False},
            "pages": len(pages),
        }
        return {"name": file_name, "lines": lines, "meta": meta, "pages": len(pages)}

    image, orientation_notes = imaging.open_image(data)
    lines, prepared = _ocr_page(image)
    meta = prepared.meta
    meta["notes"] = orientation_notes + meta["notes"]
    document = {"name": file_name, "lines": lines, "meta": meta, "pages": 1}
    if vision_reader is not None:
        try:
            document["vision"] = vision_reader.read(data)
        except Exception:  # a reader must never take the app down
            document["vision"] = None
    return document


def ocr_lines_from_bytes(file_name: str, data: bytes) -> list[OcrLine]:
    """OCR an upload without writing it to disk (used by the public demo)."""
    return ocr_document_from_bytes(file_name, data)["lines"]


def ocr_lines_from_path(path: Path) -> list[OcrLine]:
    return ocr_lines_from_bytes(path.name, path.read_bytes())


def extract_text(file_path: Path) -> str:
    """Backwards-compatible: plain text for a file on disk."""
    return "\n".join(line.text for line in ocr_lines_from_path(file_path))


def extract_text_from_upload(file_name: str, data: bytes) -> str:
    """Backwards-compatible: plain text for an upload held in memory."""
    return "\n".join(line.text for line in ocr_lines_from_bytes(file_name, data))


def save_upload(file_name: str, data: bytes) -> tuple[Path, str]:
    suffix = Path(file_name).suffix.lower()
    if suffix not in ALLOWED_EXTENSIONS:
        raise ValueError("Supported formats: JPG, PNG, and PDF")

    file_hash = sha256_bytes(data)
    destination = settings.RECEIPTS_DIR / f"{file_hash}{suffix}"
    destination.write_bytes(data)
    return destination, file_hash


# --------------------------------------------------------------------------- #
# Numbers
# --------------------------------------------------------------------------- #

# A number token that may carry Indian or Western thousands separators.
_NUMBER = re.compile(r"(?<![\d.,])(\d[\d,]*(?:\.\d{1,2})?)(?![\d.,])")
# A number that ends the line, optionally followed by a currency mark or a
# closing bracket. This is how a receipt prints a line amount.
_END_AMOUNT = re.compile(
    r"(?:₹|rs\.?|inr|\$)?\s*(\d[\d,]*(?:\.\d{1,2})?)\s*"
    r"(?:₹|rs\.?|inr|\$|/-)?\s*[)*#]?\s*$",
    re.I,
)
# Some tills print an amount followed by a tax class letter: "BREAD 2.49 T".
_TAX_CLASS_END = re.compile(
    r"(\d[\d,]*(?:[.,]\d{1,2}))\s+[A-Za-z]{1,2}\s*[)*#]?\s*$"
)

_SHORT_TAIL = 3


def to_float(token: str) -> float | None:
    """Parse '1,299.00', '1,29,999', '65,50' and '65.00' into a float."""
    cleaned = token.strip().replace(" ", "").replace("₹", "").replace("$", "")
    cleaned = re.sub(r"(?i)(rs\.?|inr)", "", cleaned)
    if not cleaned:
        return None

    if "," in cleaned:
        whole, _, fraction = cleaned.partition(".")
        groups = whole.split(",")
        if len(groups) >= 3:
            # 1,29,999.50 -> Indian grouping, commas are thousands separators
            cleaned = "".join(groups) + (f".{fraction}" if fraction else "")
        elif len(groups) == 2 and len(groups[1]) == 3 and 1 <= len(groups[0]) <= 3:
            # 1,299.00 -> Western thousands separator
            cleaned = "".join(groups) + (f".{fraction}" if fraction else "")
        elif len(groups) == 2 and 1 <= len(groups[1]) <= 2:
            # 65,50 -> decimal comma
            cleaned = f"{groups[0]}.{groups[1]}"
        else:
            cleaned = cleaned.replace(",", "")
    try:
        return float(cleaned)
    except ValueError:
        return None


def amounts(line: str) -> list[float]:
    values = []
    for match in _NUMBER.finditer(line):
        value = to_float(match.group(1))
        if value is not None:
            values.append(value)
    return values


def end_amount(line: str) -> float | None:
    span = amount_span(line)
    return span[2] if span else None


def amount_span(text: str) -> tuple[int, int, float] | None:
    """Where the printed amount sits on a line, and what it is worth.

    Returns ``(start, end, value)``. A number that could be a pack size
    ("COKE 1 L") or a count is not accepted as a price.
    """
    match = _END_AMOUNT.search(text)
    if match:
        value = to_float(match.group(1))
        if value is not None:
            return match.start(1), match.end(1), value
    match = _TAX_CLASS_END.search(text)
    if match:
        value = to_float(match.group(1))
        if value is not None:
            return match.start(1), match.end(1), value
    # Amount followed by a very short marker ("2.49 A", "2.49 *"). Only money
    # with a decimal part is trusted here, otherwise "MILK 1 L" would become ₹1.
    for match in reversed(list(_NUMBER.finditer(text))):
        tail = text[match.end():].strip()
        if len(tail) <= _SHORT_TAIL and not any(character.isdigit() for character in tail):
            token = match.group(1)
            if "." in token or "," in token:
                value = to_float(token)
                if value is not None:
                    return match.start(1), match.end(1), value
    return None


def _money_values(text: str) -> list[float]:
    """Numbers on a line that are money, not item counts or percentages."""
    values = []
    for match in _NUMBER.finditer(text):
        tail = text[match.end():].lstrip()
        if tail.startswith("%"):
            continue
        if re.match(r"(?i)(items?|qty|count|pcs|nos|units?)\b", tail):
            continue
        value = to_float(match.group(1))
        if value is not None:
            values.append(value)
    return values


# --------------------------------------------------------------------------- #
# Dates
# --------------------------------------------------------------------------- #

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        candidate = date(year, month, day)
    except ValueError:
        return None
    if not (2000 <= candidate.year <= 2100):
        return None
    return candidate


def parse_date(text: str) -> date | None:
    """Day-first by default (Indian receipts); also handles ISO and month names."""
    # 2026-11-22 / 2026/11/22
    match = re.search(r"\b(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})\b", text)
    if match:
        found = _safe_date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        if found:
            return found
    # 22/11/2026 or 22-11-26
    match = re.search(r"\b(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})\b", text)
    if match:
        day, month, year = (int(part) for part in match.groups())
        year = year + 2000 if year < 100 else year
        found = _safe_date(year, month, day) or _safe_date(year, day, month)
        if found:
            return found
    # 22 Nov 2026 / Nov 22, 2026
    match = re.search(r"\b(\d{1,2})\s+([A-Za-z]{3,9})\.?\s+(20\d{2})\b", text)
    if match:
        month = _MONTHS.get(match.group(2).lower())
        if month:
            found = _safe_date(int(match.group(3)), month, int(match.group(1)))
            if found:
                return found
    match = re.search(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(20\d{2})\b", text)
    if match:
        month = _MONTHS.get(match.group(1).lower())
        if month:
            found = _safe_date(int(match.group(3)), month, int(match.group(2)))
            if found:
                return found
    return None


# --------------------------------------------------------------------------- #
# Product names, quantities and pack sizes
# --------------------------------------------------------------------------- #

_PACK = re.compile(
    r"(\d+(?:\.\d+)?)\s*(kg|kgs|kilogram|kilo|gm|gms|gram|grams|g|ml|millilitre|"
    r"milliliter|cc|ltr|litres|liters|litre|liter|lt|l|pcs|pc|pieces|piece|nos|"
    r"pack|pkt|packet|dozen)\b",
    re.I,
)

_LEADING_QTY = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(?:x|\*|@|nos\.?)\s+", re.I)
_QTY_AT_END = re.compile(r"\s+(\d+)\s*(?:x|\*)\s*$", re.I)
_UNIT_PRICE = re.compile(
    r"(?<![\d.])(\d+(?:\.\d+)?)\s*[@x]\s*(\d[\d,]*(?:[.,]\d{1,2})?)\s*$", re.I
)


def parse_pack(name: str) -> tuple[float | None, str | None]:
    """Return (size, base_unit) normalised to grams / millilitres / count."""
    matches = list(_PACK.finditer(name))
    if not matches:
        return None, None
    match = matches[-1]
    size = float(match.group(1))
    if size <= 0:
        # "0G" is a damaged letter, not a zero-gram pack.
        return None, None
    unit = match.group(2).lower()
    if unit in MASS_UNITS:
        return round(size * MASS_UNITS[unit], 3), "g"
    if unit in VOLUME_UNITS:
        return round(size * VOLUME_UNITS[unit], 3), "ml"
    if unit in COUNT_UNITS:
        return round(size * COUNT_UNITS[unit], 3), "pcs"
    return None, None


def parse_quantity(name: str) -> tuple[float, str]:
    """Pull a leading or trailing multiplier out of a product name."""
    match = _LEADING_QTY.match(name)
    if match:
        return float(match.group(1)), name[match.end():].strip()
    match = _QTY_AT_END.search(name)
    if match:
        return float(match.group(1)), name[: match.start()].strip()
    return 1.0, name


def clean_name(name: str) -> str:
    # A price mark the photo put inside the description is not part of a name.
    name = re.sub(r"[\u20b9$\u20ac\u00a3\u00a5]", " ", name)
    cleaned = re.sub(r"[\[\]{}|]", " ", name)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .-*:|/\\t")
    # Trailing unit price left over from "Milk 2 @ 65.00" style lines.
    cleaned = re.sub(r"\s+\d+(?:[.,]\d+)?\s*@\s*$", "", cleaned)
    cleaned = re.sub(r"\s+\d+(?:[.,]\d{1,2})\s*$", "", cleaned)
    return cleaned.strip(" .-*:|/\\t")


_GLUED_PACK = re.compile(
    r"(?<=[A-Za-z])(\d{1,4})\s*(kg|kgs|g|gm|gms|ml|l|ltr|lt|pcs|pc)\b", re.I
)


def _space_pack(name: str) -> str:
    """`TOORDAL1KG` is a description and a pack size that OCR ran together."""
    spaced = _GLUED_PACK.sub(lambda match: f" {match.group(1)} {match.group(2)}", name)
    return re.sub(r"\s+", " ", spaced).strip()


def guess_category(name: str) -> str:
    lowered = name.lower()
    for category, keywords in CATEGORY_KEYWORDS.items():
        if any(keyword in lowered for keyword in keywords):
            return category
    return "Other"


def _looks_like_metadata(line: str) -> bool:
    lowered = line.lower()
    return any(keyword in lowered for keyword in RECEIPT_KEYWORDS)


# --------------------------------------------------------------------------- #
# Line roles: item, subtotal, tax, discount, total, tender, metadata
# --------------------------------------------------------------------------- #

# --------------------------------------------------------------------------- #
# Line roles: product, subtotal, tax, discount, total, payment, tax summary
# --------------------------------------------------------------------------- #

_GRAND_TOTAL = re.compile(
    r"\b(grand\s*total|total|amount\s*(due|payable)|balance\s*(due|payable)|"
    r"net\s*(amount|payable|total)|bill\s*(total|amount)|to\s*pay)\b",
    re.I,
)
_STRONG_TOTAL = re.compile(
    r"(grand\s*total|total\s*(due|amount|payable|paid|sale)|amount\s*(due|payable)|"
    r"balance\s*(due|payable)|net\s*(amount|payable|total)|bill\s*(total|amount)|"
    r"\bto\s*pay\b)",
    re.I,
)
_TAX = re.compile(
    r"\b(tax|gst|cgst|sgst|igst|vat|sales\s*tax|service\s*tax|cess|levy|surcharge)\b",
    re.I,
)
# A tax breakdown restates the tax; it is not another tax to add to the bill.
# A till may print both "Tax/fee: 1.00" and "Tax/fee Total: 1.00", and adding
# the two together doubles the tax on an otherwise clean receipt.
_TAX_RESTATE = re.compile(
    r"\b(total\s*tax|tax\s*(?:[/&]\s*fee\s*)?total|fee\s*total|"
    r"total\s*(gst|vat|cgst|sgst))\b",
    re.I,
)
_TAX_SUMMARY = re.compile(
    r"\b(tax\s*(summary|breakdown|detail|details|analysis)|vat\s*(summary|breakdown))\b",
    re.I,
)
_SUBTOTAL = re.compile(
    r"\b(sub\s*-?\s*total|subtotal|total\s*before|items?[\s-]*total|merchandise|"
    r"net\s*(total|sales))\b",
    re.I,
)
_DISCOUNT = re.compile(
    r"\b(discount|discounts|saving|savings|coupon|voucher|promo|offer|member\s*price|"
    r"reduced|markdown|less)\b",
    re.I,
)
_TENDER = re.compile(
    r"\b(cash|card|credit|debit|visa|mastercard|amex|upi|paid|payment|tender|tendered|"
    r"change|rounding|round\s*off|return|refund)\b",
    re.I,
)
_COUNT_LINE = re.compile(
    r"\b(items?|itms|count|qty|quantity|units?|pieces|articles|lines?)\b", re.I
)
# The till restating an offer under the item it belongs to: "1 @ 2 for $6.00".
_PROMO_DETAIL = re.compile(
    r"^\s*\d+\s*(?:@|x)\s*[\d.,]+\s*(?:for|ea|each|lb|/)\b", re.I
)
_META_LINE = re.compile(
    r"\b(invoice|bill\s*(no|number)|gstin|hsn|sku|barcode|phone|mobile|tel|telephone|"
    r"date|time|cashier|operator|counter|terminal|auth|approval|ref|reference|"
    r"survey|feedback|points|rewards?|thank|welcome|visit\s*again|store\s*#|"
    r"www\.|http|order|table)\b",
    re.I,
)
_DATE_LIKE = re.compile(r"\b\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}\b|\b20\d{2}[-/.]\d{1,2}[-/.]\d{1,2}\b")
_CURRENCY = re.compile(r"[₹$]|\brs\.?\b|\binr\b", re.I)
# An item code printed in front of a description ("100234 DESCRIPTION HERE").
_ITEM_CODE = re.compile(r"^\s*(?:\d{5,14}|[A-Z]{0,2}\d{4,})\s*(?:[-=:*#|]\s*)?")
# A header line that is an address rather than the shop's name.
_ADDRESS = re.compile(
    r"\b(st|street|ave|avenue|blvd|boulevard|rd|road|suite|ste|lane|ln|drive|dr|"
    r"floor|fl|zip|\d{5}(?:-\d{4})?|po\s*box)\b",
    re.I,
)
_LABEL_LINE = re.compile(
    r"^\s*(date|time|cashier|operator|term|terminal|auth|approval|ref|reference|member|"
    r"store|trans|transaction|tel|phone|invoice|bill|order|table|server|register|upc|sku)\b",
    re.I,
)

# Roles that mark the beginning of the money summary at the foot of a receipt.
_SUMMARY_ROLES = frozenset({"subtotal", "tax", "tax_total", "total", "tender", "tax_summary"})
_FINANCIAL_ANCHORS = frozenset({"subtotal", "total", "tax_total", "tax_summary"})


def _price_span(text: str) -> tuple[int, int, float] | None:
    """The amount a till printed as money.

    A bare integer is not a price: it is far more often a house number, a store
    number, an item count or a barcode fragment. Money carries a decimal part or
    a currency mark.
    """
    span = amount_span(text)
    if span is None:
        return None
    start, end, _ = span
    token = text[start:end]
    if "." in token or "," in token:
        return span
    near = text[max(0, start - 4):start] + " " + text[end:end + 4]
    if _CURRENCY.search(near):
        return span
    return None


def _product_name_ok(name: str) -> bool:
    letters = sum(character.isalpha() for character in name)
    visible = sum(not character.isspace() for character in name)
    if letters < 2 or visible == 0:
        return False
    return letters / visible >= 0.4


def _is_negative(text: str, start: int) -> bool:
    before = text[:start].rstrip()
    after = text[start:].strip()
    return before.endswith("-") or before.endswith("(") or after.endswith("-")


def _line_height(line: OcrLine) -> float:
    heights = sorted(word[5] for word in line.words if len(word) > 5 and word[5] > 0)
    return heights[len(heights) // 2] if heights else 0.0


def _store_like(text: str) -> bool:
    """A shop name, not an address, a phone number or a till label."""
    stripped = text.strip()
    if not (4 <= len(stripped) <= 60):
        return False
    letters = sum(character.isalpha() for character in stripped)
    visible = sum(not character.isspace() for character in stripped)
    if letters < 4 or letters / visible < 0.5:
        return False
    if _price_span(stripped) is not None or _money_values(stripped):
        return False
    if _looks_like_metadata(stripped) or _DATE_LIKE.search(stripped):
        return False
    if _LABEL_LINE.match(stripped) or _ADDRESS.search(stripped):
        return False
    if re.search(r"\d{4,}", stripped):
        return False
    return True


def _normalised_name(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _is_item_name(lines: list[OcrLine], index: int, item_names: set[str]) -> bool:
    """A header line that is really the first product, not the shop.

    When the price under a product was unreadable, the product itself falls
    inside the header region. A shop name never reappears as a purchase line.
    """
    text = _normalised_name(lines[index].text)
    if text and text in {_normalised_name(name) for name in item_names}:
        return True
    if index + 1 >= len(lines):
        return False
    below = lines[index + 1].text
    span = _price_span(below)
    # A name printed directly above a bare price is a purchase, not a shop.
    return span is not None and not _product_name_ok(below[: span[0]])


def _join_store_name(lines: list[OcrLine], indices: list[int], index: int) -> str:
    """A shop name the reader split in two ("WHOLE" on one line, "FOODS" below).

    A shop's name is printed at the top of the receipt, so only fragments in the
    first few lines are joined.
    """
    text = lines[index].text.strip()
    if len(text.split()) != 1 or len(text) < 3 or index not in indices:
        return text
    position = indices.index(index)
    if position > 3:
        return text
    height = _line_height(lines[index])
    words = [text]
    for step in (-1, 1):
        neighbour = position + step
        if not 0 <= neighbour < len(indices):
            continue
        line = lines[indices[neighbour]]
        other = line.text.strip()
        if len(other.split()) != 1 or not re.fullmatch(r"[A-Za-z&'.-]{3,}", other):
            continue
        if abs(_line_height(line) - height) > 6:
            continue
        if step < 0:
            words.insert(0, other)
        else:
            words.append(other)
    return " ".join(words)


def _find_store(
    lines: list[OcrLine], indices: list[int], item_names: set[str] | None = None
) -> str | None:
    """The shop name from the header, chosen by print size, not by order.

    An address line ("1550 N KINGSBURY ST") is full of letters too; the shop's
    own name is usually printed larger than anything around it.
    """
    item_names = item_names or set()
    candidates = []
    header = indices[:12] if indices else list(range(min(12, len(lines))))
    for order, index in enumerate(header):
        line = lines[index]
        if _is_item_name(lines, index, item_names):
            continue
        if _store_like(line.text):
            candidates.append((_line_height(line), -order, line.text.strip(), index))
    if candidates:
        best = max(candidates)
        return _join_store_name(lines, header, best[3])
    for index, line in enumerate(lines[:8]):
        if _is_item_name(lines, index, item_names):
            continue
        if _store_like(line.text):
            return _join_store_name(lines, list(range(min(12, len(lines)))), index)
    return None


_MONEY_WORDS = {
    "total": ("total", "balance", "payable", "amount"),
    "subtotal": ("subtotal", "merchandise", "sub"),
    "tax": ("tax", "taxable", "vat", "gst"),
    "tender": ("payment", "tendered", "visa", "mastercard", "card"),
}


def _resembles(text: str, words: tuple[str, ...], threshold: float = 0.8) -> bool:
    """A word a tired print or a soft photo turned into a near-miss.

    "TOTRL 9.99" is still the total: one damaged letter must not turn a money
    row into a product just because it kept its price.
    """
    for token in re.findall(r"[a-z]{4,}", text.lower()):
        for word in words:
            if abs(len(token) - len(word)) <= 2 and SequenceMatcher(
                None, token, word
            ).ratio() >= threshold:
                return True
    return False


def classify_line(text: str) -> str:
    """Give a printed line a role.

    The role comes from what the line says, never from the fact that it holds a
    number: a total, a tax row and a card payment all carry money, and none of
    them is a product.
    """
    lowered = text.lower()
    if _TAX_SUMMARY.search(lowered):
        return "tax_summary"
    if _SUBTOTAL.search(lowered):
        return "subtotal"
    if _TAX_RESTATE.search(lowered):
        return "tax_total"
    if _TAX.search(lowered):
        return "tax"
    if _DISCOUNT.search(lowered):
        return "discount"
    if _GRAND_TOTAL.search(lowered):
        return "total"
    for role, words in _MONEY_WORDS.items():
        if _resembles(text, words):
            return role
    if _PROMO_DETAIL.match(lowered):
        return "promo"
    if _COUNT_LINE.search(lowered) and _price_span(text) is None:
        return "count"
    if _TENDER.search(lowered):
        return "tender"
    span = _price_span(text)
    if span is not None and _product_name_ok(text[: span[0]]):
        return "item"
    if _META_LINE.search(lowered) or _looks_like_metadata(text):
        return "meta"
    # A row of money with no name is a table row (a tax breakdown, a rate
    # table), not a purchase.
    values = _money_values(text)
    if len(values) >= 2 and (re.search(r"\d[.,]\d{2}\b", text) or "%" in text):
        return "tax_summary"
    return "text"


def segment_lines(lines: list[OcrLine]) -> dict:
    """Split a receipt into header, itemised lines and the money summary.

    The address, the store number and the telephone digits all end in numbers.
    Only the lines between the first real product and the first subtotal, total
    or tax breakdown are read as purchases; everything after that is the bill's
    arithmetic and its payment.
    """
    roles = [classify_line(line.text) for line in lines]
    items_start = next((index for index, role in enumerate(roles) if role == "item"), None)
    if items_start is None:
        # A till that prints the name and the price on separate lines has no
        # single line that reads as both; the pair is still a purchase.
        items_start = next(
            (
                index for index, line in enumerate(lines[:-1])
                if roles[index] == "text" and _name_only_ok(line.text)
                and roles[index + 1] == "text"
                and _price_span(lines[index + 1].text) is not None
                and not _product_name_ok(
                    lines[index + 1].text[: _price_span(lines[index + 1].text)[0]]
                )
            ),
            None,
        )
        if items_start is not None:
            # The product list begins with the first name of the run, not the
            # last one whose price happened to survive.
            while (
                items_start > 0
                and roles[items_start - 1] == "text"
                and _name_only_ok(lines[items_start - 1].text)
            ):
                items_start -= 1
    if items_start is None:
        summary_start = next(
            (index for index, role in enumerate(roles) if role in _SUMMARY_ROLES),
            len(lines),
        )
        return {
            "header": list(range(0, summary_start)),
            "items": [],
            "summary": list(range(summary_start, len(lines))),
            "items_start": summary_start,
            "summary_start": summary_start,
        }
    summary_start = next(
        (index for index in range(items_start + 1, len(lines))
         if roles[index] in _FINANCIAL_ANCHORS),
        None,
    )
    if summary_start is None:
        # No subtotal or total printed: a plain "TAX" or payment line still
        # closes the purchase list if one appears after it.
        summary_start = next(
            (index for index in range(items_start + 1, len(lines))
             if roles[index] in _SUMMARY_ROLES),
            len(lines),
        )
    return {
        "header": list(range(0, items_start)),
        "items": list(range(items_start, summary_start)),
        "summary": list(range(summary_start, len(lines))),
        "items_start": items_start,
        "summary_start": summary_start,
    }


# --------------------------------------------------------------------------- #
# Product lines
# --------------------------------------------------------------------------- #

def _name_only_ok(text: str) -> bool:
    """A line that looks like (part of) a product name and nothing else."""
    stripped = text.strip()
    if not (2 <= len(stripped) <= 48):
        return False
    if _looks_like_metadata(stripped) or _DATE_LIKE.search(stripped):
        return False
    if re.search(r"[₹$%]", stripped):
        return False
    letters = sum(character.isalpha() for character in stripped)
    visible = sum(not character.isspace() for character in stripped)
    return visible > 0 and letters >= 2 and letters / visible >= 0.6


def _continuation_ok(name: str, line: OcrLine, item: dict) -> bool:
    """A wrapped description belongs to the item printed just above it."""
    if not name or len(name) > 40:
        return False
    if classify_line(name) != "text":
        return False  # "TAX SUMMARY", "TOTAL" and friends are not names
    if _name_only_ok(name):
        return True
    # A wrapped pack size ("500 ML") has barely any letters, but it still
    # describes the item printed above it.
    return bool(_PACK.fullmatch(name)) or bool(_GLUED_PACK.fullmatch(name))


def _strip_item_code(name: str) -> str:
    """Drop the till's own item code from in front of a description."""
    cleaned = _ITEM_CODE.sub("", name)
    cleaned = cleaned.replace("=", " ")
    return re.sub(r"\s+", " ", cleaned).strip(" .-*:|,\t=")


def _make_item(
    raw_name: str, amount: float, line: OcrLine, start: int, end: int,
    source: str | None = None,
) -> dict | None:
    """Build one product row, or refuse if the line is not really a product."""
    if amount is None or amount <= 0 or amount > 1_000_000:
        return None

    letters = sum(character.isalpha() for character in raw_name)
    if letters < 2 or not _product_name_ok(raw_name):
        return None
    if _META_LINE.search(raw_name) or _DATE_LIKE.search(raw_name):
        return None
    if re.search(r"\d{6,}", raw_name) and letters < 8:
        return None  # a barcode with nothing else on the line

    quantity, raw_name = parse_quantity(raw_name)
    unit_price = None
    match = _UNIT_PRICE.search(raw_name)
    if match:
        quantity = float(match.group(1)) or 1.0
        unit_price = to_float(match.group(2))
        raw_name = raw_name[: match.start()].strip()

    name = _space_pack(clean_name(_strip_item_code(raw_name)))
    if len(name) < 2 or sum(character.isalpha() for character in name) < 2:
        return None
    if quantity <= 0:
        quantity = 1.0

    package_size, package_unit = parse_pack(name)
    line_unit = unit_price if unit_price is not None else round(amount / quantity, 2)
    name_confidence = _confidence_between(line, 0, start)
    price_confidence = _confidence_between(line, start, end)
    if re.search(r"[\u20b9$\u20ac\u00a3]?\b\d{1,5}[.,]\d{2}\b", name):
        # A second amount inside a description means two printed rows were read
        # as one: the name is a guess even if every letter was clear.
        name_confidence = min(54.0, name_confidence if name_confidence is not None else 54.0)
    printed = line.text if source is None else f"{source} {line.text}"
    return {
        "ocr_product_name": name,
        "ocr_total_price": round(amount, 2),
        "quantity": quantity,
        "unit_price": line_unit,
        "package_size": package_size,
        "package_unit": package_unit,
        "category": guess_category(name),
        "ocr_line_text": printed,
        "ocr_confidence": line.confidence,
        "ocr_name_confidence": name_confidence,
        "ocr_price_confidence": price_confidence,
        "needs_review": (
            (price_confidence is not None and price_confidence < 55)
            or (name_confidence is not None and name_confidence < 55)
        ),
    }


_WRAP_CONNECTORS = {"with", "and", "&", "of", "in", "the", "plus", "free", "or"}


def _wraps_onto(item: dict, extra: str) -> bool:
    """A description continuing onto the next line, or a second product?

    A wrap is a word or two and often starts with a connector ("WITH JALAPENO
    HUMMUS"). A new product has a capitalised name of its own; gluing it onto
    the row above silently loses a purchase.
    """
    words = extra.split()
    if len(words) <= 1:
        return True
    first = words[0].strip(",.").lower()
    if not words[0][:1].isupper() or first in _WRAP_CONNECTORS:
        return True
    return len(item.get("ocr_product_name", "").split()) <= 1


def _extend_name(item: dict, extra: str) -> None:
    name = _space_pack(clean_name(f"{item['ocr_product_name']} {extra}"))
    if len(name) <= len(item["ocr_product_name"]):
        return
    item["ocr_product_name"] = name
    item["ocr_line_text"] = f"{item['ocr_line_text']} {extra}"
    item["category"] = guess_category(name)
    size, unit = parse_pack(name)
    if size is not None:
        item["package_size"], item["package_unit"] = size, unit
    # Two printed lines were joined by a guess, so the row is no longer a plain
    # reading: mark it and keep it out of "High" confidence.
    confidence = item.get("ocr_name_confidence")
    item["ocr_name_confidence"] = min(54.0, confidence if confidence is not None else 54.0)
    item["needs_review"] = True


def _block_pairs(
    lines: list[OcrLine], indices: list[int], price_only: set[int]
) -> tuple[dict[int, int], set[int]]:
    """Pair a block of names with an equally long block of prices below it.

    A tilted photo or a narrow column makes Tesseract print every name first
    and every price afterwards. Pairing the equal-length runs in order keeps
    the receipt's own sequence; pairing each price with whatever name happens
    to precede it gives the first item its neighbour's price.
    """
    pairs: dict[int, int] = {}
    consumed: set[int] = set()
    position = 0
    while position < len(indices):
        start = position
        while position < len(indices):
            index = indices[position]
            if index in price_only or classify_line(lines[index].text) != "text":
                break
            if not _name_only_ok(lines[index].text):
                break
            position += 1
        names = indices[start:position]
        price_start = position
        while position < len(indices) and indices[position] in price_only:
            position += 1
        prices = indices[price_start:position]
        if names and len(names) == len(prices):
            for name_index, price_index in zip(names, prices):
                pairs[price_index] = name_index
                consumed.add(name_index)
        elif position == start:
            position += 1
    return pairs, consumed


def _parse_items(
    lines: list[OcrLine], indices: list[int] | None = None
) -> tuple[list[dict], list[dict]]:
    """Read purchases from the itemised part of the receipt only.

    Three shapes are supported, because tills print all three: name and price on
    one line, the name wrapped onto the next line, and the price printed on the
    line below the name. A fragment with no price of its own is never saved as a
    product, and a line with money but no legible name is reported, not guessed.
    """
    if indices is None:
        indices = list(range(len(lines)))
    items: list[dict] = []
    unreadable: list[dict] = []
    pending: dict | None = None
    last_index: int | None = None

    # Lines that hold a price and nothing else belong to the name above them.
    price_only: set[int] = set()
    for candidate in indices:
        if classify_line(lines[candidate].text) == "promo":
            continue  # "1 @ 2 for $6.00" is not a price column
        candidate_span = _price_span(lines[candidate].text)
        if candidate_span is not None and not _product_name_ok(
            lines[candidate].text[: candidate_span[0]]
        ):
            price_only.add(candidate)

    # When the description column and the price column were read as two
    # separate blocks, order is the only thing left to pair them by.
    paired, consumed_names = _block_pairs(lines, indices, price_only)

    for index in indices:
        line = lines[index]
        text = line.text
        role = classify_line(text)
        span = _price_span(text)

        if role in {"discount", "promo", "subtotal"}:
            pending = None
            continue  # a coupon, an offer or the till's own net sales line
        if role != "item" and span is None and role != "text":
            pending = None
            continue

        if span is None:
            if index in consumed_names:
                pending = None
                continue
            name = clean_name(text)
            if (
                last_index == index - 1
                and items
                and (index + 1) not in price_only
                and _continuation_ok(name, line, items[-1])
                and _wraps_onto(items[-1], name)
            ):
                _extend_name(items[-1], name)
            elif _name_only_ok(text):
                pending = {"name": name, "line": line, "index": index}
            else:
                pending = None
            continue

        start, end, amount = span
        raw_name = text[:start]
        item = None
        if index in paired:
            name_line = lines[paired[index]]
            item = _make_item(
                name_line.text, amount, line, start, end, source=name_line.text
            )
            if item is not None:
                item["ocr_name_confidence"] = _confidence_between(
                    name_line, 0, len(name_line.text)
                )
        elif _product_name_ok(raw_name) and role == "item":
            item = _make_item(raw_name, amount, line, start, end)
        elif pending is not None and index == pending["index"] + 1:
            # The name was printed on the line above and the price below it.
            item = _make_item(
                f"{pending['name']} {raw_name}", amount, line, start, end,
                source=pending["line"].text,
            )
            pending = None
        elif _name_only_ok(raw_name) or role == "tax_summary":
            item = None
        else:
            unreadable.append({
                "line": text,
                "confidence": line.confidence,
                "reason": "money on the line but no product name could be read",
            })

        if item is not None:
            items.append(item)
            last_index = index
    return items, unreadable


def _confidence_between(line: OcrLine, start: int, end: int) -> float | None:
    """Mean word confidence over a character span of the line."""
    if not line.words:
        return line.confidence
    offset = 0
    scores = []
    for word in line.words:
        text, confidence = word[0], word[1]
        word_start, word_end = offset, offset + len(text)
        if word_end > start and word_start < end and confidence > 0:
            scores.append(confidence)
        offset = word_end + 1
    if scores:
        return round(sum(scores) / len(scores), 1)
    return line.confidence


# --------------------------------------------------------------------------- #
# The bill: subtotal, tax, discount, total
# --------------------------------------------------------------------------- #

def _choose_total(
    lines: list[OcrLine], subtotal: float | None, tax: float, discount: float,
    items_total: float,
) -> tuple[float | None, str | None, str]:
    """Pick the final payable amount and say how reliable that pick is.

    Only lines already classified as a total are candidates, so a tax line or a
    card payment can never win. Among real total lines the strongest keyword
    wins, then the arithmetic cross-check, then the lowest printed line.
    """
    candidates = []
    for index, line in enumerate(lines):
        if classify_line(line.text) != "total":
            continue
        values = [value for value in _money_values(line.text) if value > 0]
        if not values:
            below = _bare_amount_below(lines, index)
            if below is None or below <= 0:
                continue
            values = [below]
        value = max(values)
        lowered = line.text.lower()
        score = 0
        if _STRONG_TOTAL.search(lowered):
            score += 4
        if re.match(r"\s*total\b", lowered):
            score += 2
        expectations = []
        if subtotal is not None:
            expectations.append(round(float(subtotal) - discount + tax, 2))
            if discount:
                # Some tills print the subtotal after the discounts.
                expectations.append(round(float(subtotal) + tax, 2))
        elif items_total:
            expectations.append(round(items_total - discount + tax, 2))
        matched = any(
            abs(value - expected) <= max(0.05, round(abs(expected) * 0.005, 2))
            for expected in expectations
        )
        # A total a little off its lines is still this bill's total: a line may
        # be missing, or a subtotal misread. It is reported, and the arithmetic
        # check asks about it. A total more than twice its own lines is not off
        # by a line - it is another number wearing the word "total" (a store
        # number, a card fragment, a line out of the blurred header).
        stranger = False
        if matched:
            score += 3
        elif expectations:
            low, high = min(expectations), max(expectations)
            if value + 0.01 < low * 0.98:
                score -= 4
            if value - 0.01 > high * 2 + 1:
                stranger = True
        candidates.append((score, index, value, line.text, stranger))

    usable = [candidate for candidate in candidates if not candidate[4]]
    if not usable:
        return None, None, "none"

    best = max(usable, key=lambda candidate: (candidate[0], candidate[1]))
    score, _, value, text, _ = best
    if score >= 5:
        strength = "explicit"
    elif score >= 2:
        strength = "likely"
    else:
        strength = "weak"
    return value, text, strength


def _bare_amount_below(lines: list[OcrLine], index: int) -> float | None:
    """The amount a till printed on the line under its label.

    A soft photo often splits "SUBTOTAL 9.99" into "SUBTOTAL" and "9.99".
    The amount belongs to the label directly above it, and to nothing else.
    """
    if index + 1 >= len(lines):
        return None
    below = lines[index + 1].text
    span = _price_span(below)
    if span is None or _product_name_ok(below[: span[0]]):
        return None
    return span[2]


def _financial_lines(lines: list[OcrLine], items_total: float) -> dict:
    """Read the bill's arithmetic: subtotal, tax, discount and final total.

    A tax breakdown restates what the tax lines already said, and a discount
    total restates the individual coupons, so neither is added twice.
    """
    subtotal = None
    subtotal_text = None
    tax_components: list[float] = []
    tax_stated: list[float] = []
    tax_texts: list[str] = []
    discount_stated: list[float] = []
    discount_components: list[float] = []
    discount_texts: list[str] = []
    payment_total = None
    tax_summary_seen = False

    for index, line in enumerate(lines):
        text = line.text
        role = classify_line(text)
        values = [value for value in _money_values(text) if value > 0]
        if not values and role in {"subtotal", "tax", "tax_total", "discount", "tender"}:
            below = _bare_amount_below(lines, index)
            if below is not None:
                values = [below]
        if role == "subtotal":
            if values:
                subtotal = max(values)
                subtotal_text = text
        elif role in {"tax", "tax_total"}:
            if not values:
                continue
            value = max(values)
            tax_texts.append(text)
            if role == "tax_total":
                tax_stated.append(value)
            else:
                tax_components.append(value)
        elif role == "tax_summary":
            tax_summary_seen = True
        elif role == "discount":
            span = amount_span(text)
            if span is not None:
                value, negative = abs(span[2]), _is_negative(text, span[0])
            elif values:
                value, negative = abs(values[-1]), False
            else:
                continue
            # A printed "Total Savings: 0.00" is a real reading of the paper.
            # Dropping it made the form claim the discount was not on the photo.
            discount_texts.append(text)
            if negative:
                discount_components.append(value)
            else:
                discount_stated.append(value)
        elif role == "tender":
            if values:
                payment_total = payment_total or max(values)

    if tax_stated:
        tax = max(tax_stated)
    elif tax_components:
        tax = round(sum(tax_components), 2)
    else:
        tax = None
    if discount_stated:
        discount = max(discount_stated)
    elif discount_components:
        discount = round(sum(discount_components), 2)
    else:
        discount = None

    total, total_text, strength = _choose_total(
        lines, subtotal, tax or 0.0, discount or 0.0, items_total
    )

    # A figure that cannot belong to this bill is not a reading: a lost decimal
    # point turns 9.99 into 999, and a tax larger than the total is not tax.
    # Drop it so the field is reported as unreadable instead of saved wrong.
    if total is not None:
        ceiling = max(float(total), float(items_total or 0.0))
        if subtotal is not None and float(subtotal) > ceiling * 2 + 1:
            subtotal, subtotal_text = None, None
        if tax is not None and float(tax) > float(total) + 0.05:
            tax = None
        if discount is not None and float(discount) > float(total) + 0.05:
            discount = None
    return {
        "subtotal": round(subtotal, 2) if subtotal is not None else None,
        "subtotal_text": subtotal_text,
        "tax_total": round(tax, 2) if tax is not None else None,
        "tax_texts": tax_texts,
        "discount_total": round(discount, 2) if discount is not None else None,
        "discount_texts": discount_texts,
        "receipt_total": round(total, 2) if total is not None else None,
        "total_text": total_text,
        "total_strength": strength,
        "payment_total": round(payment_total, 2) if payment_total is not None else None,
        "tax_summary_seen": tax_summary_seen,
    }


def _sections(
    lines: list[OcrLine], parsed: dict, meta: dict | None
) -> tuple[dict, list[str], list[str]]:
    """Which parts of a receipt are readable, unclear, or simply not in frame.

    ``absent`` means the photo does not contain that part; ``unreadable`` means
    something is there but could not be read. The two are never conflated.
    """
    texts = [line.text for line in lines]
    crop = (meta or {}).get("crop", {}) or {}
    sections: dict[str, dict] = {}

    def record(name: str, found: bool, keyword_seen: bool, crop_side: str | None,
               absent_detail: str, unclear_detail: str) -> None:
        if found:
            sections[name] = {"status": "ok", "detail": ""}
        elif keyword_seen:
            sections[name] = {"status": "unreadable", "detail": unclear_detail}
        else:
            detail = absent_detail
            if crop_side and crop.get(crop_side):
                detail = f"{absent_detail}; that edge of the receipt is outside the frame"
            sections[name] = {"status": "absent", "detail": detail}

    header_texts = [lines[index].text for index in segment_lines(lines)["header"]]
    record(
        "store", bool(parsed.get("store_name")),
        any(_store_like(text) for text in header_texts), "top",
        "no shop name was printed in view", "text at the top could not be read as a shop name",
    )
    record(
        "date", parsed.get("purchase_date") is not None,
        any(_DATE_LIKE.search(text) or "date" in text.lower() for text in texts), "top",
        "no purchase date was printed in view", "a date is printed but could not be read",
    )
    record(
        "items", bool(parsed.get("items")),
        bool(parsed.get("unreadable_lines")) or any(_money_values(text) for text in texts),
        None,
        "no product lines were found", "money lines were found but no product name was legible",
    )
    record(
        "subtotal", parsed.get("subtotal") is not None,
        any(_SUBTOTAL.search(text) for text in texts), "bottom",
        "no subtotal line in view", "a subtotal is printed but no amount could be read",
    )
    record(
        "tax", parsed.get("tax_total") is not None,
        any(_TAX.search(text) for text in texts), "bottom",
        "no tax line in view", "a tax line is printed but no amount could be read",
    )
    record(
        "total", parsed.get("receipt_total") is not None,
        any(_GRAND_TOTAL.search(text) for text in texts), "bottom",
        "no total line in view", "a total is printed but no amount could be read",
    )

    payment_texts = [text for text in texts if classify_line(text) == "tender"]
    record(
        "payment", bool(payment_texts), bool(payment_texts) or any(_TENDER.search(text) for text in texts),
        "bottom", "no payment line in view", "a payment is printed but could not be read",
    )
    summary_texts = [text for text in texts if classify_line(text) == "tax_summary"]
    record(
        "tax summary", bool(summary_texts),
        any(_TAX_SUMMARY.search(text) for text in texts),
        "bottom", "no tax breakdown in view", "a tax breakdown is printed but could not be read",
    )

    critical = ("store", "date", "items", "total")
    missing = [name for name in critical if sections[name]["status"] == "absent"]
    unclear = [name for name, state in sections.items() if state["status"] == "unreadable"]
    return sections, missing, unclear


def _validate(parsed: dict) -> dict:
    """Check the money against itself. Nothing here changes a value."""
    checks: list[dict] = []
    items_total = float(parsed["items_total"])
    subtotal = parsed.get("subtotal")
    tax = float(parsed.get("tax_total") or 0.0)
    discount = float(parsed.get("discount_total") or 0.0)
    total = parsed.get("receipt_total")

    def add(identifier: str, status: str, detail: str) -> None:
        checks.append({"id": identifier, "status": status, "detail": detail})

    if total is None:
        add("total_found", "fail", "no final total could be read from the receipt")
    else:
        add("total_found", "ok", f"final total read as {total:.2f}")

    if subtotal is not None:
        tolerance = max(0.05, round(float(subtotal) * 0.01, 2))
        before_discounts = round(items_total - float(subtotal), 2)
        after_discounts = round(items_total - discount - float(subtotal), 2)
        if abs(before_discounts) <= tolerance:
            add("items_vs_subtotal", "ok",
                f"items add up to the printed subtotal ({items_total:.2f})")
        elif discount and abs(after_discounts) <= tolerance:
            # Some tills print the subtotal after the coupons, not before them.
            add("items_vs_subtotal", "ok",
                f"items {items_total:.2f} less discounts {discount:.2f} "
                f"equal the printed subtotal {float(subtotal):.2f}")
        else:
            add("items_vs_subtotal", "warn",
                f"items add up to {items_total:.2f} but the printed subtotal is "
                f"{float(subtotal):.2f} ({before_discounts:+.2f}) — a line may be missing "
                "or unread")
    elif items_total:
        # Plenty of tills print only a total. The lines are still checked
        # against that total below, so this is not a warning in itself.
        add("items_vs_subtotal", "ok", "no subtotal printed; the total is checked against the lines")

    if total is not None:
        # A subtotal can be printed before or after the coupons; both are
        # accepted, because both are printed by real tills.
        guesses = []
        if subtotal is not None:
            guesses.append((
                float(subtotal) - discount + tax,
                f"subtotal {float(subtotal):.2f} + tax {tax:.2f} − discount {discount:.2f}",
            ))
            if discount:
                guesses.append((
                    float(subtotal) + tax,
                    f"subtotal {float(subtotal):.2f} + tax {tax:.2f} "
                    "(subtotal already net of discounts)",
                ))
        else:
            guesses.append((
                items_total - discount + tax,
                f"items {items_total:.2f} − discount {discount:.2f} + tax {tax:.2f}",
            ))
        tolerance = max(0.05, round(abs(float(total)) * 0.01, 2))
        matched = next(
            (guess for guess in guesses if abs(float(total) - guess[0]) <= tolerance),
            None,
        )
        if matched is not None:
            add("total_arithmetic", "ok",
                f"{matched[1]} = the printed total {float(total):.2f}")
        else:
            expected, description = guesses[0]
            add("total_arithmetic", "warn",
                f"total {float(total):.2f} does not equal {description} "
                f"({round(float(total) - expected, 2):+.2f})")

    prices = [item["ocr_total_price"] for item in parsed.get("items", [])]
    if not prices:
        add("items_found", "fail", "no product line with a price could be read")
    elif any(price <= 0 for price in prices):
        add("items_found", "warn", "at least one line has no usable price")
    else:
        add("items_found", "ok", f"{len(prices)} product lines with prices")

    seen: dict[tuple[str, float], int] = {}
    for item in parsed.get("items", []):
        key = (item["ocr_product_name"].lower(), item["ocr_total_price"])
        seen[key] = seen.get(key, 0) + 1
    repeated = [name for (name, _), count in seen.items() if count > 1]
    if repeated:
        add("duplicates", "warn",
            "the same line appears twice (" + ", ".join(sorted(repeated)[:3]) +
            ") — if two photos overlap, remove one")

    gap = parsed.get("line_item_gap")
    if gap is not None and total is not None and abs(gap) > max(0.05, round(abs(float(total)) * 0.01, 2)):
        add("lines_add_up", "warn",
            f"items, discount and tax do not reach the total; {gap:+.2f} is unaccounted for")
    elif gap is not None and total is not None:
        add("lines_add_up", "ok", "items, discount and tax reconcile with the total")

    failing = [check for check in checks if check["status"] == "fail"]
    warning = [check for check in checks if check["status"] == "warn"]
    return {
        "checks": checks,
        "ok": not failing and not warning,
        "flags": [check["detail"] for check in checks if check["status"] != "ok"],
        "needs_confirmation": bool(failing) or any(
            check["id"] in {"items_vs_subtotal", "total_arithmetic"} and check["status"] == "warn"
            for check in checks
        ),
    }


def _level(score: float | None, high: float = 82.0, medium: float = 55.0) -> str:
    if score is None:
        return "low"
    if score >= high:
        return "high"
    if score >= medium:
        return "medium"
    return "low"


def _confidence(parsed: dict) -> dict:
    """Separate readings for names, prices, the total and the whole photo.

    Levels, not a percentage: an average OCR score says nothing about whether
    a particular price is right.
    """
    items = parsed.get("items", [])
    name_scores = [item["ocr_name_confidence"] for item in items
                   if item.get("ocr_name_confidence") is not None]
    price_scores = [item["ocr_price_confidence"] for item in items
                    if item.get("ocr_price_confidence") is not None]

    name_average = sum(name_scores) / len(name_scores) if name_scores else None
    price_average = sum(price_scores) / len(price_scores) if price_scores else None
    if not items:
        name = {"level": "low", "reason": "no product name was read"}
        price = {"level": "low", "reason": "no line price was read"}
    elif name_average is None:
        name = {"level": "unmeasured", "reason": "plain text input, no OCR confidence available"}
        price = {"level": "unmeasured", "reason": "plain text input, no OCR confidence available"}
    else:
        doubtful_names = sum(1 for score in name_scores if score < 82)
        name = {
            "level": _level(name_average),
            "reason": (
                f"{len(name_scores) - doubtful_names} of {len(name_scores)} product names "
                "were read without doubt"
                + (f"; {doubtful_names} read with less certainty" if doubtful_names else "")
            ),
        }
        doubtful_prices = sum(1 for score in price_scores if score < 82)
        price = {
            "level": _level(price_average),
            "reason": (
                f"{len(price_scores) - doubtful_prices} of {len(price_scores)} prices were "
                "read without doubt"
                + (f"; {doubtful_prices} read with less certainty" if doubtful_prices else "")
            ),
        }

    strength = parsed.get("total_strength", "none")
    total_value = parsed.get("receipt_total")
    arithmetic_ok = next(
        (check["status"] == "ok" for check in parsed["validation"]["checks"]
         if check["id"] == "total_arithmetic"), False,
    )
    if total_value is None:
        total = {"level": "low", "reason": "the final total was not read anywhere on the receipt"}
    elif strength == "explicit" and arithmetic_ok:
        total = {"level": "high", "reason": "an explicit total line, and the arithmetic agrees"}
    elif strength == "explicit":
        total = {"level": "medium", "reason": "an explicit total line, but the arithmetic does not reconcile"}
    elif strength == "likely":
        total = {"level": "medium", "reason": "a total line was read, without an explicit 'grand total'"}
    else:
        total = {"level": "low", "reason": "the total was inferred from a weak total line"}

    low_rows = sum(1 for item in items if item.get("needs_review"))
    if total["level"] == "low" or not items:
        overall_level = "low"
        overall_reason = "critical fields are missing"
    elif total["level"] == "high" and not low_rows and parsed["validation"]["ok"]:
        overall_level = "high"
        overall_reason = "every line was read clearly and the money reconciles"
    elif low_rows:
        overall_level = "medium"
        overall_reason = f"{low_rows} line(s) need a look before saving"
    elif not parsed["validation"]["ok"]:
        overall_level = "medium"
        overall_reason = "the totals could not be fully reconciled"
    else:
        overall_level = "medium"
        overall_reason = "a usable read, but not every field is beyond doubt"

    overall = {"level": overall_level, "reason": overall_reason}
    return {"name": name, "price": price, "total": total, "overall": overall}


_CURRENCY_MARKS = {"$": "USD", "\u20b9": "INR", "\u20ac": "EUR", "\u00a3": "GBP", "\u00a5": "JPY"}


def detect_currency(texts: list[str]) -> str | None:
    """The currency a receipt is printed in, from its own price marks.

    The app shows money in the currency on the user's profile; a receipt from
    abroad should at least say so rather than being read as if it were local.
    """
    counts = {code: 0 for code in _CURRENCY_MARKS.values()}
    for text in texts:
        for mark, code in _CURRENCY_MARKS.items():
            counts[code] += text.count(mark)
    code, seen = max(counts.items(), key=lambda pair: pair[1])
    return code if seen else None


def parse_receipt_lines(lines: list[OcrLine], meta: dict | None = None) -> dict:
    """Parse structured fields out of OCR lines.

    Every field is optional. Missing values stay ``None`` and are reported in
    ``sections`` / ``missing`` so the UI can ask for another photo instead of
    guessing.
    """
    clean_lines = [line for line in lines if line.text.strip()]
    texts = [line.text for line in clean_lines]
    regions = segment_lines(clean_lines)

    # The shop and the date are printed in the header, above the purchases.
    header_texts = [clean_lines[index].text for index in regions["header"]]
    purchase_date = None
    for text in header_texts + texts[:25]:
        found = parse_date(text)
        if found:
            purchase_date = found
            break

    items, unreadable_lines = _parse_items(clean_lines, regions["items"])
    store_name = _find_store(
        clean_lines, regions["header"], {item["ocr_product_name"] for item in items}
    )
    items_total = round(sum(item["ocr_total_price"] for item in items), 2)
    financials = _financial_lines(clean_lines, items_total)
    discount_total = financials["discount_total"]
    tax_total = financials["tax_total"]
    receipt_total = financials["receipt_total"]

    confidence_values = [
        item["ocr_confidence"] for item in items if item["ocr_confidence"] is not None
    ]
    parsed = {
        "purchase_date": purchase_date,
        "receipt_total": receipt_total,
        "total_text": financials["total_text"],
        "total_strength": financials["total_strength"],
        "subtotal": financials["subtotal"],
        "subtotal_text": financials["subtotal_text"],
        "tax_total": tax_total,
        "tax_texts": financials["tax_texts"],
        "store_name": store_name,
        "items": items,
        "items_total": items_total,
        "discount_total": discount_total,
        "line_item_gap": (
            round(receipt_total - (items_total - (discount_total or 0.0) + (tax_total or 0.0)), 2)
            if receipt_total is not None else None
        ),
        "ocr_confidence": (
            round(sum(confidence_values) / len(confidence_values), 1)
            if confidence_values else None
        ),
        "unreadable_lines": unreadable_lines,
        "layout": {
            "header_lines": len(regions["header"]),
            "item_lines": len(regions["items"]),
            "summary_lines": len(regions["summary"]),
        },
        "line_roles": [
            {"text": line.text, "role": classify_line(line.text)}
            for line in clean_lines
        ],
        "raw_text": "\n".join(texts),
        "currency": detect_currency(texts),
        "photo_notes": list((meta or {}).get("notes", [])),
        "crop": dict((meta or {}).get("crop", {})),
    }
    sections, missing, unclear = _sections(clean_lines, parsed, meta)
    parsed["sections"] = sections
    parsed["missing"] = missing
    parsed["unclear"] = unclear
    parsed["validation"] = _validate(parsed)
    parsed["confidence"] = _confidence(parsed)

    # Which heading on the review form deserves a second look. Missing or
    # unreconciled fields are listed by name so the UI can mark them.
    review_fields: list[str] = []
    for check in parsed["validation"]["checks"]:
        if check["status"] == "ok":
            continue
        if check["id"] in {"items_vs_subtotal"}:
            review_fields.extend(["items", "subtotal"])
        elif check["id"] in {"total_arithmetic", "total_found", "lines_add_up"}:
            review_fields.append("total")
        elif check["id"] == "duplicates":
            review_fields.append("items")
    for section in missing + unclear:
        if section in {"store", "date", "items", "subtotal", "tax", "total"}:
            review_fields.append(section)
    parsed["review_fields"] = sorted(set(review_fields))
    return parsed


def parse_receipt(raw_text: str) -> dict:
    """Parse plain OCR text (no confidence available)."""
    lines = [OcrLine(line, None) for line in raw_text.splitlines() if line.strip()]
    return parse_receipt_lines(lines)


# --------------------------------------------------------------------------- #
# Several photos of the same receipt
# --------------------------------------------------------------------------- #

def _normalised(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", text.lower())).strip()


def _line_key(line: OcrLine) -> tuple[str, float | None]:
    span = amount_span(line.text)
    return _normalised(line.text), round(span[2], 2) if span else None


def _tokens(text: str) -> set[str]:
    return {token for token in _normalised(text).split() if len(token) > 2}


def merge_ocr_lines(groups: list[list[OcrLine]]) -> list[OcrLine]:
    """Join overlapping photos of one receipt without repeating a line.

    A line already read from an earlier photo is dropped. When the same price
    is printed but the text differs slightly (two crops of one receipt), the
    longer name wins: a cropped photo often cuts characters off.
    """
    merged: list[OcrLine] = []
    seen: set[tuple[str, float | None]] = set()
    for group in groups:
        local: set[tuple[str, float | None]] = set()
        for line in group:
            key = _line_key(line)
            if key in seen:
                continue
            duplicate_index = None
            if key[1] is not None:
                for index, existing in enumerate(merged):
                    existing_key = _line_key(existing)
                    if existing_key[1] != key[1]:
                        continue
                    first, second = _tokens(existing.text), _tokens(line.text)
                    if first and second and len(first & second) / max(len(first), len(second)) >= 0.6:
                        duplicate_index = index
                        break
            if duplicate_index is not None:
                existing = merged[duplicate_index]
                if len(line.text) > len(existing.text):
                    merged[duplicate_index] = line
                continue
            local.add(key)
            merged.append(line)
        seen |= local
    return merged


def parse_receipt_images(
    files: list[tuple[str, bytes]], vision_reader=None
) -> dict:
    """Read one or more photos of the same receipt and parse the union.

    The on-device reader always runs: it is the fallback when a vision reader is
    configured but fails, and the cross-check when it succeeds. A vision reader
    is only passed in when the person opted in for this receipt.
    """
    if not files:
        return parse_receipt_lines([])

    documents = [ocr_document_from_bytes(name, blob) for name, blob in files]
    merged = merge_ocr_lines([document["lines"] for document in documents])

    notes: list[str] = []
    seen_notes: set[str] = set()
    crop = {"top": False, "bottom": False, "left": False, "right": False, "known": False}
    for document in documents:
        for note in document["meta"].get("notes", []):
            if note not in seen_notes:
                seen_notes.add(note)
                notes.append(note)
        for side, value in (document["meta"].get("crop") or {}).items():
            if side == "known":
                crop["known"] = crop["known"] or bool(value)
            else:
                crop[side] = crop[side] or bool(value)

    meta = {"notes": notes, "crop": crop, "sources": len(documents)}
    parsed = parse_receipt_lines(merged, meta=meta)
    parsed["sources"] = [
        {
            "name": document["name"],
            "lines": len(document["lines"]),
            "pages": document.get("pages", 1),
            "notes": document["meta"].get("notes", []),
        }
        for document in documents
    ]
    parsed["photo_notes"] = notes
    parsed["photo_count"] = len(documents)

    if vision_reader is not None:
        return _parse_with_vision(files, parsed, vision_reader)
    return parsed


def _parse_with_vision(files: list[tuple[str, bytes]], on_device: dict, reader) -> dict:
    """Prefer the vision reading, but never lose the on-device result."""
    if len(files) > 1:
        on_device.setdefault("photo_notes", []).append(
            "the AI reader reads one photo at a time; this receipt was read by the "
            "on-device reader from " f"{len(files)} photos"
        )
        return on_device
    name, blob = files[0]
    if name.lower().endswith(".pdf"):
        on_device.setdefault("photo_notes", []).append(
            "the AI reader takes a photo, not a PDF; this receipt was read on device"
        )
        return on_device

    try:
        reading = reader.read(blob)
    except Exception as exc:  # a reader must never take the app down
        reading = None
        on_device.setdefault("photo_notes", []).append(
            f"the AI reader failed ({exc.__class__.__name__}); read on device instead"
        )
        return on_device

    if reading is None or getattr(reading, "status", "") == "error":
        reason = getattr(reading, "error", None) or "no usable answer"
        on_device.setdefault("photo_notes", []).append(
            f"the AI reader could not read this photo ({reason}); read on device instead"
        )
        return on_device

    from modules.receipt_processing.vision_adapter import to_parsed

    parsed = to_parsed(reading, tesseract=on_device)
    parsed["photo_notes"] = (
        list(on_device.get("photo_notes") or []) + list(parsed["photo_notes"])
    )
    # Saved alongside the reading so a disagreement can be examined later.
    parsed["on_device_reading"] = {
        "store_name": on_device.get("store_name"),
        "items": [
            {"name": item.get("ocr_product_name"), "price": item.get("ocr_total_price")}
            for item in on_device.get("items") or []
        ],
        "subtotal": on_device.get("subtotal"),
        "tax_total": on_device.get("tax_total"),
        "discount_total": on_device.get("discount_total"),
        "receipt_total": on_device.get("receipt_total"),
        "validation_ok": (on_device.get("validation") or {}).get("ok"),
    }
    return parsed


# --------------------------------------------------------------------------- #
# Small helpers kept for callers
# --------------------------------------------------------------------------- #

def uncertain_items(parsed: dict, threshold: float = 65.0) -> list[dict]:
    """Item rows Tesseract was not confident about."""
    return [
        item for item in parsed.get("items", [])
        if item.get("ocr_confidence") is not None and item["ocr_confidence"] < threshold
    ]


def receipt_date_or_today(parsed: dict) -> date:
    return parsed.get("purchase_date") or date.today()


def same_day(value) -> date:  # pragma: no cover - tiny helper for callers
    if isinstance(value, datetime):
        return value.date()
    return value
