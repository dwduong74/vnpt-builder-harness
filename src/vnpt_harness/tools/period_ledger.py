"""Reconcile period totals with adjustments recognized under an explicit closing rule.

The task runner can copy this stdlib-only helper into a container for python_exec.
Input data is supplied by the caller after reading the authorized sources.
"""
from __future__ import annotations

import calendar
import re
from collections import Counter
from datetime import date, datetime, timedelta


def _day(value):
    if not isinstance(value, str):
        raise ValueError("date must be ISO text")
    if len(value) == 10:
        return date.fromisoformat(value)
    return datetime.fromisoformat(value).date()


def _period(day):
    return day.isoformat()[:7]


def _records(rows, description):
    keyed = {}
    for row in rows:
        rid = row.get("id")
        if type(rid) not in (int, str) or str(rid).strip() == "":
            raise ValueError(f"{description} missing id")
        key = str(rid)
        if key in keyed:
            raise ValueError(f"duplicate {description} {key}")
        keyed[key] = row
    return keyed


def _amount(value):
    if type(value) is not int or value < 0:
        raise ValueError("amount must be a nonnegative integer in the source currency unit")
    return value


def reconcile(orders, adjustments, period, close_day, *, expected_adjustments=None):
    """Return gross, adjustments, net, and sums by group, all in integer currency units.

    orders: id, date (recognition date), gross (required only for the requested period),
    group (optional key), eligible (optional bool, default True).
    adjustments: id, order_id, posted_at, amount. Supply the full independent adjustment list.
    The cutoff is the specified day of the following month, inclusive. If that day
    does not exist, use the last calendar day. Later adjustments use the posting month.
    """
    if not isinstance(period, str) or not re.fullmatch(r"\d{4}-\d{2}", period):
        raise ValueError("period must be YYYY-MM")
    date.fromisoformat(period+"-01")
    if type(close_day) is not int or not 1 <= close_day <= 31:
        raise ValueError("invalid closing day")
    order_map = _records(orders, "order")
    entries = _records(adjustments, "adjustment")
    if expected_adjustments is not None and (type(expected_adjustments) is not int or len(entries) != expected_adjustments):
        raise ValueError("adjustment list does not match source count")

    eligible = {}
    for key, row in order_map.items():
        admitted = row.get("eligible", True)
        if type(admitted) is not bool:
            raise ValueError("eligible must be a boolean")
        if admitted:
            eligible[key] = (_day(row["date"]), str(row.get("group", "")))

    gross = adjustment_total = excluded = 0
    groups = Counter()
    recognized, carried_in, carried_out = [], [], []
    for key, (day, group) in eligible.items():
        if _period(day) == period:
            amount = _amount(order_map[key]["gross"])
            groups[group] += amount
            gross += amount
    for key, row in entries.items():
        order_id = str(row.get("order_id", ""))
        if order_id not in order_map:
            raise ValueError(f"adjustment {key} references missing order {order_id}")
        if order_id not in eligible:
            excluded += 1
            continue
        day, group = eligible[order_id]
        posted = _day(row["posted_at"])
        next_month = (day.replace(day=28) + timedelta(days=4)).replace(day=1)
        cutoff = next_month.replace(day=min(close_day, calendar.monthrange(next_month.year, next_month.month)[1]))
        original = _period(day)
        posting_period = original if posted <= cutoff else _period(posted)
        if posting_period == period:
            amount = _amount(row["amount"])
            groups[group] -= amount
            adjustment_total += amount
            recognized.append(key)
            if original != period:
                carried_in.append(key)
        elif original == period:
            carried_out.append(key)

    return {"period": period, "gross": gross, "adjustments": adjustment_total, "net": gross-adjustment_total,
            "groups": dict(groups), "adjustments_checked": len(entries), "ineligible_adjustments": excluded,
            "recognized_ids": recognized, "carry_in": carried_in, "carry_out": carried_out}
