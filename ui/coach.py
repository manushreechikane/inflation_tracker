"""A coach that turns the basket into a plan you can actually follow.

No API key, no network: every answer is computed from this account's receipts
and budget, so the numbers in the plan are the same numbers on the charts.
Replies are shaped the way a good assistant writes them — a direct answer
first, then the evidence, then one concrete next step — and follow-ups like
"elaborate" go deeper into whatever was just discussed.
"""
from __future__ import annotations

import re

import streamlit as st

import pandas as pd

from config.constants import SUPPORTED_COUNTRIES
from modules.analytics.analytics import (
    basket_change,
    cpi_rebased,
    cpi_series_options,
    personal_inflation,
    shrinkflation,
    spend_by_month,
    store_spread,
)
from ui import auth, data, theme


WEEKS_PER_MONTH = 4.33

MONTH_NAMES = {
    "Jan": "January", "Feb": "February", "Mar": "March", "Apr": "April",
    "May": "May", "Jun": "June", "Jul": "July", "Aug": "August",
    "Sep": "September", "Oct": "October", "Nov": "November", "Dec": "December",
}


# --------------------------------------------------------------------------- #
# Context and reasoning
# --------------------------------------------------------------------------- #

def build_context(months: int | None = None) -> dict:
    history = data.history(months)
    user = auth.current_user() or {}
    ctx: dict = {
        "name": (user.get("name") or "there").split()[0],
        "currency": user.get("currency") or "INR",
        "budget": user.get("monthly_budget"),
        "goal": user.get("goal"),
        "household": user.get("household_size") or 1,
        "receipts": data.receipt_count(),
        "months": months or 12,
        "empty": history.empty,
    }
    if history.empty:
        return ctx

    inflation = personal_inflation(history)
    monthly = spend_by_month(history)

    # This calendar month is still being shopped, so compare against the last
    # month that is actually finished — otherwise a single early receipt looks
    # like a sudden drop in spending.
    today_month = str(pd.Timestamp.today().to_period("M"))
    complete = monthly[monthly["month"] < today_month] if len(monthly) > 1 else monthly
    reference = complete.iloc[-1] if not complete.empty else monthly.iloc[-1]
    flags = shrinkflation(history)
    spread = store_spread(history)
    cpi, is_sample = data.cpi_frame(
        st.session_state.get("country") or user.get("country") or "IN"
    )
    first_month = None
    if not history.empty:
        first_month = history["purchase_date"].dt.to_period("M").astype(str).min()
    series = cpi_series_options(cpi)
    series_id = next((sid for sid, label in series if "all items" in label.lower()),
                     series[0][0] if series else None)
    official = cpi_rebased(cpi, first_month, series_id) if first_month else None

    by_product = (
        history.groupby("product", as_index=False)["total_price"].sum()
        .sort_values("total_price", ascending=False)
    )
    spend_total = float(by_product["total_price"].sum())
    top_products = [
        {
            "product": row.product,
            "spend": float(row.total_price),
            "share": 100 * float(row.total_price) / spend_total if spend_total else 0.0,
        }
        for row in by_product.head(3).itertuples()
    ]
    dates = pd.to_datetime(history["purchase_date"])
    latest_date = dates.max()
    last_week = float(
        history.loc[dates > latest_date - pd.Timedelta(days=7), "total_price"].sum()
    )

    ctx.update({
        "history": history,
        "inflation": inflation,
        "spend": monthly,
        "shrink": flags[flags["flagged"]] if not flags.empty else flags,
        "spread": spread,
        "change": basket_change(inflation),
        "official": (
            round(float(official.iloc[-1]["index"]) - 100, 1)
            if official is not None and not official.empty else None
        ),
        "is_sample": is_sample,
        "products": int(history["product"].nunique()),
        "first_month": first_month,
        "last_month": str(reference["month"]) if not monthly.empty else "",
        "last_month_spend": float(reference["spend"]) if not monthly.empty else 0.0,
        "avg_monthly_spend": float(monthly["spend"].mean()) if not monthly.empty else 0.0,
        "months_tracked": int(history["purchase_date"].dt.to_period("M").nunique()),
        "total_spend": spend_total,
        "top_products": top_products,
        "latest_date": latest_date.date().isoformat(),
        "last_week_spend": last_week,
    })
    return ctx


# --------------------------------------------------------------------------- #
# Writing helpers
# --------------------------------------------------------------------------- #

def _money(ctx: dict, value, decimals: int = 0) -> str:
    return theme.money(value, decimals=decimals, currency=ctx.get("currency"))


def _weekly_cap(budget: float) -> float:
    return round(budget / WEEKS_PER_MONTH / 50) * 50


def _unit_of(label: str) -> str:
    """'100 g' -> 'g', so a pack change reads '400 g → 375 g'."""
    parts = str(label).split()
    return parts[-1] if parts else "g"


def _reply(*parts: str) -> str:
    return "\n\n".join(part.strip() for part in parts if part and part.strip())


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- {item}" for item in items)


def _steps(items: list[str]) -> str:
    return "\n".join(f"{index}. {item}" for index, item in enumerate(items, start=1))


def _month_name(period: str, fallback: str = "Last month") -> str:
    if not period:
        return fallback
    label = theme.month_label(period)
    return MONTH_NAMES.get(label.split()[0], label)


def _has(text: str, words) -> bool:
    """Whole-word matching: 'explain' must not trip the 'plan' branch."""
    for word in words:
        if " " in word:
            if word in text:
                return True
        elif re.search(rf"\b{re.escape(word)}\b", text):
            return True
    return False


def _pace(ctx: dict, amount: float | None = None) -> float:
    return (ctx.get("last_month_spend") if amount is None else amount) / WEEKS_PER_MONTH


# --------------------------------------------------------------------------- #
# Topics
# --------------------------------------------------------------------------- #

def _empty(ctx: dict) -> str:
    return _reply(
        "**There is nothing in the basket yet**, so anything I said would be invented.",
        _bullets([
            "Add a receipt on **Add a receipt** — a photo or a few manual lines is enough.",
            "Load the sample basket from **Data** if you want to see the coach working first.",
        ]),
        "Once there is a price or two, ask me again and I will work from your numbers.",
    )


def _summary(ctx: dict, deep: bool = False) -> str:
    budget = ctx.get("budget")
    last = ctx.get("last_month_spend") or 0.0
    avg = ctx.get("avg_monthly_spend") or 0.0
    total = ctx.get("total_spend") or 0.0
    month = _month_name(ctx.get("last_month"))
    household = max(int(ctx.get("household") or 1), 1)

    totals = [
        f"**{ctx['receipts']} receipts** across **{ctx.get('months_tracked', 0)} months** "
        f"of prices, covering **{ctx.get('products', 0)} products**",
        f"**{_money(ctx, total)}** spent in total — about "
        f"**{_money(ctx, avg)} a month** on average",
    ]

    month_lines = [f"Spent **{_money(ctx, last)}** in {month}"]
    week_lines = []
    if budget:
        budget = float(budget)
        gap = budget - last
        month_lines += [
            f"Budget **{_money(ctx, budget)}** — you finished "
            f"**{_money(ctx, abs(gap))} {'under' if gap >= 0 else 'over'}**",
            f"That is **{100 * last / budget:.0f}%** of the budget used"
            if budget else "",
        ]
        cap = _weekly_cap(budget)
        week_lines = [
            f"A **{_money(ctx, budget)}** month is **{_money(ctx, cap)} a week** "
            f"({_money(ctx, budget)} ÷ {WEEKS_PER_MONTH})",
            f"Your {month} pace was **{_money(ctx, _pace(ctx))} a week**",
            (
                f"Between the two, you have about **{_money(ctx, max(cap - _pace(ctx), 0))} "
                "of slack a week**"
                if gap >= 0 else
                f"You would need to cut about **{_money(ctx, max(_pace(ctx) - cap, 0))} "
                "a week** to get back inside"
            ),
            f"Divided by {household} {'person' if household == 1 else 'people'}, "
            f"that is roughly **{_money(ctx, cap / household)} a week each**",
        ]
    else:
        month_lines += [
            f"No monthly budget set — spending is running at **{_money(ctx, avg)} a month**",
            f"A number near **{_money(ctx, round(avg * 1.05 / 100) * 100)}** would give "
            "the plan something to measure against",
        ]

    movers = ""
    inflation = ctx.get("inflation")
    if inflation is not None and not inflation.empty:
        rows = [
            f"**{row['product']}** {row['change_pct']:+.1f}% "
            f"({_money(ctx, row['base_price'])} → {_money(ctx, row['latest_price'])})"
            for _, row in inflation.head(3).iterrows()
        ]
        movers = "#### What is moving\n" + _bullets(rows)

    if deep:
        top = ctx.get("top_products") or []
        parts = [
            f"**Going deeper, {ctx['name']}.**",
        ]
        if budget:
            cap = _weekly_cap(float(budget))
            parts += [
                f"The short version first: {month} cost **{_money(ctx, last)}**, which is "
                f"**{100 * last / float(budget):.0f}%** of your {_money(ctx, float(budget))} "
                f"budget at about **{_money(ctx, _pace(ctx))} a week** — against a "
                f"**{_money(ctx, cap)}** weekly cap.",
                "#### Where the money actually goes\n" + _bullets([
                    f"**{item['product']}** — {_money(ctx, item['spend'])} "
                    f"({item['share']:.0f}% of everything you have spent)"
                    for item in top
                ]) if top else "",
                "#### What the price moves mean for the cap\n" + _bullets([
                    f"**{row['product']}** is {row['change_pct']:+.1f}% — at your usual "
                    f"quantities that is about "
                    f"{_money(ctx, float(row['spend']) / max(ctx.get('months_tracked') or 1, 1))} "
                    "a month"
                    for _, row in inflation.head(3).iterrows()
                ]) if inflation is not None and not inflation.empty else "",
                "#### What I would do with those weekly numbers\n" + _steps([
                    f"Set the **{_money(ctx, cap)}** weekly cap before the first shop, not "
                    "after the month ends.",
                    "Check the shelf price on your three fastest risers before you fill "
                    "the trolley — they are doing most of the damage.",
                    "Log every receipt for two weeks; a weekly average from six receipts "
                    "is far more useful than one big monthly shop.",
                ]),
            ]
        else:
            parts += [
                f"The short version first: **{ctx['receipts']} receipts** over "
                f"**{ctx.get('months_tracked', 0)} months**, about "
                f"**{_money(ctx, avg)} a month**.",
                "#### Where the money actually goes\n" + _bullets([
                    f"**{item['product']}** — {_money(ctx, item['spend'])} "
                    f"({item['share']:.0f}% of everything you have spent)"
                    for item in top
                ]) if top else "",
                "#### What I would do next\n" + _steps([
                    f"Set a monthly budget near **"
                    f"{_money(ctx, round(avg * 1.05 / 100) * 100)}** so there is a line "
                    "to measure against.",
                    "Log two receipts a week for a month — that is enough to build a "
                    "weekly average you can trust.",
                ]),
            ]
        return _reply(
            *parts,
            "Want the numbered plan built on top of this?",
        )

    parts = [
        f"**Here is the whole picture, {ctx['name']}.**",
        "#### Your basket\n" + _bullets([line for line in totals if line]),
        f"#### {month}\n" + _bullets([line for line in month_lines if line]),
    ]
    if week_lines:
        parts.append("#### Week by week\n" + _bullets(week_lines))
    if movers:
        parts.append(movers)

    return _reply(
        *parts,
        f"Want me to turn this into a plan against the "
        f"{_money(ctx, _weekly_cap(float(budget)))} weekly cap, or name the products "
        "costing you the most?" if budget else
        "Want me to build a plan from these numbers, or point at the products moving fastest?",
    )


def build_plan(ctx: dict) -> str:
    """A short, specific plan, computed from the basket and the budget."""
    budget = ctx.get("budget")
    if ctx.get("empty"):
        return _empty(ctx)

    lines: list[str] = []
    name = ctx["name"]
    last = ctx.get("last_month_spend") or 0.0
    avg = ctx.get("avg_monthly_spend") or 0.0

    when = _month_name(ctx.get("last_month") or "") if ctx.get("last_month") else ""
    when = when or "Your last full month"
    if budget:
        cap = _weekly_cap(float(budget))
        if last > budget:
            lines.append(
                f"**Close the gap.** {when} came to {_money(ctx, last)} against a "
                f"budget of {_money(ctx, budget)} — {_money(ctx, last - budget)} over. "
                f"A weekly cap of {_money(ctx, cap)} gets you back inside."
            )
        else:
            lines.append(
                f"**Keep the rhythm.** {when} came to {_money(ctx, last)} against a "
                f"budget of {_money(ctx, budget)}, so you have {_money(ctx, budget - last)} "
                f"of room. A weekly cap of {_money(ctx, cap)} keeps it that way."
            )
    else:
        suggested = round(avg * 1.05 / 100) * 100 if avg else 0
        lines.append(
            f"**Set a number.** You are spending about {_money(ctx, avg)} a month. "
            f"Setting a budget near {_money(ctx, suggested)} in your profile gives the plan "
            "something to measure against."
        )

    inflation = ctx.get("inflation")
    if inflation is not None and not inflation.empty:
        top = inflation.head(3)
        detail = " · ".join(
            f"{row['product']} {row['change_pct']:+.1f}%" for _, row in top.iterrows()
        )
        lines.append(
            f"**Watch three lines.** {detail}. These are the products moving fastest "
            "in your own basket, not the national average."
        )
        worst = top.iloc[0]
        monthly_cost = (float(worst["spend"]) / max(ctx.get("months_tracked") or 1, 1))
        if monthly_cost:
            lines.append(
                f"**Put a number on it.** {worst['product']} costs you about "
                f"{_money(ctx, monthly_cost)} a month at your usual quantities. One cheaper "
                "pack or one skipped purchase there is worth more than trimming five small ones."
            )

    shrink = ctx.get("shrink")
    if shrink is not None and not shrink.empty:
        row = shrink.iloc[0]
        unit = _unit_of(row["unit_label"])
        lines.append(
            f"**Check the pack, not just the price.** {row['product']} went "
            f"{row['base_size']:g} {unit} → {row['latest_size']:g} {unit} while the "
            f"shelf price moved {row['price_change_pct']:+.0f}% — per {row['unit_label']} it "
            f"is {row['per_unit_change_pct']:+.0f}%."
        )

    spread = ctx.get("spread")
    if spread is not None and not spread.empty:
        row = spread.sort_values("vs_cheapest_pct", ascending=False).iloc[0]
        if float(row["vs_cheapest_pct"]) > 1:
            lines.append(
                f"**Same item, different shelf.** {row['product']} was "
                f"{row['vs_cheapest_pct']:+.0f}% dearer at {row['store_name']} than the "
                "cheapest store in your receipts."
            )

    goal = ctx.get("goal")
    closing = (
        f"That is the plan against your goal — *{goal}*."
        if goal else "Two receipts a month is enough to keep this plan honest."
    )
    return _reply(
        f"**{name}, here is the plan I would run.**",
        _steps(lines),
        closing,
        "Want me to go deeper on any of those steps?",
    )


def _budget(ctx: dict, deep: bool = False) -> str:
    budget = ctx.get("budget")
    last = ctx.get("last_month_spend") or 0.0
    when = _month_name(ctx.get("last_month"))
    if not budget:
        return _reply(
            f"**You have not set a budget yet**, so there is no line to measure against.",
            _bullets([
                f"Your {when} spend was **{_money(ctx, last)}**",
                f"That is roughly **{_money(ctx, _pace(ctx))} a week** and "
                f"**{_money(ctx, ctx.get('avg_monthly_spend') or 0)} a month** on average",
            ]),
            "Set a monthly number in **You → Household & budget** and ask me again — "
            "then I can plan against it.",
        )

    budget = float(budget)
    gap = budget - last
    cap = _weekly_cap(budget)
    pace = _pace(ctx)
    verdict = "inside" if gap >= 0 else "over"
    direction = "under" if gap >= 0 else "over"

    lines = [
        f"{when} came to **{_money(ctx, last)}** against a budget of "
        f"**{_money(ctx, budget)}**",
        f"You finished **{_money(ctx, abs(gap))} {direction} it** "
        f"({100 * last / budget:.0f}% of the budget used)",
        f"On that pace you were spending **{_money(ctx, pace)} a week**; the cap I would "
        f"aim for is **{_money(ctx, cap)} a week**",
    ]
    if gap >= 0:
        lines.append(
            f"That leaves **{_money(ctx, max(cap - pace, 0))} a week** of slack — "
            "enough to absorb a price rise without touching the total"
        )
    else:
        lines.append(
            f"To get back inside you need to cut about **{_money(ctx, max(pace - cap, 0))} "
            "a week**, or roughly "
            f"**{_money(ctx, max(pace - cap, 0) / 7)} a day**"
        )

    if deep:
        parts = [
            f"**Deeper on the budget, {ctx['name']}.**",
            f"{when} was **{_money(ctx, last)}** of **{_money(ctx, budget)}** — "
            f"**{_money(ctx, abs(gap))} {direction}** and "
            f"**{_money(ctx, max(cap - pace, 0)) if gap >= 0 else _money(ctx, max(pace - cap, 0))} "
            f"{'of slack' if gap >= 0 else 'to cut'} a week**.",
        ]
    else:
        parts = [
            f"**You are {verdict} budget, {ctx['name']}.**",
            "#### The maths\n" + _bullets(lines),
        ]

    if deep:
        parts.append(
            "#### Where the cap lands\n" + _bullets([
                f"**{_money(ctx, cap)} a week** is "
                f"**{_money(ctx, cap / 7)} a day** and "
                f"**{_money(ctx, cap / max(int(ctx.get('household') or 1), 1))} a week "
                "per person**",
                f"Your last seven days of receipts total **{_money(ctx, ctx.get('last_week_spend') or 0)}**",
                "Big monthly shops hide a lot: split the cap into four weeks and treat "
                "week four as the check, not the surprise",
            ])
        )
        inflation = ctx.get("inflation")
        if inflation is not None and not inflation.empty:
            row = inflation.iloc[0]
            parts.append(
                "#### What is testing it\n" + _bullets([
                    f"**{row['product']}** is up {row['change_pct']:+.1f}% since "
                    f"{_month_name(ctx.get('first_month') or '')} — the single biggest "
                    "drain in your basket",
                    "A cheaper pack or a second store on your top three items usually "
                    "frees more than cutting small extras",
                ])
            )

    return _reply(
        *parts,
        "Want me to build the plan around that weekly cap, or list the products that "
        "would close the gap fastest?",
    )


def _plan_detail(ctx: dict) -> str:
    """The plan, then the reasoning and the week-by-week version of it."""
    budget = ctx.get("budget")
    last = ctx.get("last_month_spend") or 0.0
    weeks = [
        "**Week 1 — reset.** Do one main shop, not three top-ups; note the shelf price "
        "of your three fastest risers before you pay.",
        "**Week 2 — check.** Compare the receipt with week 1. If the basket total moved "
        "more than a few percent, it is price, not quantity.",
        "**Week 3 — swap.** Move the single most expensive repeat item to the cheapest "
        "store in your receipts, and only that item.",
        "**Week 4 — settle.** Whatever is left is your real cushion. A month that finishes "
        "under the cap twice is a habit, not luck.",
    ]
    parts = [f"**{ctx['name']}, here is the reasoning behind the plan.**"]
    if budget:
        cap = _weekly_cap(float(budget))
        parts.append(
            "#### Why the weekly cap\n" + _bullets([
                f"{_money(ctx, float(budget))} ÷ {WEEKS_PER_MONTH} weeks = "
                f"**{_money(ctx, cap)}** a week",
                f"Your {_month_name(ctx.get('last_month'))} pace was "
                f"**{_money(ctx, _pace(ctx))} a week**",
                "A weekly check catches a bad month in week 2 instead of week 5",
            ])
        )
    parts.append("#### Running it week by week\n" + _steps(weeks))
    if last:
        parts.append(
            "#### What would change this\n" + _bullets([
                f"Spending above **{_money(ctx, last)}** in a month with no price rise "
                "means quantities went up, not prices",
                "A second month under the cap is the point where I would stop calling it a plan",
            ])
        )
    return _reply(*parts, "Ask me about any week and I will tie it back to your receipts.")


def _movers(ctx: dict, deep: bool = False) -> str:
    inflation = ctx.get("inflation")
    if inflation is None or inflation.empty:
        return _reply(
            "**No product has two recorded prices yet**, so there is no change to report.",
            "Log the same product twice — even a week apart — and I can show the movement.",
        )

    change = ctx.get("change")
    first = _month_name(ctx.get("first_month") or "")
    latest = _month_name(ctx.get("last_month") or "")
    top = inflation.head(4)
    rows = [
        f"**{row['product']}** {row['change_pct']:+.1f}% — "
        f"{_money(ctx, row['base_price'])} → {_money(ctx, row['latest_price'])}"
        for _, row in top.iterrows()
    ]

    lead = (
        f"**Your basket is {change:+.1f}% since {first}.**" if change is not None
        else "**Here is what moved.**"
    )
    parts = [
        lead,
        f"Over {ctx.get('months_tracked', 0)} months to {latest}, these are the products "
        "moving fastest in your own receipts:",
        _bullets(rows),
    ]

    if deep:
        worst = top.iloc[0]
        months = max(ctx.get("months_tracked") or 1, 1)
        monthly = float(worst["spend"]) / months
        parts.append(
            "#### What that costs you\n" + _bullets([
                f"**{worst['product']}** takes about **{_money(ctx, monthly)} a month** at "
                "your usual quantities",
                f"It carries **{worst['weight_pct']:.0f}%** of your basket weight, so it "
                "moves the headline number more than the smaller items do",
                "The other risers matter less individually, but together they are why "
                "your basket beats the official average",
            ])
        )
        parts.append(
            "#### Why this is not the national number\n" + _bullets([
                "Official CPI is a fixed national basket; yours is whatever you actually buy",
                "Weighting is by your spend, so a product you buy often moves your index more",
                "Price per unit is used where pack sizes changed, so shrinkflation is not "
                "mistaken for a flat price",
            ])
        )

    return _reply(
        *parts,
        "Want the plan built around the top riser, or a check on whether a cheaper store "
        "covers the difference?",
    )


def _cpi(ctx: dict, deep: bool = False) -> str:
    change, official = ctx.get("change"), ctx.get("official")
    if change is None:
        return _reply(
            "**One month of receipts is a starting point, not a trend.**",
            "Log a second month and I can put your basket next to the official series.",
        )
    first = _month_name(ctx.get("first_month") or "")
    if official is None:
        return _reply(
            f"**Your basket is {change:+.1f}% since {first}.**",
            "No official series is loaded for your country, so there is nothing to compare "
            "it with yet.",
        )

    gap = change - official
    relation = "above" if gap > 0 else "below"
    lines = [
        f"Your basket: **{change:+.1f}%** since {first}",
        f"Official CPI, same months: **{official:+.1f}%**",
        f"Difference: **{abs(gap):.1f} points {relation}** the official average",
    ]
    parts = [
        f"**You are running {abs(gap):.1f} points {relation} official inflation.**",
        "#### Side by side\n" + _bullets(lines),
    ]

    if ctx.get("is_sample"):
        parts.append(
            "> The CPI series in this build is a labelled sample, not a live release."
        )

    if deep:
        parts.append(
            "#### Why the two can differ without either being wrong\n" + _bullets([
                "CPI is a national basket with fixed weights; yours is the mix you actually buy",
                "Your index weights each product by your spend, so a favourite that jumped "
                "pulls your number harder",
                "Per-unit pricing is used where pack sizes moved, which CPI also does on a "
                "much larger sample",
                "The gap is a weighting difference, not a mistake in either calculation",
            ])
        )

    return _reply(
        *parts,
        "Want me to break down which products create that gap, or turn it into a plan?",
    )


def _store(ctx: dict, deep: bool = False) -> str:
    spread = ctx.get("spread")
    if spread is None or spread.empty:
        return _reply(
            "**No product shows up at two stores yet**, so there is no spread to report.",
            "Buy the same item somewhere else once and I can compare the shelves for you.",
        )
    rows = [
        f"**{row['product']}** at {row['store_name']}: "
        f"{_money(ctx, row['latest_price'])} ({row['vs_cheapest_pct']:+.0f}% vs. cheapest)"
        for _, row in spread.sort_values("vs_cheapest_pct", ascending=False).head(5).iterrows()
    ]
    parts = [
        "**Same product, different shelf.**",
        _bullets(rows),
    ]
    if deep:
        row = spread.sort_values("vs_cheapest_pct", ascending=False).iloc[0]
        parts.append(
            "#### What to do with it\n" + _bullets([
                f"Buying **{row['product']}** at the cheapest store in your receipts saves "
                f"about **{_money(ctx, float(row['latest_price']) * float(row['vs_cheapest_pct']) / 100)}** "
                "a pack",
                "The gap is usually worth a detour only on the items you buy every week",
                "Check the pack size before switching — a cheaper shelf can be a smaller pack",
            ])
        )
    return _reply(
        *parts,
        "Want me to check which products are cheapest where, or build the plan?",
    )


def _shrink(ctx: dict, deep: bool = False) -> str:
    shrink = ctx.get("shrink")
    if shrink is None or shrink.empty:
        return _reply(
            "**No pack-size change in your receipts yet.**",
            "Nothing shrank without the shelf price noticing — which is good news.",
        )
    row = shrink.iloc[0]
    unit = _unit_of(row["unit_label"])
    parts = [
        f"**{row['product']} shrank.**",
        _bullets([
            f"Pack: **{row['base_size']:g} {unit} → {row['latest_size']:g} {unit}**",
            f"Shelf price: **{row['price_change_pct']:+.0f}%**",
            f"Price per {row['unit_label']}: **{row['per_unit_change_pct']:+.0f}%** — "
            "the number the sticker hides",
        ]),
    ]
    if len(shrink) > 1:
        parts.append(
            "#### Also shrinking\n" + _bullets([
                f"**{item['product']}** {item['base_size']:g} → {item['latest_size']:g} "
                f"{_unit_of(item['unit_label'])} ({item['per_unit_change_pct']:+.0f}% per unit)"
                for _, item in shrink.iloc[1:4].iterrows()
            ])
        )
    if deep:
        parts.append(
            "#### How to spot it next time\n" + _bullets([
                "Compare price per 100 g / 100 ml, not the pack price",
                "A pack that looks the same can hold 5–10% less",
                "The charts on **My basket** price per unit for exactly this reason",
            ])
        )
    return _reply(
        *parts,
        "Want me to check the rest of your basket for the same trick?",
    )


def _spend(ctx: dict, deep: bool = False) -> str:
    monthly = ctx.get("spend")
    if monthly is None or monthly.empty:
        return _reply("**No spending recorded yet.**")
    rows = [
        f"**{theme.month_label(row['month'])}** — {_money(ctx, row['spend'])}"
        for _, row in monthly.tail(5).iterrows()
    ]
    parts = [
        f"**You have logged {_money(ctx, ctx.get('total_spend') or 0)} across "
        f"{ctx.get('months_tracked', 0)} months.**",
        "#### Recent months\n" + _bullets(rows),
        f"That averages **{_money(ctx, ctx.get('avg_monthly_spend') or 0)} a month**, or "
        f"about **{_money(ctx, (ctx.get('avg_monthly_spend') or 0) / WEEKS_PER_MONTH)} a week**.",
    ]
    if deep:
        last = ctx.get("last_month_spend") or 0.0
        avg = ctx.get("avg_monthly_spend") or 0.0
        parts.append(
            "#### What that pattern says\n" + _bullets([
                f"{_month_name(ctx.get('last_month'))} was "
                f"**{_money(ctx, last - avg)}** versus your average month"
                if last else "Not enough months for a trend yet",
                f"The last seven days of receipts came to "
                f"**{_money(ctx, ctx.get('last_week_spend') or 0)}**",
                "A month with two big shops usually beats four small top-up trips on price, "
                "but only if the top-ups stop",
            ])
        )
    return _reply(
        *parts,
        "Want the same view against your budget, or the products behind the total?",
    )


def _fallback(ctx: dict) -> str:
    country = SUPPORTED_COUNTRIES.get(
        st.session_state.get("country") or "IN", {"label": "your country"}
    )["label"]
    return _reply(
        "**I did not quite catch what you want there** — I answer from your receipts, so "
        "I am best with a specific question.",
        _bullets([
            "**Build my plan** — a numbered plan from your budget and prices",
            "**Am I inside budget?** — last month against the cap, weekly pace included",
            "**What got costlier?** — the fastest risers in your own basket",
            f"**Compare with CPI?** — your index against {country} CPI",
            "**Store prices** or **pack sizes** — where the same item costs more",
        ]),
        "Ask one of those, or name a product and I will pull its price history.",
    )


# --------------------------------------------------------------------------- #
# Routing
# --------------------------------------------------------------------------- #

TOPIC_HANDLERS = {
    "plan": lambda ctx, deep=False: _plan_detail(ctx),
    "summary": _summary,
    "budget": _budget,
    "movers": _movers,
    "cpi": _cpi,
    "store": _store,
    "shrink": _shrink,
    "spend": _spend,
}

DEPTH_WORDS = (
    "elaborate", "explain", "more detail", "go deeper", "deeper", "why",
    "how so", "continue", "expand", "tell me more", "break it down",
    "in detail", "and then", "what else",
)


def _wants_depth(text: str) -> bool:
    if _has(text, DEPTH_WORDS):
        return True
    # bare nudges: "more", "?", "ok", "go on"
    return text.strip() in {"more", "?", "ok", "okay", "go on", "and"}


def respond(prompt: str, ctx: dict, previous_topic: str | None = None) -> tuple[str, str]:
    """Pick a topic, write the reply, and report which topic it was."""
    text = (prompt or "").strip().lower()

    if ctx.get("empty"):
        return _empty(ctx), "empty"

    if _has(text, ("plan", "what should i do", "help me", "advice", "start")):
        return build_plan(ctx), "plan"
    if _has(text, ("summary", "overview", "snapshot", "finances", "financial",
                   "how am i doing", "where do i stand", "whole picture", "breakdown")):
        return _summary(ctx), "summary"
    if _has(text, ("costlier", "expensive", "increase", "riser", "rising", "went up",
                   "inflation", "moved", "price")):
        return _movers(ctx), "movers"
    if _has(text, ("budget", "afford", "cap", "overspend", "save money", "weekly", "week")):
        return _budget(ctx), "budget"
    if _has(text, ("cpi", "official", "compare", "national")):
        return _cpi(ctx), "cpi"
    if _has(text, ("store", "shop", "cheaper", "swap", "kirana", "supermarket", "shelf")):
        return _store(ctx), "store"
    if _has(text, ("shrink", "pack", "smaller", "size", "per gram", "per kg", "per unit")):
        return _shrink(ctx), "shrink"
    if _has(text, ("spend", "spending", "month", "bill", "receipt", "total")):
        return _spend(ctx), "spend"

    if _wants_depth(text) and previous_topic in TOPIC_HANDLERS:
        return TOPIC_HANDLERS[previous_topic](ctx, deep=True), previous_topic
    if previous_topic in TOPIC_HANDLERS and text.strip() in {"yes", "yeah", "sure"}:
        return TOPIC_HANDLERS[previous_topic](ctx, deep=True), previous_topic

    return _fallback(ctx), "unknown"


def answer(prompt: str, ctx: dict, previous_topic: str | None = None) -> str:
    """Backwards-compatible single-string reply."""
    return respond(prompt, ctx, previous_topic)[0]


# --------------------------------------------------------------------------- #
# Screen
# --------------------------------------------------------------------------- #

QUICK_PROMPTS = [
    "Build my plan",
    "Am I inside budget?",
    "What got costlier?",
    "Compare with CPI?",
]


def _greeting(ctx: dict) -> str:
    if ctx.get("empty"):
        return _reply(
            "**Hello. Add a receipt and I can start planning with your real prices.**",
            "Until then there is nothing honest for me to compute.",
        )
    budget = ctx.get("budget")
    lines = [
        f"**{ctx['receipts']} receipts** over **{ctx.get('months_tracked', 0)} months** "
        f"and **{ctx.get('products', 0)} products**",
    ]
    if budget:
        last = ctx.get("last_month_spend") or 0.0
        lines.append(
            f"Last full month: **{_money(ctx, last)}** of a "
            f"**{_money(ctx, budget)}** budget"
        )
    change, official = ctx.get("change"), ctx.get("official")
    if change is not None:
        lines.append(
            f"Your basket: **{change:+.1f}%** vs official CPI "
            f"**{official:+.1f}%**" if official is not None
            else f"Your basket: **{change:+.1f}%** since your first month"
        )
    return _reply(
        f"**Hello {ctx['name']}. Here is what I can see in your basket.**",
        _bullets(lines),
        "Ask me anything about it, or tap one of the questions above — I will show the "
        "numbers behind every answer.",
    )


def _last_topic(chat: list[dict]) -> str | None:
    for message in reversed(chat):
        if message.get("role") == "assistant" and message.get("topic"):
            return message["topic"]
    return None


def page_coach() -> None:
    ctx = build_context(st.session_state.get("months"))
    st.session_state.setdefault(
        "chat", [{"role": "assistant", "text": _greeting(ctx), "topic": "summary"}]
    )
    chat: list[dict] = st.session_state["chat"]

    theme.section("Your plan", "built from your receipts, not a template")

    def _say(prompt: str) -> None:
        text, topic = respond(prompt, ctx, _last_topic(chat))
        chat.append({"role": "user", "text": prompt})
        chat.append({"role": "assistant", "text": text, "topic": topic})

    prompt = st.chat_input("Ask about your basket, budget or plan…")
    if prompt:
        _say(prompt)

    cols = st.columns(2)
    for index, label in enumerate(QUICK_PROMPTS):
        if cols[index % 2].button(label, key=f"quick_{label}", use_container_width=True):
            _say(label)
            st.rerun()

    for message in chat:
        avatar = "🧾" if message["role"] == "assistant" else None
        with st.chat_message(message["role"], avatar=avatar):
            st.markdown(message["text"])

    if len(chat) > 2:
        if st.button("Clear the conversation", key="clear_chat"):
            st.session_state["chat"] = [
                {"role": "assistant", "text": _greeting(ctx), "topic": "summary"}
            ]
            st.rerun()

    theme.note(
        "This coach is deterministic: it reads your basket, budget and official series and "
        "writes the same numbers you see on the charts. No language model is called."
    )
