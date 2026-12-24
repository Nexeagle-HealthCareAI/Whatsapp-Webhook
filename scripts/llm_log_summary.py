#!/usr/bin/env python3
"""
Summarise the LLM gateway's `llm_call` and `llm_shadow` log lines.

    docker logs <bot-container> 2>&1 | python3 scripts/llm_log_summary.py
    python3 scripts/llm_log_summary.py bot.log            # or a saved file
    python3 scripts/llm_log_summary.py bot.log --json     # machine-readable

Reads any text: lines that are not `llm_call {...}` / `llm_shadow {...}` are ignored, whatever prefix
(timestamp, `INFO:llm_gateway:`) the logger put in front. Standard library only. The log lines hold
timings, providers and intents, never message text, so the report holds none either.

What it answers (LLD 4.6 and the 70 req/s, p95 < 3 s target):
  - how long calls take (p50 / p95 / p99), per task
  - how often the first provider fails and the chain falls back
  - which providers time out, hit rate limits, have no key, or are skipped by the breaker
  - in shadow mode: how often the gateway agrees with the live path, and where it does not
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter, defaultdict
from typing import Iterable

P95_TARGET_MS = 3000                      # LLD target: p95 under 3 s
# Error kinds that point at configuration, not at a provider's health.
CONFIG_ERRORS = {"no_key", "client_4xx", "model_gone"}


def percentile(values: list[int], pct: float) -> int | None:
    """Nearest-rank percentile; None for an empty list."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return ordered[rank - 1]


def parse_lines(lines: Iterable[str]) -> tuple[list[dict], list[dict], int]:
    """Returns (llm_call events, llm_shadow events, number of marked lines that were not valid JSON)."""
    calls, shadows, bad = [], [], 0
    for line in lines:
        for marker, bucket in (("llm_call ", calls), ("llm_shadow ", shadows)):
            at = line.find(marker + "{")
            if at < 0:
                continue
            try:
                bucket.append(json.loads(line[at + len(marker):]))
            except ValueError:
                bad += 1
            break
    return calls, shadows, bad


def _latency(values: list[int]) -> dict:
    return {"p50": percentile(values, 50), "p95": percentile(values, 95), "p99": percentile(values, 99),
            "max": max(values) if values else None}


def summarise(calls: list[dict], shadows: list[dict], bad_lines: int = 0) -> dict:
    by_task: dict[str, list[dict]] = defaultdict(list)
    for c in calls:
        by_task[c.get("task", "?")].append(c)

    tasks = {}
    for task, items in sorted(by_task.items()):
        ok = [c for c in items if c.get("ok")]
        tasks[task] = {
            "calls": len(items),
            "ok_pct": round(100 * len(ok) / len(items), 1),
            "fell_back_pct": round(100 * sum(1 for c in items if c.get("fell_back")) / len(items), 1),
            "total_ms": _latency([c["total_ms"] for c in items if isinstance(c.get("total_ms"), int)]),
        }

    attempts_by_provider: dict[str, list[dict]] = defaultdict(list)
    for c in calls:
        for a in c.get("attempts") or []:
            attempts_by_provider[a.get("p", "?")].append(a)

    providers = {}
    for name, items in sorted(attempts_by_provider.items()):
        errors = Counter(a["err"] for a in items if a.get("err"))
        answered = [a["ms"] for a in items if not a.get("err") and isinstance(a.get("ms"), int)]
        providers[name] = {
            "attempts": len(items),
            "answered_pct": round(100 * len(answered) / len(items), 1),
            "errors": dict(errors.most_common()),
            "answered_ms": _latency(answered),
        }

    shadow = None
    if shadows:
        ok = [s for s in shadows if s.get("ok")]
        pairs = Counter(
            f"{s.get('live_intent')} -> {s.get('shadow_intent')}" for s in ok if not s.get("match")
        )
        shadow = {
            "count": len(shadows),
            "gateway_failed": len(shadows) - len(ok),
            "match_pct": round(100 * sum(1 for s in ok if s.get("match")) / len(ok), 1) if ok else None,
            "top_mismatches": dict(pairs.most_common(10)),
            "total_ms": _latency([s["total_ms"] for s in shadows if isinstance(s.get("total_ms"), int)]),
        }

    return {"calls": len(calls), "tasks": tasks, "providers": providers, "shadow": shadow,
            "unreadable_lines": bad_lines, "flags": _flags(tasks, providers, shadow)}


def _flags(tasks: dict, providers: dict, shadow: dict | None) -> list[str]:
    flags = []
    for task, t in tasks.items():
        p95 = t["total_ms"]["p95"]
        if p95 is not None and p95 > P95_TARGET_MS:
            flags.append(f"{task}: p95 {p95} ms is over the {P95_TARGET_MS} ms target")
        if t["ok_pct"] < 99:
            flags.append(f"{task}: only {t['ok_pct']}% of calls got an answer")
    for name, p in providers.items():
        for kind in p["errors"]:
            if kind in CONFIG_ERRORS:
                flags.append(f"{name}: '{kind}' x{p['errors'][kind]} is a configuration problem, not a health one")
        timeouts = p["errors"].get("timeout", 0)
        if p["attempts"] >= 20 and timeouts / p["attempts"] > 0.05:
            flags.append(f"{name}: {round(100 * timeouts / p['attempts'], 1)}% of attempts time out; check the attempt timeout")
        if p["errors"].get("breaker_open"):
            flags.append(f"{name}: breaker was open for {p['errors']['breaker_open']} attempts")
    if shadow and shadow["match_pct"] is not None and shadow["match_pct"] < 95:
        flags.append(f"shadow: only {shadow['match_pct']}% agree with the live path; read the mismatches before turning it on")
    return flags


def _ms(d: dict) -> str:
    return " / ".join("-" if d[k] is None else str(d[k]) for k in ("p50", "p95", "p99", "max"))


def render(s: dict) -> str:
    out = [f"LLM gateway log summary: {s['calls']} llm_call lines"]
    if s["unreadable_lines"]:
        out.append(f"({s['unreadable_lines']} marked lines could not be read as JSON and were skipped)")
    out += ["", "Per task        calls   ok%   fallback%   total_ms p50 / p95 / p99 / max"]
    for task, t in s["tasks"].items():
        out.append(f"  {task:<12} {t['calls']:>6} {t['ok_pct']:>5} {t['fell_back_pct']:>10}   {_ms(t['total_ms'])}")
    out += ["", "Per provider    attempts  answered%   answered_ms p50 / p95 / p99 / max   errors"]
    for name, p in s["providers"].items():
        errs = ", ".join(f"{k} x{v}" for k, v in p["errors"].items()) or "none"
        out.append(f"  {name:<12} {p['attempts']:>8} {p['answered_pct']:>10}   {_ms(p['answered_ms'])}   {errs}")
    sh = s["shadow"]
    out.append("")
    if sh:
        out.append(f"Shadow: {sh['count']} compared, {sh['gateway_failed']} where the gateway gave no answer, "
                   f"agreement {sh['match_pct']}%, total_ms {_ms(sh['total_ms'])}")
        for pair, n in sh["top_mismatches"].items():
            out.append(f"  differs x{n}: live {pair.replace(' -> ', ' but shadow ')}")
    else:
        out.append("Shadow: no llm_shadow lines (is LLM_GATEWAY_MODE=shadow set and the bot restarted?)")
    out += ["", "Flags:"] + ([f"  - {f}" for f in s["flags"]] or ["  none"])
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("file", nargs="?", help="log file; reads standard input when omitted")
    ap.add_argument("--json", action="store_true", help="print the summary as JSON")
    args = ap.parse_args(argv)
    if args.file:
        with open(args.file, encoding="utf-8", errors="replace") as fh:
            calls, shadows, bad = parse_lines(fh)
    else:
        calls, shadows, bad = parse_lines(sys.stdin)
    if not calls and not shadows:
        print("No llm_call or llm_shadow lines found. Is LLM_GATEWAY_MODE set to shadow or on, and was the bot restarted?",
              file=sys.stderr)
        return 1
    summary = summarise(calls, shadows, bad)
    print(json.dumps(summary, indent=2) if args.json else render(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
