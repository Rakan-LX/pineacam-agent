"""Bounded numeric summaries of ISO-8601 intervals supplied by authorized tools."""

from datetime import datetime
from math import isfinite

from core.scheduler import ActionResult
from evolution.planner import Tool


SERIES_TOOL = Tool(
    "interval_stats", "calculate",
    "Find the maximum of one or several numeric columns. Returns an object. "
    "For a result named x, x.max is the numeric field and may be None. Never compare x itself to a number.",
    {
        "args": {
            "rows": "array of objects with ISO start_at and end_at",
            "since": "ISO timestamp. Include every interval with end_at strictly after since.",
            "field": "a column name, or an array of column names to compute the maximum across",
        },
        "result": {
            "max": "largest numeric value, or null for empty or incomplete data",
            "first_positive": "start_at of first positive interval, or null",
        },
    },
)


def _instant(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError("expected a timezone offset")
    return result.timestamp()


def interval_stats(rows, since, field):
    fields = [field] if type(field) is str else field
    if (type(fields) is not list or not 1 <= len(fields) <= 16
            or any(type(k) is not str or not 1 <= len(k) <= 128 for k in fields)
            or type(rows) is not list or len(rows) > 512):
        raise ValueError("invalid series arguments")
    boundary = _instant(since)
    first = peak = previous = None
    for row in rows:
        start, end = _instant(row["start_at"]), _instant(row["end_at"])
        if start >= end or (previous is not None and start < previous):
            raise ValueError("expected chronological, non-overlapping intervals")
        previous = end
        if end <= boundary:
            continue
        for name in fields:
            value = row.get(name)
            if type(value) not in (float, int) or not isfinite(value):
                return {"max": None, "first_positive": None}
            peak = value if peak is None else max(value, peak)
            if first is None and value > 0:
                first = row["start_at"]
    return {"max": peak, "first_positive": first}


def handle_intervals(request):
    try:
        return ActionResult("completed", interval_stats(**request.payload))
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return ActionResult("failed", reason="invalid_series")
