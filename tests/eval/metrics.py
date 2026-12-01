"""Metrics for the receipt evaluation harness.

Everything here works on plain dictionaries so it can be unit tested without
Tesseract: truth items, predicted items, and the printed bill.

A predicted item is ``{"name": str, "price": float, "qty": float}``; truth items
use the same shape. Matching is an optimal assignment between truth and
predictions, so a parser is not punished for printing items in another order.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from rapidfuzz.fuzz import ratio
from rapidfuzz.distance import Levenshtein


def normalise_name(text: str) -> str:
    """Lowercase letters and digits only, single spaced."""
    cleaned = "".join(
        character if character.isalnum() else " " for character in (text or "").lower()
    )
    return " ".join(cleaned.split())


def name_similarity(left: str, right: str) -> float:
    """Normalised similarity in 0..1 between two product names."""
    a, b = normalise_name(left), normalise_name(right)
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return ratio(a, b) / 100.0


def character_error_rate(truth: str, predicted: str) -> float:
    """Edit distance divided by the truth length, capped at 1."""
    a, b = normalise_name(truth), normalise_name(predicted)
    if not a:
        return 0.0 if not b else 1.0
    return min(1.0, Levenshtein.distance(a, b) / len(a))


def _hungarian(cost: list[list[float]]) -> list[int]:
    """Minimum-cost assignment for a square matrix (rows -> column index).

    A compact implementation of the O(n^3) Jonker-Volgenant style Hungarian
    method: receipts have a handful of lines, so clarity beats a dependency.
    """
    size = len(cost)
    if size == 0:
        return []
    infinity = float("inf")
    u = [0.0] * (size + 1)
    v = [0.0] * (size + 1)
    p = [0] * (size + 1)
    way = [0] * (size + 1)
    for row in range(1, size + 1):
        p[0] = row
        column = 0
        minv = [infinity] * (size + 1)
        used = [False] * (size + 1)
        while True:
            used[column] = True
            current_row = p[column]
            delta = infinity
            next_column = 0
            for candidate in range(1, size + 1):
                if used[candidate]:
                    continue
                current = cost[current_row - 1][candidate - 1] - u[current_row] - v[candidate]
                if current < minv[candidate]:
                    minv[candidate] = current
                    way[candidate] = column
                if minv[candidate] < delta:
                    delta = minv[candidate]
                    next_column = candidate
            for candidate in range(size + 1):
                if used[candidate]:
                    u[p[candidate]] += delta
                    v[candidate] -= delta
                else:
                    minv[candidate] -= delta
            column = next_column
            if p[column] == 0:
                break
        while True:
            previous = way[column]
            p[column] = p[previous]
            column = previous
            if column == 0:
                break
    assignment = [0] * size
    for column in range(1, size + 1):
        if p[column]:
            assignment[p[column] - 1] = column - 1
    return assignment


@dataclass
class Match:
    """One truth item and the prediction it was paired with (or None)."""

    truth: dict
    predicted: dict | None
    similarity: float


@dataclass
class ReceiptScore:
    """What one receipt's reading got right, and what it got wrong."""

    matches: list[Match] = field(default_factory=list)
    false_products: list[dict] = field(default_factory=list)
    total_answered: bool = False
    total_correct: bool = False
    total_confident: bool = False
    store_answered: bool = False
    store_correct: bool = False
    date_answered: bool = False
    date_correct: bool = False

    # Counters used by the aggregate table.
    name_correct: int = 0
    qty_correct: int = 0
    price_correct: int = 0
    association_correct: int = 0
    matched: int = 0
    character_errors: list[float] = field(default_factory=list)
    strict_ok: bool = False
    lenient_ok: bool = False
    wrong_values: int = 0


def _price_equal(left, right) -> bool:
    if left is None or right is None:
        return left is None and right is None
    try:
        return abs(float(left) - float(right)) <= 0.005
    except (TypeError, ValueError):
        return False


def _pair_matrix(truth_items: list[dict], predicted_items: list[dict]) -> list[list[float]]:
    """Cost matrix for the assignment: lower is better.

    A pair that cannot be the same line (price differs) or whose names are not
    recognisably the same costs a full 1.0.
    """
    matrix = []
    for truth in truth_items:
        row = []
        for predicted in predicted_items:
            similarity = name_similarity(truth.get("name", ""), predicted.get("name", ""))
            if similarity < 0.60 or not _price_equal(truth.get("price"), predicted.get("price")):
                row.append(1.0)
            else:
                # Keep it strictly below 1 so a real pair always beats a dummy.
                row.append(0.60 - 0.59 * similarity)
        matrix.append(row)
    return matrix


def score_receipt(truth: dict, parsed: dict) -> ReceiptScore:
    """Score one reading against hand-checked truth."""
    score = ReceiptScore()
    truth_items = list(truth.get("items") or [])
    predicted_items = []
    for item in parsed.get("items") or []:
        predicted_items.append({
            "name": item.get("ocr_product_name") or item.get("product") or "",
            "price": item.get("ocr_total_price", item.get("total_price")),
            "qty": item.get("quantity", 1.0),
        })

    size = max(len(truth_items), len(predicted_items))
    matrix = [row + [1.0] * (size - len(row)) for row in _pair_matrix(truth_items, predicted_items)]
    matrix += [[1.0] * size for _ in range(size - len(matrix))]
    assignment = _hungarian(matrix)

    used_predictions: set[int] = set()
    for index, truth_item in enumerate(truth_items):
        column = assignment[index] if index < len(assignment) else -1
        if 0 <= column < len(predicted_items) and matrix[index][column] < 1.0:
            predicted = predicted_items[column]
            used_predictions.add(column)
            similarity = name_similarity(truth_item.get("name", ""), predicted["name"])
            score.matches.append(Match(truth_item, predicted, similarity))
            score.matched += 1
            if similarity >= 0.80:
                score.name_correct += 1
            score.character_errors.append(
                character_error_rate(truth_item.get("name", ""), predicted["name"])
            )
            if abs(float(truth_item.get("qty") or 1) - float(predicted.get("qty") or 1)) <= 0.001:
                score.qty_correct += 1
            if _price_equal(truth_item.get("price"), predicted.get("price")):
                score.price_correct += 1
        else:
            score.matches.append(Match(truth_item, None, 0.0))

    # Product-price association is a separate question from matching: does the
    # line whose name best fits this product carry this product's price? A swap
    # between two correctly-read names is invisible to the assignment above, so
    # it is measured on its own.
    for truth_item in truth_items:
        best, best_similarity = None, 0.0
        for predicted in predicted_items:
            similarity = name_similarity(truth_item.get("name", ""), predicted.get("name", ""))
            if similarity > best_similarity:
                best, best_similarity = predicted, similarity
        if best is not None and best_similarity >= 0.60 and _price_equal(
            truth_item.get("price"), best.get("price")
        ):
            score.association_correct += 1

    score.false_products = [
        predicted for index, predicted in enumerate(predicted_items)
        if index not in used_predictions
    ]

    score.total_answered = parsed.get("receipt_total") is not None
    score.total_correct = score.total_answered and _price_equal(
        truth.get("total"), parsed.get("receipt_total")
    )
    level = ((parsed.get("confidence") or {}).get("total") or {}).get("level")
    score.total_confident = score.total_answered and level in {"high", "medium"}

    predicted_store = (parsed.get("store_name") or "").strip()
    score.store_answered = bool(predicted_store)
    score.store_correct = score.store_answered and (
        name_similarity(predicted_store, truth.get("store") or "") >= 0.80
    )

    predicted_date = parsed.get("purchase_date")
    truth_date = truth.get("date")
    score.date_answered = predicted_date is not None
    score.date_correct = score.date_answered and truth_date is not None and str(
        predicted_date
    ) == str(truth_date)
    date_abstained = predicted_date is None and truth_date is None

    wrong = (
        (score.total_answered and not score.total_correct)
        + (score.store_answered and not score.store_correct)
        + (score.date_answered and not score.date_correct)
        + len(score.false_products)
        + sum(1 for match in score.matches if match.predicted is None)
    )
    score.wrong_values = wrong

    score.strict_ok = (
        wrong == 0
        and score.price_correct == len(truth_items)
        and score.name_correct == len(truth_items)
        and (score.total_correct or not score.total_answered)
        and (date_abstained or score.date_correct)
        and (score.store_correct or not score.store_answered)
    )
    score.lenient_ok = (
        score.price_correct == len(truth_items)
        and score.name_correct == len(truth_items)
        and score.total_correct
    )
    return score


def _safe_ratio(numerator: float, denominator: float) -> float | None:
    if denominator == 0:
        return None
    return numerator / denominator


def aggregate(scores: list[ReceiptScore], truth_count: list[int],
              predicted_count: list[int]) -> dict:
    """Turn per-receipt scores into the row of the condition table."""
    total_truth = sum(truth_count)
    matched = sum(score.matched for score in scores)
    answered_totals = [score for score in scores if score.total_answered]
    silent_wrong = sum(
        1 for score in scores
        if score.total_answered and score.total_confident and not score.total_correct
    )
    return {
        "receipts": len(scores),
        "name_accuracy": _safe_ratio(sum(score.name_correct for score in scores), matched),
        "character_error_rate": (
            sum(sum(score.character_errors) for score in scores)
            / max(1, sum(len(score.character_errors) for score in scores))
        ),
        "quantity_accuracy": _safe_ratio(sum(score.qty_correct for score in scores), matched),
        "line_price_accuracy": _safe_ratio(sum(score.price_correct for score in scores), total_truth),
        "association": _safe_ratio(sum(score.association_correct for score in scores), total_truth),
        "false_product_rate": _safe_ratio(
            sum(len(score.false_products) for score in scores), sum(predicted_count)
        ),
        "missed_item_rate": _safe_ratio(
            sum(1 for score in scores for match in score.matches if match.predicted is None),
            total_truth,
        ),
        "total_precision": _safe_ratio(
            sum(1 for score in answered_totals if score.total_correct), len(answered_totals)
        ),
        "total_coverage": _safe_ratio(len(answered_totals), len(scores)),
        "silent_wrong_total": _safe_ratio(silent_wrong, len(scores)),
        "store_accuracy": _safe_ratio(
            sum(1 for score in scores if score.store_correct), len(scores)
        ),
        "date_accuracy": _safe_ratio(
            sum(1 for score in scores if score.date_correct), len(scores)
        ),
        "strict_success": _safe_ratio(sum(1 for score in scores if score.strict_ok), len(scores)),
        "lenient_success": _safe_ratio(sum(1 for score in scores if score.lenient_ok), len(scores)),
    }


def format_metric(value) -> str:
    if value is None:
        return "—"
    if isinstance(value, int):
        return str(value)
    return f"{value * 100:.1f}%"


def markdown_table(rows: list[tuple[str, dict]]) -> str:
    """One markdown table for a condition set, metrics as percentages."""
    columns = [
        ("name_accuracy", "Names"),
        ("character_error_rate", "CER"),
        ("quantity_accuracy", "Qty"),
        ("line_price_accuracy", "Line price"),
        ("association", "Assoc."),
        ("false_product_rate", "False prod."),
        ("missed_item_rate", "Missed"),
        ("total_precision", "Total prec."),
        ("total_coverage", "Total cov."),
        ("silent_wrong_total", "Silent wrong"),
        ("store_accuracy", "Store"),
        ("date_accuracy", "Date"),
        ("strict_success", "Strict"),
        ("lenient_success", "Lenient"),
    ]
    header = "| Condition | Receipts | " + " | ".join(label for _, label in columns) + " |"
    rule = "| --- | --- | " + " | ".join("---" for _ in columns) + " |"
    lines = [header, rule]
    for condition, row in rows:
        cells = [format_metric(row.get(key)) for key, _ in columns]
        lines.append(f"| {condition} | {row.get('receipts', 0)} | " + " | ".join(cells) + " |")
    return "\n".join(lines)
