"""Shape a vision reading like the app's own parsed receipt.

The vision reader answers in its own schema; everything else in the app reads
the dict ``parse_receipt_lines`` produces. This module is the one place that
translates between them, so the review form does not need to know which reader
produced the numbers.

Nothing here repairs a value. A field the model did not read stays ``None``,
and a disagreement with the on-device reading only marks the row for review:
it never overwrites what the AI read.
"""
from __future__ import annotations

from datetime import date

from modules.receipt_processing.vision_reader import (
    VisionResult,
    read_receipt,
    to_app_fields,
)

MONEY_TOLERANCE = 0.02

# The reader names a check pass/fail/na; the app renders ok/warn/info.
CHECK_STATUS = {"pass": "ok", "fail": "warn", "na": "info"}


class ConfiguredReader:
    """The vision reader, with the owner's key and model already in place.

    It exists so the upload flow can hold a reader object with a ``read``
    method, whatever the reader's own call signature is.
    """

    name = "vision"

    def __init__(self, api_key: str, model: str, timeout: float = 30.0) -> None:
        self.api_key = api_key
        self.model = model
        self.timeout = timeout

    def read(self, image_bytes: bytes) -> VisionResult:
        return read_receipt(image_bytes, self.api_key, self.model,
                            timeout=self.timeout)


def reader_from_secrets(secrets) -> ConfiguredReader | None:
    """Build the configured reader, or None when the owner has not enabled it.

    The model name is configuration, never a constant in the code: which model
    a deployment may call is the owner's decision.
    """
    try:
        model = str(secrets.get("GEMINI_MODEL") or "").strip()
        api_key = str(secrets.get("GEMINI_API_KEY") or "").strip()
    except Exception:
        return None
    if not model or not api_key:
        return None
    return ConfiguredReader(api_key=api_key, model=model)


def reader_from_streamlit() -> ConfiguredReader | None:
    """``reader_from_secrets`` against the app's own secrets; safe without them."""
    try:
        import streamlit as st

        return reader_from_secrets(st.secrets)
    except Exception:
        return None


def is_configured() -> bool:
    return reader_from_streamlit() is not None


# --------------------------------------------------------------------------- #
# The one cross-check
# --------------------------------------------------------------------------- #

def _money(value) -> float | None:
    return None if value is None else round(float(value), 2)


def _close(left, right) -> bool:
    if left is None or right is None:
        return False
    return abs(float(left) - float(right)) <= MONEY_TOLERANCE


def _similar_name(left: str, right: str) -> float:
    from rapidfuzz.fuzz import ratio

    def flatten(value: str) -> str:
        return " ".join(
            "".join(character if character.isalnum() else " "
                    for character in (value or "").lower()).split()
        )

    a, b = flatten(left), flatten(right)
    if not a or not b:
        return 0.0
    return ratio(a, b) / 100.0


def price_disagreements(payload: dict, on_device: dict | None) -> list[tuple[int, str]]:
    """Rows whose price the on-device reader saw differently.

    Arithmetic cannot catch two prices swapped between two rows: the totals
    still add up. Comparing each AI row with the most similar on-device row can,
    but only when the on-device reading reconciles — a reading that does not add
    up (a misread price, a missed total) can be wrong about a price as easily as
    the model can, and flagging a truthful reading on its word would be worse
    than saying nothing.
    """
    if not on_device or not (on_device.get("validation") or {}).get("ok"):
        return []
    others = on_device.get("items") or []
    found: list[tuple[int, str]] = []
    for index, item in enumerate(payload.get("items") or []):
        name, price = item.get("name"), item.get("line_price")
        if not name or price is None or not others:
            continue
        best, best_score = None, 0.0
        for other in others:
            score = _similar_name(name, other.get("ocr_product_name") or "")
            if score > best_score:
                best, best_score = other, score
        seen = (best or {}).get("ocr_total_price")
        if best_score >= 0.70 and seen is not None and not _close(seen, price):
            found.append((
                index,
                f"{name}: AI read {price:.2f}, on-device read {float(seen):.2f}",
            ))
    return found


# --------------------------------------------------------------------------- #
# The app's shape
# --------------------------------------------------------------------------- #

def _sections(payload: dict) -> tuple[dict, list[str], list[str]]:
    """Which parts of the receipt the model could see."""
    def state(present: bool, detail_absent: str) -> dict:
        if present:
            return {"status": "ok", "detail": ""}
        return {"status": "absent", "detail": detail_absent}

    cropped = payload.get("receipt_cropped") or {}
    sections = {
        "store": state(bool(payload.get("store_name")),
                       "no shop name was visible" +
                       ("; the top of the receipt is cut off" if cropped.get("top") else "")),
        "date": state(bool(payload.get("date")),
                      "no date was legible" +
                      ("; the top of the receipt is cut off" if cropped.get("top") else "")),
        "items": state(bool(payload.get("items")), "no product lines were visible"),
        "subtotal": state(payload.get("subtotal") is not None, "no subtotal line was visible"),
        "tax": state(payload.get("tax_total") is not None, "no tax line was visible"),
        "total": state(payload.get("receipt_total") is not None,
                       "no total line was visible" +
                       ("; the bottom of the receipt is cut off"
                        if cropped.get("bottom") else "")),
        "payment": state((payload.get("payment") or {}).get("amount") is not None,
                         "no payment line was visible"),
        "tax summary": state(bool(payload.get("tax_breakdown")),
                             "no tax breakdown was visible"),
    }
    missing = [name for name in ("store", "date", "items", "total")
               if sections[name]["status"] == "absent"]
    return sections, missing, []


def to_parsed(result: VisionResult, tesseract: dict | None = None) -> dict:
    """Shape a vision reading like the app's own parsed receipt.

    Raw printed values are kept in ``vision`` for auditing; nothing is silently
    repaired. The cross-check against the on-device reading marks rows for
    review and is otherwise informational: it never changes a status or a number.
    """
    from modules.receipt_processing.receipt_processor import guess_category, parse_pack

    fields = to_app_fields(result) or {}
    payload = result.data or {}
    sections, missing, unclear = _sections(payload)

    items = []
    for item in fields.get("items") or []:
        name = item["ocr_product_name"]
        size, unit = parse_pack(name)
        items.append({
            **item,
            "package_size": size,
            "package_unit": unit,
            "category": guess_category(name),
            "ocr_confidence": None,
            "ocr_name_confidence": None,
            "ocr_price_confidence": None,
            "ocr_line_text": name + (f" | {item['detail']}" if item.get("detail") else ""),
        })

    disagree = price_disagreements(payload, tesseract)
    for index, _ in disagree:
        if 0 <= index < len(items):
            items[index]["needs_review"] = True

    priced = [item["ocr_total_price"] for item in items if item["ocr_total_price"] is not None]
    items_total = round(sum(priced), 2)
    subtotal = _money(fields.get("subtotal"))
    tax = _money(fields.get("tax_total"))
    discount = _money(fields.get("discount_total"))
    total = _money(fields.get("receipt_total"))
    purchase_date = fields.get("purchase_date")

    checks = [
        {"id": check.get("name"), "status": CHECK_STATUS.get(check.get("status"), "info"),
         "detail": check.get("detail") or ""}
        for check in result.checks
    ]
    if disagree:
        checks.append({
            "id": "prices_agree_with_on_device",
            "status": "info",
            "detail": "the AI and the on-device reader disagree on these lines: "
                      + "; ".join(detail for _, detail in disagree[:4]),
        })

    review = {"items"} if any(item["needs_review"] for item in items) else set()

    def level(value: float | None) -> str:
        return "medium" if value is not None else "low"

    arithmetic_ok = result.ok
    confidence = {
        "name": {
            "level": "high" if all(item["legibility"] == "clear" for item in items) else "medium",
            "reason": "the AI read every product name clearly" if items else
                      "no product name was read",
        },
        "price": {
            "level": "high" if arithmetic_ok and items and all(
                item["ocr_total_price"] is not None for item in items) else "medium",
            "reason": ("the line prices add up to the printed subtotal" if arithmetic_ok
                       else "the line prices could not be fully checked"),
        },
        "total": {
            "level": "high" if arithmetic_ok and total is not None else level(total),
            "reason": ("an explicit total line, and the arithmetic agrees" if arithmetic_ok
                       and total is not None else
                       ("a total was read, but the arithmetic does not reconcile"
                        if total is not None else "no total was visible")),
        },
        "overall": {
            "level": "high" if arithmetic_ok else ("low" if not items else "medium"),
            "reason": ("read by AI and reconciled" if arithmetic_ok
                       else "read by AI; some fields need a look before saving"),
        },
    }

    raw_lines = [item["ocr_product_name"] for item in items]
    for label, value in (("SUBTOTAL", subtotal), ("TAX", tax), ("TOTAL", total)):
        if value is not None:
            raw_lines.append(f"{label} {value:.2f}")

    return {
        "purchase_date": purchase_date if isinstance(purchase_date, date) else None,
        "date_text": payload.get("date_text"),
        "receipt_total": total,
        "total_text": None,
        "total_strength": "explicit" if total is not None else "none",
        "subtotal": subtotal,
        "subtotal_text": None,
        "tax_total": tax,
        "tax_texts": [],
        "store_name": payload.get("store_name"),
        "items": items,
        "items_total": items_total,
        "discount_total": discount,
        "line_item_gap": (round(total - (items_total - (discount or 0.0) + (tax or 0.0)), 2)
                          if total is not None else None),
        "ocr_confidence": None,
        "unreadable_lines": [
            {"line": item["ocr_line_text"], "confidence": None,
             "reason": "the AI could not read a price on this line"}
            for item in items if item["ocr_total_price"] is None
        ],
        "layout": {
            "header_lines": 0,
            "item_lines": len(items),
            "summary_lines": 3,
        },
        "line_roles": [
            {"text": item["ocr_line_text"], "role": "item"} for item in items
        ],
        "raw_text": "\n".join(raw_lines),
        "currency": payload.get("currency"),
        "photo_notes": ["read by the AI vision reader; the on-device reader was run "
                        "as a cross-check"],
        "crop": {"top": bool((payload.get("receipt_cropped") or {}).get("top")),
                 "bottom": bool((payload.get("receipt_cropped") or {}).get("bottom")),
                 "left": False, "right": False, "known": True},
        "sections": sections,
        "missing": missing,
        "unclear": unclear,
        "validation": {
            "checks": checks,
            "ok": result.ok,
            "status": result.status,
            "flags": [check["detail"] for check in checks if check["status"] == "warn"],
            "warnings": list(result.warnings),
            "needs_confirmation": result.needs_confirmation,
        },
        "confidence": confidence,
        "review_fields": sorted(review),
        "vision": payload,
        "source": "vision",
    }
