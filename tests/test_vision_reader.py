"""Offline tests: the Gemini call is mocked, no network, no API key needed."""
import copy
import io
import json
import pathlib

import pytest
from PIL import Image

from modules.receipt_processing import vision_reader as vr
from modules.receipt_processing.receipt_processor import parse_receipt_images
from modules.receipt_processing.vision_adapter import to_parsed

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures" / "receipts"
PHOTO = FIXTURES / "whole_foods_01.jpg"

GOOD = {
    "store_name": "Whole Foods Market", "date": None, "date_text": None, "currency": "USD",
    "items": [
        {"name": "GRMNY OG BABY CARROTS", "quantity": 1, "unit_price": 3.29, "line_price": 3.29,
         "tax_flag": "F", "detail": None, "legibility": "clear"},
        {"name": "WFM JALAPENO HUMMUS", "quantity": 1, "unit_price": 2.59, "line_price": 2.59,
         "tax_flag": "F", "detail": None, "legibility": "clear"},
        {"name": "LVBTS SWEETFIRE BEETS", "quantity": 1, "unit_price": 4.99, "line_price": 4.99,
         "tax_flag": "F", "detail": None, "legibility": "clear"},
        {"name": "YOGI DETOX TEA", "quantity": 1, "unit_price": 3.00, "line_price": 3.00,
         "tax_flag": "T", "detail": "1 @ 2 for $6.00", "legibility": "clear"},
    ],
    "subtotal": 13.87, "discount_total": 0.0, "tax_total": 0.29, "receipt_total": 14.16,
    "item_count_printed": 4,
    "payment": {"method": "VISA", "amount": 14.16},
    "tax_breakdown": [{"name": "A", "rate": 3.10, "taxable": 3.00, "tax": 0.09},
                      {"name": "B", "rate": 6.50, "taxable": 3.00, "tax": 0.20}],
    "receipt_cropped": {"top": False, "bottom": False},
}


class Resp:
    def __init__(self, status=200, payload=None):
        self.status_code, self._p = status, payload or {}

    def json(self):
        return self._p


def reply(obj_or_text):
    text = obj_or_text if isinstance(obj_or_text, str) else json.dumps(obj_or_text)
    return Resp(200, {"candidates": [{"content": {"parts": [{"text": text}]}}]})


def img_bytes(size=(400, 1026), fmt="JPEG"):
    out = io.BytesIO()
    Image.new("RGB", size, (200, 200, 200)).save(out, format=fmt)
    return out.getvalue()


def run(payload, **kw):
    return vr.read_receipt(img_bytes(), "key", "model", sleep=lambda s: None,
                           post=lambda *a, **k: reply(payload), **kw)


def mutated(fn):
    d = copy.deepcopy(GOOD)
    fn(d)
    return d


# ---------------------------------------------------------------- happy path
def test_truth_is_verified_with_all_five_checks():
    r = run(GOOD)
    assert r.status == "verified" and r.ok and not r.needs_confirmation
    assert [c["status"] for c in r.checks] == ["pass"] * 5
    assert r.data["date"] is None            # never defaulted


def test_fenced_json_and_string_amounts_are_accepted():
    d = mutated(lambda x: x.update(subtotal="$13.87", receipt_total="14,16"))
    r = run("```json\n" + json.dumps(d) + "\n```")
    assert r.status == "verified" and r.data["receipt_total"] == 14.16


# ------------------------------------------------- corrupted model answers
def test_wrong_total_is_conflicting():
    r = run(mutated(lambda d: d.update(receipt_total=14.36)))
    assert r.status == "conflicting" and not r.ok and r.needs_confirmation


def test_missing_item_is_conflicting():
    r = run(mutated(lambda d: d["items"].pop(0)))
    assert r.status == "conflicting"
    assert any(c["name"] == "items_vs_subtotal" and c["status"] == "fail" for c in r.checks)


def test_phantom_item_is_conflicting():
    def f(d):
        d["items"].append({"name": "2 FOR", "quantity": 1, "unit_price": 6.0, "line_price": 6.0,
                           "tax_flag": None, "detail": None, "legibility": "clear"})
    assert run(mutated(f)).status == "conflicting"


def test_misread_price_is_conflicting():
    r = run(mutated(lambda d: d["items"][2].update(line_price=4.59)))
    assert r.status == "conflicting"


def test_tax_not_read_is_conflicting_not_silent_zero():
    r = run(mutated(lambda d: d.update(tax_total=None, tax_breakdown=[])))
    assert r.status == "conflicting"
    assert any("not read" in c["detail"] for c in r.checks if c["status"] == "fail")


def test_poor_legibility_needs_confirmation_even_if_arithmetic_passes():
    r = run(mutated(lambda d: d["items"][0].update(legibility="poor")))
    assert r.status == "verified" and not r.ok and r.needs_confirmation


def test_future_date_is_dropped():
    r = run(mutated(lambda d: d.update(date="2999-01-01")))
    assert r.data["date"] is None and any("date" in w for w in r.warnings)


def test_cropped_receipt_without_total_is_not_forced_complete():
    def f(d):
        d.update(receipt_total=None, tax_total=None, tax_breakdown=[], payment={"method": None, "amount": None},
                 item_count_printed=None)
        d["receipt_cropped"] = {"top": False, "bottom": True}
    r = run(mutated(f))
    assert r.data["receipt_total"] is None and r.needs_confirmation and not r.ok
    assert any("cut off" in w for w in r.warnings)


def test_discount_line_reconciles():
    d = {"items": [
        {"name": "A", "quantity": 1, "unit_price": 10.0, "line_price": 10.0, "tax_flag": None, "detail": None, "legibility": "clear"},
        {"name": "B", "quantity": 1, "unit_price": 5.0, "line_price": 5.0, "tax_flag": None, "detail": None, "legibility": "clear"},
        {"name": "COUPON", "quantity": None, "unit_price": None, "line_price": -1.0, "tax_flag": None, "detail": None, "legibility": "clear"}],
         "subtotal": 14.0, "tax_total": 0.5, "receipt_total": 14.5}
    assert run(d).status == "verified"


def test_non_json_and_wrong_shape_return_error_not_exception():
    for text in ("sorry, I cannot read this", "[1,2,3]", '{"store_name": "X"}'):
        r = run(text)
        assert r.status == "error" and r.data is None and r.needs_confirmation


# ------------------------------------------------------------ transport
def test_missing_key_or_model_is_error():
    assert vr.read_receipt(img_bytes(), None, "m").status == "error"
    assert vr.read_receipt(img_bytes(), "k", "").status == "error"


def test_rate_limit_then_success_retries():
    calls, slept = [], []
    seq = [Resp(429, {"error": {"message": "slow down"}}), reply(GOOD)]
    def post(*a, **k):
        calls.append(k); return seq.pop(0)
    r = vr.read_receipt(img_bytes(), "k", "m", post=post, sleep=slept.append)
    assert r.status == "verified" and len(calls) == 2 and slept


def test_persistent_failure_is_error():
    r = vr.read_receipt(img_bytes(), "k", "m", post=lambda *a, **k: Resp(503), sleep=lambda s: None)
    assert r.status == "error" and "503" in r.error


def test_timeout_is_error():
    def post(*a, **k):
        raise TimeoutError()
    r = vr.read_receipt(img_bytes(), "k", "m", post=post, sleep=lambda s: None)
    assert r.status == "error" and "network" in r.error


def test_json_mode_rejected_falls_back_without_generation_config():
    bodies = []
    seq = [Resp(400, {"error": {"message": "bad field"}}), reply(GOOD)]
    def post(url, headers=None, json=None, timeout=None):
        bodies.append(json); return seq.pop(0)
    r = vr.read_receipt(img_bytes(), "k", "m", post=post, sleep=lambda s: None)
    assert r.status == "verified"
    assert "generationConfig" in bodies[0] and "generationConfig" not in bodies[1]


def test_api_key_goes_in_header_not_url_or_error_text():
    seen = {}
    def post(url, headers=None, json=None, timeout=None):
        seen.update(url=url, headers=headers); return Resp(403, {"error": {"message": "denied"}})
    r = vr.read_receipt(img_bytes(), "SECRET123", "m", post=post, sleep=lambda s: None)
    assert "SECRET123" not in seen["url"] and seen["headers"]["x-goog-api-key"] == "SECRET123"
    assert "SECRET123" not in (r.error or "")


# ------------------------------------------------------------ image prep
def test_small_image_is_not_upscaled():
    out = Image.open(io.BytesIO(vr.prepare_image(img_bytes((400, 1026)))))
    assert out.size == (400, 1026)


def test_large_image_is_downscaled_and_metadata_stripped():
    im = Image.new("RGB", (3000, 4000), (10, 10, 10))
    exif = Image.Exif(); exif[0x010F] = "SomeCamera"
    buf = io.BytesIO(); im.save(buf, format="JPEG", exif=exif)
    out = Image.open(io.BytesIO(vr.prepare_image(buf.getvalue())))
    assert max(out.size) == 1600 and not out.getexif()


def test_exif_orientation_is_applied_before_the_image_is_sent():
    """A phone photo stored sideways must reach the model upright."""
    im = Image.new("RGB", (1000, 3000), "white")
    exif = Image.Exif(); exif[0x0112] = 6          # rotate 90° on display
    buf = io.BytesIO(); im.save(buf, format="JPEG", exif=exif)
    with Image.open(io.BytesIO(vr.prepare_image(buf.getvalue()))) as out:
        assert out.size == (1600, 533)


def test_webp_input_with_jpg_name_is_accepted():
    assert vr.prepare_image(img_bytes(fmt="WEBP"))


def test_undecodable_image_is_error():
    assert vr.read_receipt(b"not an image", "k", "m").status == "error"


# ------------------------------------------------------------ hygiene
def test_module_has_no_receipt_specific_strings():
    src = pathlib.Path(vr.__file__).read_text().lower()
    for word in ("carrot", "hummus", "beets", "yogi", "whole foods", "wfm", "lvbts", "grmny"):
        assert word not in src


# --------------------------------------------------------------------------- #
# In the app: the reading arrives in the app's own shape
# --------------------------------------------------------------------------- #

class StubReader:
    """A configured reader that answers without a network call."""

    name = "stub"

    def __init__(self, result):
        self.result = result

    def read(self, image_bytes: bytes):
        return self.result


def _through_the_app(result, layout: str | None = None):
    if layout is None:
        return parse_receipt_images(
            [(PHOTO.name, PHOTO.read_bytes())], vision_reader=StubReader(result)
        )
    from tests.receipt_fixtures import render_layout

    return parse_receipt_images(
        [("whole-foods.png", render_layout(layout))], vision_reader=StubReader(result)
    )


@pytest.mark.skipif(not PHOTO.exists(), reason="photo fixture not present")
def test_the_app_receives_the_reading_in_its_own_shape():
    parsed = _through_the_app(run(GOOD))
    assert parsed["source"] == "vision"
    assert parsed["purchase_date"] is None          # blank, never today's date
    assert parsed["receipt_total"] == 14.16
    assert parsed["subtotal"] == 13.87
    assert parsed["tax_total"] == 0.29
    assert [item["ocr_total_price"] for item in parsed["items"]] == [3.29, 2.59, 4.99, 3.00]
    assert all(item["source"] == "vision" for item in parsed["items"])
    assert parsed["validation"]["ok"] is True
    assert parsed["review_fields"] == []
    assert "on_device_reading" in parsed


@pytest.mark.skipif(not PHOTO.exists(), reason="photo fixture not present")
def test_money_the_model_did_not_read_stays_blank():
    result = run(mutated(lambda d: d.update(receipt_total=None, subtotal=None,
                                            tax_total=None, receipt_cropped={"top": False,
                                                                             "bottom": True})))
    parsed = _through_the_app(result)
    assert parsed["receipt_total"] is None and parsed["subtotal"] is None
    assert parsed["tax_total"] is None
    assert "total" in parsed["missing"]


def test_a_reader_error_falls_back_to_the_on_device_pipeline():
    error = vr.VisionResult(status="error", ok=False, needs_confirmation=True,
                            error="HTTP 503")
    parsed = _through_the_app(error)
    assert "vision" not in parsed
    assert any("503" in note for note in parsed["photo_notes"])


def test_swapped_prices_are_flagged_but_never_overruled():
    """Both readers see every line; only the AI puts two prices on the wrong names.

    The arithmetic still balances, so this is the one mistake only the
    comparison can catch — and it flags the rows without changing a value or
    holding the receipt back.
    """
    swapped = mutated(lambda d: (d["items"][0].update(line_price=4.99),
                                 d["items"][2].update(line_price=3.29)))
    parsed = _through_the_app(run(swapped), layout="whole-foods")
    by_name = {item["ocr_product_name"]: item for item in parsed["items"]}
    assert by_name["GRMNY OG BABY CARROTS"]["ocr_total_price"] == 4.99   # not repaired
    assert by_name["GRMNY OG BABY CARROTS"]["needs_review"] is True
    assert by_name["WFM JALAPENO HUMMUS"]["needs_review"] is False
    info = [check for check in parsed["validation"]["checks"]
            if check["id"] == "prices_agree_with_on_device"]
    assert info and info[0]["status"] == "info"
    assert parsed["validation"]["flags"] == []      # informational only
    assert parsed["validation"]["ok"] is True


def test_reconciling_a_result_directly_still_checks_the_arithmetic():
    assert to_parsed(run(GOOD))["validation"]["ok"] is True
    broken = run(mutated(lambda d: d.update(receipt_total=15.00)))
    parsed = to_parsed(broken)
    assert parsed["validation"]["ok"] is False
    assert parsed["receipt_total"] == 15.00         # the wrong figure is kept, not fixed
