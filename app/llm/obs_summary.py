"""
Aggregates dbo.llm_call_log rows into the summary the CMS dashboard shows (docs/bot-observability-dashboard-lld.md).

Pure functions, no I/O: the route reads the rows, this turns them into counts and percentiles. The result holds no
message text, phone number or row, only numbers, so it is safe to hand to the CMS.
"""
from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from datetime import datetime

WINDOWS_HOURS = (1, 6, 24, 72, 168)
P95_TARGET_MS = 3000   # the end-to-end p95 target from the production design

# Row layout of app.db.llm_call_log.fetch_recent_calls: created_at (naive UTC), task, ok, provider, fell_back, total_ms, attempts_json.
Row = tuple


def percentile(values: list[int], pct: float) -> int | None:
    """Nearest-rank percentile; None for an empty list."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(1, math.ceil(pct / 100 * len(ordered))) - 1]


def _rate(part: int, whole: int) -> float | None:
    return round(part / whole, 4) if whole else None


def _attempts(raw) -> list[dict]:
    try:
        data = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return [a for a in data if isinstance(a, dict)] if isinstance(data, list) else []


def build_summary(rows: list[Row], hours: int, now: datetime, call_log_enabled: bool, truncated: bool = False) -> dict:
    by_task: dict[str, list[Row]] = defaultdict(list)
    final_provider: Counter = Counter()
    errors: dict[str, Counter] = defaultdict(Counter)
    hourly: dict[str, list[Row]] = defaultdict(list)

    for row in rows:
        created_at, task, ok, provider, _fell_back, _ms, attempts_json = row
        by_task[task].append(row)
        hourly[created_at.strftime("%Y-%m-%dT%H:00:00Z")].append(row)
        if ok and provider:
            final_provider[provider] += 1
        for a in _attempts(attempts_json):
            if a.get("err") and a.get("p"):
                errors[a["p"]][a["err"]] += 1

    tasks = []
    for task in sorted(by_task):
        group = by_task[task]
        times = [r[5] for r in group]
        tasks.append({
            "task": task, "calls": len(group),
            "ok_rate": _rate(sum(1 for r in group if r[2]), len(group)),
            "p50_ms": percentile(times, 50), "p95_ms": percentile(times, 95), "p99_ms": percentile(times, 99),
            "fallback_rate": _rate(sum(1 for r in group if r[4]), len(group)),
        })

    providers = [{"provider": p, "calls_as_final": final_provider.get(p, 0), "errors": dict(sorted(errors[p].items()))}
                 for p in sorted(set(final_provider) | set(errors))]

    hours_out = [{
        "hour": hour, "calls": len(group), "p95_ms": percentile([r[5] for r in group], 95),
        "fallbacks": sum(1 for r in group if r[4]), "errors": sum(1 for r in group if not r[2]),
    } for hour, group in sorted(hourly.items())]

    return {
        "window_hours": hours,
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "call_log_enabled": call_log_enabled,
        "rows_in_window": len(rows),
        "truncated": truncated,
        "by_task": tasks,
        "by_provider": providers,
        "hourly": hours_out,
        "target": {"p95_ms": P95_TARGET_MS},
    }
