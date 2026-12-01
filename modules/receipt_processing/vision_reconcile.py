"""Reconcile a vision reading with itself and with Tesseract.

A vision model can transcribe a receipt and still be wrong: a total that does
not add up, a missing row, two prices swapped. None of those is repaired
here. They are named, the affected fields are marked for review, and the
receipt is not "ok" until a person confirms it.
"""
from __future__ import annotations

from datetime import date

MONEY_TOLERANCE = 0.02


def _money(value) -> float | None:
    return None if value is None else round(float(value), 2)


def _close(left: float | None, right: float | None) -> bool:
    if left is None or right is None:
        return False
    return abs(float(left) - float(right)) <= MONEY_TOLERANCE


def _fmt(value: float | None) -> str:
    return "nothing" if value is None else f"{value:.2f}"


def _candidates(parsed: dict | None) -> dict[str, set[float]]:
    """Every money value the on-device reader actually saw."""
    values: dict[str, set[float]] = {"items": set()}
    if not parsed:
        return values
    for field in ("subtotal", "tax_total", "discount_total", "receipt_total"):
        value = parsed.get(field)
        if value is not None:
            values.setdefault(field, set()).add(round(float(value), 2))
    for item in parsed.get("items") or []:
        price = item.get("ocr_total_price")
        if price is not None:
            values["items"].add(round(float(price), 2))
    return values


def _seen(candidates: dict[str, set[float]], field: str, value: float | None) -> bool:
    if value is None:
        return True  # nothing to disagree with
    pool = candidates.get(field, set()) | candidates.get("items", set())
    return any(abs(float(value) - other) <= MONEY_TOLERANCE for other in pool)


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


def reconcile(payload: dict, tesseract: dict | None = None) -> dict:
    """Check the reading against the paper's own arithmetic.

    Returns ``checks`` (named, with status ok/warn/fail), ``ok``,
    ``needs_confirmation``, ``flags`` and the fields a person should look at.
    """
    checks: list[dict] = []
    review: set[str] = set()

    def add(identifier: str, status: str, detail: str, fields=()) -> None:
        checks.append({"id": identifier, "status": status, "detail": detail})
        if status != "ok":
            review.update(fields)

    items = payload.get("items") or []
    line_prices = [item.get("line_price") for item in items]
    priced = [price for price in line_prices if price is not None]
    subtotal = _money(payload.get("subtotal"))
    discount = abs(_money(payload.get("discount_total")) or 0.0)
    tax = _money(payload.get("tax_total"))
    total = _money(payload.get("receipt_total"))

    if subtotal is None:
        add("items_to_subtotal", "warn",
            "no subtotal was visible, so the item lines cannot be checked against it",
            ("subtotal",))
    elif len(priced) != len(items):
        add("items_to_subtotal", "warn",
            f"{len(items) - len(priced)} item(s) have no printed line price, so the "
            f"lines cannot add up to the printed subtotal {_fmt(subtotal)}", ("items",))
    else:
        difference = round(sum(priced) - subtotal, 2)
        if abs(difference) <= MONEY_TOLERANCE:
            add("items_to_subtotal", "ok",
                f"items add up to the printed subtotal {subtotal:.2f}")
        else:
            add("items_to_subtotal", "warn",
                f"items add up to {sum(priced):.2f} but the printed subtotal is "
                f"{subtotal:.2f} ({difference:+.2f}) — a line may be missing or misread",
                ("items", "subtotal"))

    if tax is None:
        add("totals_reconcile", "warn",
            "no tax total was visible, so the final total cannot be checked",
            ("tax", "total"))
    elif total is None:
        add("totals_reconcile", "warn", "no final total was visible", ("total",))
    elif subtotal is None:
        add("totals_reconcile", "warn",
            "no subtotal was visible, so the final total cannot be checked",
            ("subtotal", "total"))
    else:
        expected = round(subtotal - discount + tax, 2)
        if _close(expected, total):
            add("totals_reconcile", "ok",
                f"subtotal {subtotal:.2f} − discount {discount:.2f} + tax {tax:.2f} "
                f"= the printed total {total:.2f}")
        else:
            add("totals_reconcile", "warn",
                f"subtotal {subtotal:.2f} − discount {discount:.2f} + tax {tax:.2f} "
                f"= {expected:.2f}, but the printed total is {total:.2f} "
                f"({round(total - expected, 2):+.2f})", ("total",))

    payment = payload.get("payment") or {}
    paid = _money(payment.get("amount"))
    if paid is None:
        add("payment_matches_total", "warn", "no payment amount was visible", ("total",))
    elif total is not None and not _close(paid, total):
        add("payment_matches_total", "warn",
            f"the payment line says {paid:.2f} but the printed total is {total:.2f}",
            ("total",))
    elif total is not None:
        add("payment_matches_total", "ok",
            f"the payment amount {paid:.2f} equals the printed total")

    printed_count = payload.get("item_count_printed")
    if printed_count is None:
        add("item_count_matches", "warn",
            "no printed item count was visible, so the row count cannot be checked",
            ("items",))
    else:
        quantities = sum(float(item.get("quantity") or 1.0) for item in items)
        matches = len(items) == printed_count or _close(quantities, printed_count)
        if matches:
            add("item_count_matches", "ok",
                f"{len(items)} item(s) match the printed count {printed_count}")
        else:
            add("item_count_matches", "warn",
                f"{len(items)} item(s) were read but the paper says {printed_count} "
                "were sold — a line may be missing", ("items",))

    breakdown = [row.get("tax") for row in payload.get("tax_breakdown") or []]
    breakdown = [value for value in breakdown if value is not None]
    if breakdown and tax is not None:
        difference = round(sum(breakdown) - tax, 2)
        if abs(difference) <= MONEY_TOLERANCE:
            add("tax_breakdown_sums", "ok",
                f"the tax breakdown adds up to the printed tax {tax:.2f}")
        else:
            add("tax_breakdown_sums", "warn",
                f"the tax breakdown adds up to {sum(breakdown):.2f} but the printed "
                f"tax is {tax:.2f} ({difference:+.2f})", ("tax",))

    poor = [item["name"] for item in items if item.get("legibility") == "poor"]
    if poor:
        add("legible_items", "warn",
            "these lines were only partly legible: " + ", ".join(poor[:4]),
            ("items",))
    missing_prices = [item["name"] for item in items if item.get("line_price") is None]
    if missing_prices:
        add("item_prices", "warn",
            "no printed price could be read for: " + ", ".join(missing_prices[:4]),
            ("items",))

    # Cross-check against what the on-device reader saw. A number that Tesseract
    # never saw is only reported when the arithmetic also fails: a vision model
    # reads a faint line Tesseract missed, and that is not an error by itself.
    if tesseract is not None:
        candidates = _candidates(tesseract)
        on_device_items = tesseract.get("items") or []
        # The on-device reading is only evidence about where a price belongs if
        # its own arithmetic reconciles. A reading that does not reconcile can
        # be wrong about the price as easily as the AI can.
        on_device_trustworthy = bool((tesseract.get("validation") or {}).get("ok"))
        swapped = []
        for item in items:
            name, price = item.get("name"), item.get("line_price")
            if not name or price is None or not on_device_items:
                continue
            best, best_score = None, 0.0
            for other in on_device_items:
                score = _similar_name(name, other.get("ocr_product_name") or "")
                if score > best_score:
                    best, best_score = other, score
            seen_price = (best or {}).get("ocr_total_price")
            if best_score >= 0.70 and seen_price is not None and not _close(seen_price, price):
                swapped.append(
                    f"{name}: AI says {price:.2f}, on-device read {float(seen_price):.2f}"
                )
        if swapped and on_device_trustworthy:
            add("prices_agree_with_on_device", "warn",
                "the AI and the on-device reader disagree on these lines: "
                + "; ".join(swapped[:4]), ("items",))
        elif swapped:
            add("prices_agree_with_on_device", "ok",
                "the AI and the on-device reader disagree on "
                + "; ".join(swapped[:4])
                + ", but that on-device reading does not reconcile, so it is not "
                "treated as evidence")

        unseen = []
        field_names = (("subtotal", "subtotal", subtotal),
                       ("tax_total", "tax", tax),
                       ("receipt_total", "total", total))
        for candidate_key, field_name, value in field_names:
            if value is not None and not _seen(candidates, candidate_key, value):
                unseen.append(field_name)
        arithmetic_failed = any(
            check["id"] in {"items_to_subtotal", "totals_reconcile"}
            and check["status"] != "ok" for check in checks
        )
        if unseen and arithmetic_failed:
            add("vision_vs_ocr", "warn",
                "the AI reading gives " + ", ".join(unseen) + " that the on-device "
                "reader never saw, and the arithmetic does not reconcile",
                tuple(unseen) or ("total",))
        elif unseen:
            add("vision_vs_ocr", "ok",
                "the AI reading includes figures the on-device reader missed; its "
                "arithmetic reconciles")

    failing = [check for check in checks if check["status"] == "fail"]
    warning = [check for check in checks if check["status"] == "warn"]
    needs_confirmation = bool(failing or warning)
    return {
        "checks": checks,
        "ok": not failing and not warning,
        "flags": [check["detail"] for check in checks if check["status"] != "ok"],
        "needs_confirmation": needs_confirmation,
        "review_fields": sorted(review),
    }


def _sections(payload: dict) -> tuple[dict, list[str], list[str]]:
    """Which parts of the receipt the model could see."""
    def state(present: bool, detail_absent: str, detail_unclear: str = "") -> dict:
        if present:
            return {"status": "ok", "detail": ""}
        return {"status": "absent", "detail": detail_absent or detail_unclear}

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
    critical = ("store", "date", "items", "total")
    missing = [name for name in critical if sections[name]["status"] == "absent"]
    return sections, missing, []


def to_parsed(payload: dict, tesseract: dict | None = None) -> dict:
    """Shape a vision reading like the app's own parsed receipt.

    The keys are the ones the rest of the app already reads, so the review form
    does not need to know which reader produced the numbers. Raw printed values
    are kept in ``vision`` for auditing; nothing is silently repaired.
    """
    from modules.receipt_processing.receipt_processor import guess_category, parse_pack

    result = reconcile(payload, tesseract)
    sections, missing, unclear = _sections(payload)

    items = []
    for raw in payload.get("items") or []:
        name = raw["name"]
        size, unit = parse_pack(name)
        price = raw.get("line_price")
        flagged = raw.get("legibility") == "poor" or price is None
        quantity = raw.get("quantity") or 1.0
        items.append({
            "ocr_product_name": name,
            "quantity": float(quantity),
            "unit_price": raw.get("unit_price"),
            "ocr_total_price": price,
            "package_size": size,
            "package_unit": unit,
            "category": guess_category(name),
            "ocr_confidence": None,
            "ocr_name_confidence": None,
            "ocr_price_confidence": None,
            "ocr_line_text": name + (f" | {raw['detail']}" if raw.get("detail") else ""),
            "tax_flag": raw.get("tax_flag"),
            "legibility": raw.get("legibility"),
            "detail": raw.get("detail"),
            "needs_review": bool(flagged),
            "source": "vision",
        })

    priced = [item["ocr_total_price"] for item in items if item["ocr_total_price"] is not None]
    items_total = round(sum(priced), 2)
    subtotal = _money(payload.get("subtotal"))
    tax = _money(payload.get("tax_total"))
    discount = abs(_money(payload.get("discount_total")) or 0.0) if payload.get(
        "discount_total") is not None else None
    total = _money(payload.get("receipt_total"))

    purchase_date = None
    if payload.get("date"):
        try:
            purchase_date = date.fromisoformat(payload["date"])
        except ValueError:  # pragma: no cover - validation already rejects this
            purchase_date = None

    review = set(result["review_fields"])
    for item in items:
        if item["needs_review"]:
            review.add("items")

    def level(value: float | None) -> str:
        return "medium" if value is not None else "low"

    arithmetic_ok = result["ok"]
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
    for label, value in (("SUBTOTAL", subtotal), ("TAX", tax),
                         ("TOTAL", total)):
        if value is not None:
            raw_lines.append(f"{label} {value:.2f}")

    parsed = {
        "purchase_date": purchase_date,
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
            "checks": result["checks"],
            "ok": result["ok"],
            "flags": result["flags"],
            "needs_confirmation": result["needs_confirmation"],
        },
        "confidence": confidence,
        "review_fields": sorted(review),
        "vision": payload,
        "source": "vision",
    }
    return parsed
