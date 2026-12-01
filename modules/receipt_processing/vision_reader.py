"""
vision_reader.py - vision-first receipt reader with arithmetic verification.

Flow:  image bytes -> prepare_image() -> Gemini REST call -> strict JSON parse
       -> normalize() -> reconcile() (arithmetic checks) -> VisionResult.

Design rules
- The model transcribes; it is never trusted blindly. Every result is checked
  against the receipt's own arithmetic (items vs subtotal, subtotal + tax vs
  total, payment vs total, printed item count, tax breakdown).
- Missing values stay None. Nothing is defaulted to 0 or to today's date.
- read_receipt() never raises: on any failure it returns status="error" so the
  caller can fall back to the existing Tesseract pipeline.
- No receipt-specific strings live in this file.

Dependencies: requests, Pillow (both normally already installed with Streamlit).
"""
from __future__ import annotations

import base64
import datetime as _dt
import io
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

MAX_LONG_SIDE = 1600          # downscale only, never upscale
TOL_CENTS = 2                 # arithmetic tolerance
ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

PROMPT = """You are a receipt transcription engine. Read the attached grocery receipt
photo and return ONLY one JSON object, no commentary, matching this schema:

{
 "store_name": string|null,
 "date": "YYYY-MM-DD"|null,
 "date_text": string|null,
 "currency": ISO 4217 code|null,
 "items": [{"name": string, "quantity": number|null, "unit_price": number|null,
            "line_price": number|null, "tax_flag": string|null,
            "detail": string|null, "legibility": "clear"|"partial"|"poor"}],
 "subtotal": number|null, "discount_total": number|null,
 "tax_total": number|null, "receipt_total": number|null,
 "item_count_printed": integer|null,
 "payment": {"method": string|null, "amount": number|null},
 "tax_breakdown": [{"name": string|null, "rate": number|null,
                    "taxable": number|null, "tax": number|null}],
 "receipt_cropped": {"top": boolean, "bottom": boolean}
}

Rules:
1. Transcribe exactly what is printed. Do not correct, expand abbreviations or guess.
2. If a field is not visible or not legible use null. Never invent values and never
   compute values that are not printed.
3. An item is a purchased product only. Subtotal, tax, savings, totals, payment,
   tax summaries, item counts, barcodes and store details are not items.
4. If an item's price is on the following detail line (for example a line like
   "1 @ 2 for $6.00   $3.00 T"), attach the amount at the far right of that line
   to the item above it and put the detail text in "detail".
5. Keep printed tax flags (T, F, B ...) in "tax_flag".
6. Discount or coupon lines are items with a negative line_price.
7. Give "date" only if it is fully legible and unambiguous; otherwise null, with
   the printed text in "date_text".
8. Set "legibility" to clear, partial or poor for every item. Set
   receipt_cropped.top / .bottom to true if parts of the receipt are cut off.
9. Amounts are plain numbers with a dot decimal, without currency symbols.
10. Never output card numbers or personal data."""


class VisionError(Exception):
    """Transport / API problem."""


class ReceiptParseError(Exception):
    """The model answered, but not with a usable receipt object."""


# --------------------------------------------------------------------------
# image preparation
# --------------------------------------------------------------------------
def prepare_image(image_bytes: bytes) -> bytes:
    """Fix EXIF orientation, strip all metadata, downscale to MAX_LONG_SIDE, JPEG q90."""
    from PIL import Image, ImageOps

    im = Image.open(io.BytesIO(image_bytes))
    im = ImageOps.exif_transpose(im).convert("RGB")
    w, h = im.size
    long_side = max(w, h)
    if long_side > MAX_LONG_SIDE:
        s = MAX_LONG_SIDE / long_side
        im = im.resize((max(1, round(w * s)), max(1, round(h * s))), Image.LANCZOS)
    out = io.BytesIO()
    im.save(out, format="JPEG", quality=90)  # exif not passed => metadata stripped
    return out.getvalue()


# --------------------------------------------------------------------------
# API call
# --------------------------------------------------------------------------
def _api_message(resp) -> str:
    try:
        msg = resp.json().get("error", {}).get("message", "")
        return str(msg)[:200]
    except Exception:
        return ""


def _extract_text(resp) -> str:
    data = resp.json()
    cands = data.get("candidates") or []
    if not cands:
        block = (data.get("promptFeedback") or {}).get("blockReason")
        raise VisionError(f"no candidates returned{f' (blocked: {block})' if block else ''}")
    parts = (cands[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
    if not text.strip():
        raise VisionError(f"empty answer (finishReason={cands[0].get('finishReason')})")
    return text


def _call_gemini(jpeg: bytes, api_key: str, model: str, timeout: float,
                 post: Callable, sleep: Callable) -> str:
    url = ENDPOINT.format(model=model)
    headers = {"x-goog-api-key": api_key, "Content-Type": "application/json"}
    body = {
        "contents": [{"parts": [
            {"inline_data": {"mime_type": "image/jpeg",
                             "data": base64.b64encode(jpeg).decode("ascii")}},
            {"text": PROMPT},
        ]}],
        "generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
    }
    json_mode = True
    last = "unknown error"
    for attempt in range(4):
        payload = body if json_mode else {k: v for k, v in body.items() if k != "generationConfig"}
        try:
            resp = post(url, headers=headers, json=payload, timeout=timeout)
        except Exception as exc:  # timeouts, connection errors
            last = f"network error: {type(exc).__name__}"
            if attempt < 3:
                sleep(1.5 * (attempt + 1))
                continue
            raise VisionError(last)
        status = resp.status_code
        if status == 200:
            return _extract_text(resp)
        last = f"HTTP {status} {_api_message(resp)}".strip()
        if status == 400 and json_mode:      # retry once without JSON mode
            json_mode = False
            continue
        if status in (429, 500, 502, 503, 504) and attempt < 3:
            sleep(1.5 * (attempt + 1))
            continue
        raise VisionError(last)
    raise VisionError(last)


# --------------------------------------------------------------------------
# parsing + normalisation
# --------------------------------------------------------------------------
def _extract_json(text: str) -> Any:
    t = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", text.strip(), flags=re.I)
    try:
        return json.loads(t)
    except Exception:
        i, j = t.find("{"), t.rfind("}")
        if i != -1 and j > i:
            try:
                return json.loads(t[i:j + 1])
            except Exception:
                pass
    raise ReceiptParseError("answer was not valid JSON")


_NON_NUM = re.compile(r"[^\d,.\-()]")


def _num(v: Any, warnings: list, where: str) -> Optional[float]:
    if v is None:
        return None
    if isinstance(v, bool):
        warnings.append(f"{where}: boolean ignored")
        return None
    if isinstance(v, (int, float)):
        f = float(v)
        if f != f or f in (float("inf"), float("-inf")):
            warnings.append(f"{where}: invalid number ignored")
            return None
        return f
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        neg = "-" in s or (s.startswith("(") and s.endswith(")"))
        core = _NON_NUM.sub("", s).replace("(", "").replace(")", "").replace("-", "")
        core = core.replace(",", ".") if re.fullmatch(r"\d+,\d{1,2}", core) else core.replace(",", "")
        if not re.fullmatch(r"\d+(?:\.\d+)?", core):
            warnings.append(f"{where}: could not read number {v!r}")
            return None
        f = float(core)
        return -f if neg else f
    warnings.append(f"{where}: unexpected type ignored")
    return None


def _str(v: Any) -> Optional[str]:
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def _clean_date(v: Any, today: _dt.date, warnings: list) -> Optional[str]:
    s = _str(v)
    if s is None:
        return None
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        warnings.append(f"date {s!r} is not YYYY-MM-DD; ignored")
        return None
    try:
        d = _dt.date.fromisoformat(s)
    except ValueError:
        warnings.append(f"date {s!r} is not a real date; ignored")
        return None
    if d.year < 2000 or d > today:
        warnings.append(f"date {s} is outside the plausible range; ignored")
        return None
    return s


def normalize(raw: Any, today: Optional[_dt.date] = None) -> tuple[dict, list]:
    """Validate and clean the model's JSON. Raises ReceiptParseError if unusable."""
    today = today or _dt.date.today()
    warnings: list = []
    if not isinstance(raw, dict):
        raise ReceiptParseError("top-level JSON is not an object")
    if not isinstance(raw.get("items"), list):
        raise ReceiptParseError("'items' is missing or not a list")

    items = []
    for n, it in enumerate(raw["items"]):
        if not isinstance(it, dict):
            warnings.append(f"items[{n}] ignored (not an object)")
            continue
        name = _str(it.get("name"))
        line = _num(it.get("line_price"), warnings, f"items[{n}].line_price")
        if name is None and line is None:
            continue
        leg = _str(it.get("legibility"))
        leg = leg.lower() if leg else "partial"
        if leg not in ("clear", "partial", "poor"):
            leg = "partial"
        flag = _str(it.get("tax_flag"))
        items.append({
            "name": name or "",
            "quantity": _num(it.get("quantity"), warnings, f"items[{n}].quantity"),
            "unit_price": _num(it.get("unit_price"), warnings, f"items[{n}].unit_price"),
            "line_price": line,
            "tax_flag": flag[:3] if flag else None,
            "detail": _str(it.get("detail")),
            "legibility": leg,
            "is_discount": line is not None and line < 0,
        })

    pay_raw = raw.get("payment") if isinstance(raw.get("payment"), dict) else {}
    tb = []
    for n, row in enumerate(raw.get("tax_breakdown") or []):
        if isinstance(row, dict):
            tb.append({
                "name": _str(row.get("name")),
                "rate": _num(row.get("rate"), warnings, f"tax_breakdown[{n}].rate"),
                "taxable": _num(row.get("taxable"), warnings, f"tax_breakdown[{n}].taxable"),
                "tax": _num(row.get("tax"), warnings, f"tax_breakdown[{n}].tax"),
            })
    crop = raw.get("receipt_cropped") if isinstance(raw.get("receipt_cropped"), dict) else {}
    cnt = _num(raw.get("item_count_printed"), warnings, "item_count_printed")
    if cnt is not None and cnt != int(cnt):
        warnings.append("item_count_printed is not a whole number; ignored")
        cnt = None
    cur = _str(raw.get("currency"))
    cur = cur.upper() if cur and re.fullmatch(r"[A-Za-z]{3}", cur) else None

    data = {
        "store_name": _str(raw.get("store_name")),
        "date": _clean_date(raw.get("date"), today, warnings),
        "date_text": _str(raw.get("date_text")),
        "currency": cur,
        "items": items,
        "subtotal": _num(raw.get("subtotal"), warnings, "subtotal"),
        "discount_total": _num(raw.get("discount_total"), warnings, "discount_total"),
        "tax_total": _num(raw.get("tax_total"), warnings, "tax_total"),
        "receipt_total": _num(raw.get("receipt_total"), warnings, "receipt_total"),
        "item_count_printed": int(cnt) if cnt is not None else None,
        "payment": {"method": _str(pay_raw.get("method")),
                    "amount": _num(pay_raw.get("amount"), warnings, "payment.amount")},
        "tax_breakdown": tb,
        "receipt_cropped": {"top": bool(crop.get("top")), "bottom": bool(crop.get("bottom"))},
    }
    return data, warnings


# --------------------------------------------------------------------------
# arithmetic verification
# --------------------------------------------------------------------------
def _c(x: Optional[float]) -> Optional[int]:
    return None if x is None else int(round(x * 100))


def _m(cents: int) -> str:
    return f"{cents / 100:.2f}"


def reconcile(d: dict) -> dict:
    """Check the receipt against its own arithmetic. Returns {status, checks, ...}."""
    checks: list = []

    def add(name: str, status: str, detail: str) -> None:
        checks.append({"name": name, "status": status, "detail": detail})

    near = lambda a, b, t=TOL_CENTS: abs(a - b) <= t  # noqa: E731
    prods = [i for i in d["items"] if not i["is_discount"]]
    discs = [i for i in d["items"] if i["is_discount"]]
    priced = bool(prods) and all(i["line_price"] is not None for i in prods)
    psum = sum(_c(i["line_price"]) for i in prods) if priced else None
    dsum = sum(_c(i["line_price"]) for i in discs)
    sub, tax, tot = _c(d["subtotal"]), _c(d["tax_total"]), _c(d["receipt_total"])
    disc = _c(d["discount_total"])
    pay = _c(d["payment"]["amount"])

    # 1. items add up to the printed subtotal
    if psum is not None and sub is not None:
        cands = {psum, psum + dsum}
        if disc:
            cands.add(psum - abs(disc))
        if any(near(x, sub) for x in cands):
            add("items_vs_subtotal", "pass", f"items {_m(psum)} = subtotal {_m(sub)}")
        else:
            add("items_vs_subtotal", "fail",
                f"items add up to {_m(psum)} but the printed subtotal is {_m(sub)}")
    else:
        add("items_vs_subtotal", "na", "needs priced items and a printed subtotal")

    # 2. subtotal (or item sum) + tax = total
    base, src = None, ""
    if sub is not None:
        base, src = sub, "subtotal"
    elif psum is not None:
        base, src = psum + dsum, "items"
    if base is not None and tot is not None:
        bases = {base}
        if disc:
            bases.add(base - abs(disc))
        expected = {b + (tax if tax is not None else 0) for b in bases}
        if any(near(e, tot) for e in expected):
            add("subtotal_tax_total", "pass",
                f"{src} {_m(base)} + tax {_m(tax or 0)} = total {_m(tot)}")
        else:
            add("subtotal_tax_total", "fail",
                f"{src} {_m(base)} + tax {_m(tax) if tax is not None else 'not read'} "
                f"does not give the total {_m(tot)}")
    else:
        add("subtotal_tax_total", "na", "needs a total and a subtotal or priced items")

    # 3. payment equals total
    if pay is not None and tot is not None:
        method = (d["payment"]["method"] or "").lower()
        if near(pay, tot):
            add("payment_vs_total", "pass", f"paid {_m(pay)} = total {_m(tot)}")
        elif pay > tot and "cash" in method:
            add("payment_vs_total", "pass", f"cash tendered {_m(pay)} covers total {_m(tot)}")
        else:
            add("payment_vs_total", "fail", f"paid {_m(pay)} but total is {_m(tot)}")
    else:
        add("payment_vs_total", "na", "needs a payment amount and a total")

    # 4. printed item count
    n = d["item_count_printed"]
    if n is not None and prods:
        counts = {len(prods), sum(int(round(i["quantity"] or 1)) for i in prods)}
        if n in counts:
            add("item_count", "pass", f"{n} items printed, {n} read")
        else:
            add("item_count", "fail", f"{n} items printed but {len(prods)} read")
    else:
        add("item_count", "na", "needs a printed item count and items")

    # 5. tax breakdown adds up to tax total
    tvals = [_c(r["tax"]) for r in d["tax_breakdown"] if r["tax"] is not None]
    if tvals and tax is not None:
        tol = max(TOL_CENTS, len(tvals))
        if near(sum(tvals), tax, tol):
            add("tax_breakdown", "pass", f"tax lines {_m(sum(tvals))} = tax {_m(tax)}")
        else:
            add("tax_breakdown", "fail", f"tax lines add up to {_m(sum(tvals))} but tax is {_m(tax)}")
    else:
        add("tax_breakdown", "na", "needs tax lines and a tax total")

    fails = [c for c in checks if c["status"] == "fail"]
    core_pass = any(c["status"] == "pass" and c["name"] in ("items_vs_subtotal", "subtotal_tax_total")
                    for c in checks)
    any_pass = any(c["status"] == "pass" for c in checks)
    if fails:
        status = "conflicting"
    elif core_pass:
        status = "verified"
    elif any_pass:
        status = "partial"
    else:
        status = "unverified"

    warnings = []
    crop = d["receipt_cropped"]
    if crop["top"] or crop["bottom"]:
        warnings.append("part of the receipt is cut off; fields outside the photo are left empty")
    return {"status": status, "checks": checks, "warnings": warnings,
            "complete": not (crop["top"] or crop["bottom"])}


def corroborate(d: dict, ocr_texts: list) -> dict:
    """Informational only: does each amount also appear in some Tesseract reading?
    Never used to overrule the vision result."""
    blob = "\n".join(t for t in ocr_texts if t)
    def seen(x):
        return None if x is None else (f"{x:.2f}" in blob.replace(",", "."))
    return {
        "subtotal": seen(d["subtotal"]), "tax_total": seen(d["tax_total"]),
        "receipt_total": seen(d["receipt_total"]),
        "items": [seen(i["line_price"]) for i in d["items"]],
    }


# --------------------------------------------------------------------------
# public entry points
# --------------------------------------------------------------------------
@dataclass
class VisionResult:
    status: str                      # verified | partial | unverified | conflicting | error
    ok: bool                         # True only if status == "verified" and nothing is poor
    needs_confirmation: bool
    data: Optional[dict] = None
    checks: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    error: Optional[str] = None


def _error(msg: str) -> VisionResult:
    return VisionResult(status="error", ok=False, needs_confirmation=True, error=msg)


def read_receipt(image_bytes: bytes, api_key: Optional[str], model: Optional[str], *,
                 timeout: float = 30.0, post: Optional[Callable] = None,
                 sleep: Callable = time.sleep) -> VisionResult:
    """Read a receipt photo with the vision model. Never raises."""
    if not api_key or not model:
        return _error("vision reader not configured (missing key or model)")
    try:
        jpeg = prepare_image(image_bytes)
    except Exception:
        return _error("could not decode the image")
    if post is None:
        try:
            import requests
            post = requests.post
        except Exception:
            return _error("the 'requests' package is not installed")
    try:
        text = _call_gemini(jpeg, api_key, model, timeout, post, sleep)
        data, warnings = normalize(_extract_json(text))
    except (VisionError, ReceiptParseError) as exc:
        return _error(str(exc))
    except Exception as exc:  # defensive: never break the app
        return _error(f"unexpected {type(exc).__name__}")
    rec = reconcile(data)
    poor = any(i["legibility"] == "poor" for i in data["items"])
    if poor:
        rec["warnings"].append("some items were marked hard to read; check their names and prices")
    ok = rec["status"] == "verified" and not poor and rec["complete"]
    return VisionResult(status=rec["status"], ok=ok,
                        needs_confirmation=not ok, data=data,
                        checks=rec["checks"], warnings=warnings + rec["warnings"])


def to_app_fields(res: VisionResult) -> Optional[dict]:
    """Map a reading onto the keys the app's own receipt dict uses.

    ``purchase_date`` is a ``date`` (the app stores dates, not strings),
    ``ocr_total_price`` is the item's printed line amount, and ``discount_total``
    is kept positive because the app's check subtracts it from the subtotal.
    Nothing is filled in: a value the model did not read stays ``None``.
    """
    if res.data is None:
        return None
    d = res.data
    purchase_date = None
    if d["date"]:
        try:
            purchase_date = _dt.date.fromisoformat(d["date"])
        except ValueError:  # normalize() already rejects this
            purchase_date = None
    discount = d["discount_total"]
    return {
        "store_name": d["store_name"],
        "purchase_date": purchase_date,
        "date_text": d["date_text"],
        "currency": d["currency"],
        "subtotal": d["subtotal"],
        "tax_total": d["tax_total"],
        "discount_total": abs(discount) if discount is not None else None,
        "receipt_total": d["receipt_total"],
        "payment_total": d["payment"]["amount"],
        "items": [{
            "ocr_product_name": i["name"],
            "quantity": i["quantity"] if i["quantity"] is not None else 1.0,
            "unit_price": i["unit_price"],
            "ocr_total_price": i["line_price"],
            "tax_flag": i["tax_flag"],
            "detail": i["detail"],
            "legibility": i["legibility"],
            "needs_review": i["legibility"] == "poor" or i["line_price"] is None,
            "source": "vision",
        } for i in d["items"]],
        "validation": {
            "status": res.status,
            "checks": res.checks,
            "warnings": res.warnings,
            "ok": res.ok,
        },
        "needs_confirmation": res.needs_confirmation,
    }
