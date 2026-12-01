"""The harness must not lie: matching, association and abstention are scored."""
from tests.eval import metrics


def _parsed(items, **fields):
    parsed = {
        "items": [
            {"ocr_product_name": name, "ocr_total_price": price, "quantity": qty}
            for name, price, qty in items
        ],
        "receipt_total": fields.get("total"),
        "store_name": fields.get("store", ""),
        "purchase_date": fields.get("date"),
        "confidence": {"total": {"level": fields.get("level", "high")}},
    }
    return parsed


TRUTH = {
    "store": "WHOLE FOODS MARKET",
    "date": "2026-11-22",
    "items": [
        {"name": "ORG BABY CARROTS", "qty": 1, "price": 3.29},
        {"name": "SWEETFIRE BEETS", "qty": 1, "price": 4.99},
    ],
    "total": 8.28,
}


def test_a_perfect_read_scores_one():
    parsed = _parsed(
        [("ORG BABY CARROTS", 3.29, 1), ("SWEETFIRE BEETS", 4.99, 1)],
        total=8.28, store="Whole Foods Market", date="2026-11-22",
    )
    score = metrics.score_receipt(TRUTH, parsed)
    assert score.price_correct == 2
    assert score.name_correct == 2
    assert score.association_correct == 2
    assert score.false_products == []
    assert score.strict_ok is True
    assert score.lenient_ok is True


def test_items_in_another_order_are_still_matched():
    parsed = _parsed(
        [("SWEETFIRE BEETS", 4.99, 1), ("ORG BABY CARROTS", 3.29, 1)],
        total=8.28, store="WHOLE FOODS MARKET", date="2026-11-22",
    )
    score = metrics.score_receipt(TRUTH, parsed)
    assert score.name_correct == 2
    assert score.price_correct == 2


def test_a_swapped_price_is_not_an_association():
    parsed = _parsed(
        [("ORG BABY CARROTS", 4.99, 1), ("SWEETFIRE BEETS", 3.29, 1)],
        total=8.28, store="WHOLE FOODS MARKET", date="2026-11-22",
    )
    score = metrics.score_receipt(TRUTH, parsed)
    # Both names are read, but no line carries its own price: no association
    # and no line-price credit.
    assert score.name_correct == 0 or score.association_correct == 0
    assert score.association_correct == 0
    assert score.price_correct == 0
    assert score.lenient_ok is False


def test_an_extra_product_is_a_false_product():
    parsed = _parsed(
        [("ORG BABY CARROTS", 3.29, 1), ("SWEETFIRE BEETS", 4.99, 1),
         ("2 FOR", 3.00, 1)],
        total=8.28, store="WHOLE FOODS MARKET", date="2026-11-22",
    )
    score = metrics.score_receipt(TRUTH, parsed)
    assert [item["name"] for item in score.false_products] == ["2 FOR"]
    assert score.strict_ok is False


def test_a_missed_item_is_counted_not_hidden():
    parsed = _parsed(
        [("ORG BABY CARROTS", 3.29, 1)],
        total=3.29, store="WHOLE FOODS MARKET", date="2026-11-22",
    )
    score = metrics.score_receipt(TRUTH, parsed)
    assert score.matched == 1
    assert sum(1 for match in score.matches if match.predicted is None) == 1
    row = metrics.aggregate([score], [2], [1])
    assert row["missed_item_rate"] == 0.5
    assert row["line_price_accuracy"] == 0.5


def test_a_silent_wrong_total_is_counted_apart_from_an_abstention():
    wrong = _parsed([("ORG BABY CARROTS", 3.29, 1)], total=90.23,
                    store="WHOLE FOODS MARKET", date="2026-11-22", level="high")
    abstained = _parsed([("ORG BABY CARROTS", 3.29, 1)], total=None,
                        store="WHOLE FOODS MARKET", date="2026-11-22", level="low")
    row = metrics.aggregate([metrics.score_receipt(TRUTH, wrong),
                             metrics.score_receipt(TRUTH, abstained)], [2, 2], [1, 1])
    assert row["total_precision"] == 0.0
    assert row["total_coverage"] == 0.5
    assert row["silent_wrong_total"] == 0.5


def test_a_missing_date_is_an_abstention_not_a_guess():
    parsed = _parsed(
        [("ORG BABY CARROTS", 3.29, 1), ("SWEETFIRE BEETS", 4.99, 1)],
        total=8.28, store="WHOLE FOODS MARKET", date=None,
    )
    score = metrics.score_receipt(TRUTH, parsed)
    assert score.date_answered is False
    assert score.date_correct is False
    # Nothing wrong was written, but a date the paper carries is still missing:
    # strict success is reserved for a complete, correct reading.
    assert score.wrong_values == 0
    assert score.strict_ok is False


def test_name_similarity_tolerates_a_damaged_letter():
    assert metrics.name_similarity("SWEETFIRE BEETS", "SWEETPE BEETS") > 0.6
    assert metrics.name_similarity("ORG BABY CARROTS", "YOGI DETOX TEA") < 0.5
    assert metrics.name_similarity("AASHIRVAAD ATTA 5 KG", "TOOR DAL 1 KG") < 0.6
    assert metrics.character_error_rate("MILK", "MILK") == 0.0
