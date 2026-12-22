#!/usr/bin/env python3
"""
Score the PII detector (app/llm/pii_detector.py) on a labelled set (board WHATSAPP-7).

    python3 scripts/pii_score.py                       # the synthetic set in tests/golden/
    python3 scripts/pii_score.py my_labelled.jsonl     # your own set (real messages, personal text removed)

Set format, one JSON object per line:
    {"text": "...", "label": "dirty", "category": "phone", "source": "real"}
`label` is "dirty" (must not be cached) or "clean". For dirty rows `category` is one of phone, aadhaar, abha,
email, name, dob, address. `source` is "real" (from nlu_logs, personal text removed first) or "synthetic".
Lines starting with # and blank lines are skipped.

Reports, per category: caught / total. Then the false-alarm rate on clean rows (a false alarm costs a cache
miss, nothing else) and the masking check on the rows that must be masked (phone, aadhaar, abha, email, name).
Bars from docs/pii-detector-design.md section 5: 100% for phone, aadhaar, abha and email; 98% or better for
name, dob and address. The bars count only on source "real" rows. Exit code 1 if a bar is missed, or if the
detector failed to catch a row it must (on any source), or if no real rows are present when --require-real.

Standard library only.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from collections import defaultdict

_HERE = os.path.dirname(os.path.abspath(__file__))
_DEFAULT_SET = os.path.join(_HERE, "..", "tests", "golden", "pii_synthetic.jsonl")
BARS = {"phone": 1.0, "aadhaar": 1.0, "abha": 1.0, "email": 1.0, "name": 0.98, "dob": 0.98, "address": 0.98}
# Which detector category satisfies a labelled category.
SATISFIED_BY = {"phone": {"phone"}, "aadhaar": {"phone"}, "abha": {"phone", "email"}, "email": {"email"},
                "name": {"name"}, "dob": {"dob"}, "address": {"address"}}
MASKED = {"phone": "<PHONE>", "aadhaar": "<PHONE>", "abha": ("<PHONE>", "<EMAIL>"), "email": "<EMAIL>", "name": "<NAME>"}
# Rows where masking is not expected even though the category is "name" (gate only by design).
_MIN_REAL = 20


def _load():
    path = os.path.join(_HERE, "..", "app", "llm", "pii_detector.py")
    spec = importlib.util.spec_from_file_location("pii_detector", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["pii_detector"] = mod
    spec.loader.exec_module(mod)
    return mod


def read_set(path):
    rows = []
    with open(path, encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                row = json.loads(line)
            except ValueError as exc:
                raise SystemExit(f"{path}:{n}: not valid JSON ({exc})")
            if row.get("label") not in ("dirty", "clean") or "text" not in row:
                raise SystemExit(f"{path}:{n}: needs 'text' and label 'dirty' or 'clean'")
            if row["label"] == "dirty" and row.get("category") not in SATISFIED_BY:
                raise SystemExit(f"{path}:{n}: dirty rows need a category of {sorted(SATISFIED_BY)}")
            rows.append(row)
    return rows


def evaluate(rows, det):
    per = defaultdict(lambda: {"total": 0, "caught": 0, "real_total": 0, "real_caught": 0})
    misses, false_alarms, mask_misses = [], [], []
    clean_total = alarms = 0
    for row in rows:
        res = det.check(row["text"])
        real = row.get("source") == "real"
        if row["label"] == "dirty":
            cat = row["category"]
            ok = (not res.clean) and bool(set(res.categories) & SATISFIED_BY[cat])
            p = per[cat]
            p["total"] += 1
            p["caught"] += ok
            if real:
                p["real_total"] += 1
                p["real_caught"] += ok
            if not ok:
                misses.append((row["text"], cat, res.categories))
            exp = MASKED.get(cat)
            if exp and row.get("mask", True):
                out = det.mask(row["text"])
                good = out is not None and any(tok in out for tok in ((exp,) if isinstance(exp, str) else exp))
                if not good:
                    mask_misses.append((row["text"], cat, out))
        else:
            clean_total += 1
            if not res.clean:
                alarms += 1
                false_alarms.append((row["text"], res.categories))
    return per, misses, false_alarms, mask_misses, clean_total, alarms


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("path", nargs="?", default=_DEFAULT_SET)
    ap.add_argument("--require-real", action="store_true", help="fail unless real rows cover every bar")
    args = ap.parse_args(argv)
    det = _load()
    rows = read_set(args.path)
    per, misses, false_alarms, mask_misses, clean_total, alarms = evaluate(rows, det)
    real_rows = sum(1 for r in rows if r.get("source") == "real")

    print(f"Set: {len(rows)} messages ({real_rows} real, {len(rows) - real_rows} synthetic)")
    if not real_rows:
        print("NOTE: synthetic only. It checks the detector behaves, it does NOT prove the bars. "
              "Score real, labelled nlu_logs messages before Tier 2 can ship.")
    print(f"\n{'category':<10}{'caught':>8}{'total':>7}{'rate':>9}{'bar':>7}   real: caught/total")
    failed = False
    for cat in SATISFIED_BY:
        p = per.get(cat)
        if not p or not p["total"]:
            continue
        rate = p["caught"] / p["total"]
        bar = BARS[cat]
        flag = "" if rate >= bar else "  <- below bar"
        print(f"{cat:<10}{p['caught']:>8}{p['total']:>7}{rate:>9.1%}{bar:>7.0%}   {p['real_caught']}/{p['real_total']}{flag}")
        if p["real_total"]:
            if p["real_caught"] / p["real_total"] < bar:
                failed = True
        if args.require_real and p["real_total"] < _MIN_REAL:
            failed = True
            print(f"  -> only {p['real_total']} real cases for {cat}; need {_MIN_REAL}+")
    print(f"\nFalse alarms on clean rows: {alarms}/{clean_total} = {alarms / clean_total:.1%}" if clean_total else "")
    for text, cats in false_alarms:
        print(f"  false alarm {cats}: {text!r}")
    if misses:
        failed = True
        print("\nMISSED (must be caught):")
        for text, cat, got in misses:
            print(f"  [{cat}] {text!r} -> detector said {got or 'clean'}")
    if mask_misses:
        print("\nNOT MASKED where masking is expected:")
        for text, cat, out in mask_misses:
            print(f"  [{cat}] {text!r} -> {out!r}")
        failed = True
    if args.require_real and not real_rows:
        failed = True
    print("\nResult:", "bar missed" if failed else "no misses on this set")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
