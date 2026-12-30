"""Auditable CPU operations for structured data. No eval or implicit business rules."""
from __future__ import annotations

import csv
import io
import operator
import re
import unicodedata
from collections import defaultdict
from datetime import date
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, ROUND_HALF_UP, ROUND_UP, Decimal

from vnpt_harness.tools.offline_worker import fold


def number(value, decimal="."):
    """Set decimal=',' for Vietnamese formatted data, e.g. 10.000,50."""
    if decimal not in (",", ".") or isinstance(value, bool):
        raise ValueError("invalid numeric format")
    if isinstance(value, str):
        text = re.sub(r"(?i)\s*(đ|₫|vnd|đồng)$", "", value.strip())
        group = "." if decimal == "," else ","
        if not re.fullmatch(rf"[+-]?(?:\d+|\d{{1,3}}(?:\{group}\d{{3}})+)(?:\{decimal}\d+)?", text):
            raise ValueError("invalid grouping or missing number")
        value = text.replace(group, "").replace(decimal, ".")
    n = Decimal(str(value))
    if not n.is_finite() or abs(n.adjusted()) > 100:
        raise ValueError("non-finite or excessive number")
    return n


def financial_check(rows, operations, expected=None, decimal="."):
    """Each operation explicitly names its operands and result. Applies in listed order."""
    if not rows or not 1 <= len(operations) <= 30:
        raise ValueError("supply rows and explicit operations")
    ops = {"add": operator.add, "subtract": operator.sub, "multiply": operator.mul, "divide": operator.truediv}
    rounding = {"half_up": ROUND_HALF_UP, "half_even": ROUND_HALF_EVEN, "down": ROUND_DOWN, "up": ROUND_UP}
    total, issues, results = Decimal(0), [], []
    for idx, row in enumerate(rows, 1):
        values = dict(row)
        for step in operations:
            def resolve(v, values=values):
                if isinstance(v, str) and v.startswith("$"):
                    v = values[v[1:]]
                return number(v, decimal)
            op = step["op"]
            a = resolve(step["a"])
            if op == "round":
                places = int(step["places"])
                if not -9 <= places <= 9:
                    raise ValueError("rounding precision")
                result = a.quantize(Decimal(1).scaleb(-places), rounding=rounding[step["mode"]])
            else:
                result = ops[op](a, resolve(step["b"]))
            if "compare" in step:
                diff = result - resolve(step["compare"])
                if diff:
                    issues.append({"row": idx, "field": step["compare"], "difference": str(diff)})
            values[step["out"]] = result
        total += result
        results.append({k: str(v) if isinstance(v, Decimal) else v for k, v in values.items()})
    if expected is not None and total != number(expected, decimal):
        issues.append({"difference": str(total - number(expected, decimal))})
    return {"rows": results, "total": str(total), "unresolved": issues}


def read_table(memory, path, sheet=None, delimiter=None, header=1):
    units = memory.units(path)
    if sheet is not None:
        units = [u for u in units if u[0] == sheet]
    if len(units) != 1 or units[0][2] or not isinstance(header, int) or header < 1:
        raise ValueError(f"select one complete sheet and header row: {[u[0] for u in units[:8]]}")
    page, data, _ = units[0]
    lines = list(csv.reader(io.StringIO(data), delimiter=delimiter or ("," if path.lower().endswith(".csv") else "\t")))
    columns = lines[header-1]
    if not columns or not all(columns) or len(set(columns)) != len(columns):
        raise ValueError("ambiguous headers")
    return {"source": path, "unit": page, "rows": [dict(zip(columns, r, strict=True)) for r in lines[header:] if any(r)]}


def table_reconcile(rows, keys, op, right=None, value=None, effective=None, cutoff=None, normalize=False,
                    decimal="."):
    if not keys or not isinstance(keys, list):
        raise ValueError("explicit keys required")
    def key(row):
        parts = [str(row[k]).strip() if row[k] is not None else "" for k in keys]
        if not all(parts):
            raise ValueError("missing key")
        return tuple(unicodedata.normalize("NFC", v).casefold() if normalize else v for v in parts)
    def groups(data):
        idx = defaultdict(list)
        for r in data:
            if effective and cutoff and date.fromisoformat(r[effective]) > date.fromisoformat(cutoff):
                continue
            idx[key(r)].append(r)
        return idx
    left = groups(rows)
    other = groups(right or [])
    result, unresolved = [], []
    for k, group in left.items():
        base = dict(zip(keys, k, strict=True))
        if op == "latest":
            newest = max(date.fromisoformat(r[effective]) for r in group)
            chosen = [r for r in group if date.fromisoformat(r[effective]) == newest]
            if any(row != chosen[0] for row in chosen):
                unresolved.append({"key": k, "reason": "tie"})
            else:
                result.append(chosen[0])
        elif op == "dedup":
            if any(row != group[0] for row in group):
                unresolved.append({"key": k, "reason": "conflicting_duplicate"})
            else:
                result.append(group[0])
        elif op in ("sum", "min", "max", "compare"):
            vals = [number(row[value], decimal) for row in group]
            amount = {"min": min, "max": max}.get(op, sum)(vals)
            if op == "compare":
                if not other.get(k):
                    unresolved.append({"key": k, "reason": "missing_right"})
                    continue
                amount -= sum(number(row[value], decimal) for row in other[k])
            result.append({**base, "difference" if op == "compare" else value: str(amount)})
        elif op == "anti":
            if k not in other:
                result.extend(group)
        elif op == "join":
            if len(other[k]) != 1:
                unresolved.append({"key": k, "reason": "missing_or_duplicate_right"})
                continue
            for row in group:
                result.append({**row, **{("right_"+col if col in row else col): v
                                         for col, v in other[k][0].items() if col not in keys}})
        else:
            raise ValueError("unknown operation")
    if op == "compare":
        unresolved.extend({"key": k, "reason": "missing_left"} for k in other.keys()-left.keys())
    return {"rows": result, "unresolved": unresolved}


def policy_extract(memory, path):
    clauses = []
    for page, text, clipped in memory.units(path):
        if clipped or not text:
            clauses.append({"page": page, "unresolved": True})
        for n, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            normalized = fold(line)
            thresholds = re.findall(r"(?:toi da|khong qua|toi thieu|vuot|tren|duoi|<=|>=)\s*[\d.,]+", normalized)
            codes = re.findall(r"\b[A-Z]{2,}(?:_\w+|\d+)+\b", line)
            dates = re.findall(r"\b\d{1,4}[-/]\d{1,2}[-/]\d{1,4}\b", line)
            clauses.append({"page": page, "line": n, "text": line.strip(), "codes": codes, "dates": dates,
                            "thresholds": thresholds, "unresolved": True})
    if not clauses:
        raise ValueError("no policy text, inspect source")
    return {"path": path, "clauses": clauses, "needs_review": True}


def apply_policy(rows, rules, memory, path):
    """Only evaluate supplied, explicitly sourced conditions. Never mutate a business record."""
    ops = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge,
           "==": operator.eq, "!=": operator.ne}
    sources = {name: text.splitlines() for name, text, clipped in memory.units(path) if not clipped}
    for rule in rules:
        line = rule["line"]
        if line < 1 or not rule["quote"].strip() or rule["quote"] not in sources[rule["page"]][line-1]:
            raise ValueError("policy citation missing")
    results, unresolved = [], []
    for idx, row in enumerate(rows):
        matched = set()
        unknown = False
        for rule in rules:
            field, test, value = rule["field"], rule["op"], rule["value"]
            if field not in row or row[field] is None or rule.get("unresolved"):
                unknown = True
                continue
            left = row[field]
            if test in ("<", "<=", ">", ">=") or rule.get("numeric"):
                left, value = number(left), number(value)
            if ops[test](left, value):
                matched.add(rule["decision"])
        if unknown or len(matched) != 1:
            unresolved.append(idx)
        else:
            results.append({"index": idx, "decision": matched.pop()})
    return {"rows": results, "unresolved": unresolved}
