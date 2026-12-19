#!/usr/bin/env python3
"""
Measure the Tier 1 rules (app/listener/tier1_rules.py) against a golden set.

    python3 scripts/tier1_precision.py                              # the seed set in tests/golden/
    python3 scripts/tier1_precision.py my_golden.jsonl              # your own set
    python3 scripts/tier1_precision.py my_golden.jsonl --json       # machine-readable

Golden set format, one JSON object per line:
    {"text": "thanks ji", "step": null, "label": "thanks"}
`label` is the Tier 1 rule that SHOULD fire ("greeting", "thanks", "bye", "yes", "no", "back",
"cancel"), or "none" when no rule should fire (the LLM must decide). `step` is the conversation
step the message arrived on, or null. Lines starting with # and blank lines are skipped.

Per rule it reports:
    fired      times the rule fired
    correct    times it fired on a message labelled with that rule
    precision  correct / fired      <- a rule may go live only at 99% or better
    recall     fired-correctly / labelled-with-that-rule   (how much of its job it covers)
and it lists every wrong firing (a message answered by a rule that should have gone to the LLM),
which is the number that matters most. Exit code 1 when any rule is under the precision bar.

Standard library only. The golden set holds no phone numbers or names (strip them before you add real messages).
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from collections import defaultdict

PRECISION_BAR = 0.99                    # LLD: a rule must reach 99% or more before it goes live
MIN_SAMPLES = 20                        # fewer fired cases than this: the number is not trustworthy yet

_HERE = os.path.dirname(os.path.abspath(__file__))
_DEFAULT_SET = os.path.join(_HERE, "..", "tests", "golden", "tier1_seed.jsonl")


def _load_rules():
    """Load tier1_rules.py by path, so this script needs no app settings or environment variables."""
    path = os.path.join(_HERE, "..", "app", "listener", "tier1_rules.py")
    spec = importlib.util.spec_from_file_location("tier1_rules", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["tier1_rules"] = mod
    spec.loader.exec_module(mod)
    return mod


def read_set(path: str) -> list[dict]:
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
            if "text" not in row or "label" not in row:
                raise SystemExit(f"{path}:{n}: needs 'text' and 'label'")
            rows.append(row)
    return rows


def evaluate(rows: list[dict], match) -> dict:
    fired = defaultdict(int)
    correct = defaultdict(int)
    wanted = defaultdict(int)           # rows labelled with a rule
    hit = defaultdict(int)              # rows labelled with a rule where THAT rule fired
    wrong = []                          # (text, step, label, fired_rule)
    for row in rows:
        label = row["label"]
        m = match(row["text"], row.get("step"))
        got = m.rule if m else None
        if label != "none":
            wanted[label] += 1
        if got:
            fired[got] += 1
            if got == label:
                correct[got] += 1
                hit[label] += 1
            else:
                wrong.append((row["text"], row.get("step"), label, got))
    rules = {}
    for name in sorted(set(fired) | set(wanted)):
        f, c, w = fired[name], correct[name], wanted[name]
        rules[name] = {
            "fired": f, "correct": c,
            "precision": (c / f) if f else None,
            "labelled": w, "recall": (hit[name] / w) if w else None,
        }
    total = len(rows)
    answered = sum(fired.values())
    return {
        "messages": total,
        "answered_by_rules": answered,
        "coverage": (answered / total) if total else None,
        "rules": rules,
        "wrong": [{"text": t, "step": s, "label": l, "fired": g} for t, s, l, g in wrong],
    }


def _pct(x):
    return "  n/a" if x is None else f"{x * 100:5.1f}%"


def verdicts(report: dict) -> list[str]:
    out = []
    for name, r in report["rules"].items():
        if r["precision"] is None:
            out.append(f"{name}: never fired on this set")
        elif r["precision"] < PRECISION_BAR:
            out.append(f"{name}: precision {r['precision'] * 100:.1f}% is under {PRECISION_BAR * 100:.0f}%, keep it in shadow")
        elif r["fired"] < MIN_SAMPLES:
            out.append(f"{name}: precision ok but only {r['fired']} fired cases (need {MIN_SAMPLES}+), keep it in shadow")
        else:
            out.append(f"{name}: OK to go live ({r['fired']} cases at {r['precision'] * 100:.1f}%)")
    return out


def render(report: dict) -> str:
    lines = [
        f"Golden set: {report['messages']} messages, {report['answered_by_rules']} answered by a rule "
        f"(coverage {_pct(report['coverage']).strip()})",
        "",
        f"{'rule':<10}{'fired':>7}{'correct':>9}{'precision':>11}{'labelled':>10}{'recall':>9}",
    ]
    for name, r in report["rules"].items():
        lines.append(f"{name:<10}{r['fired']:>7}{r['correct']:>9}{_pct(r['precision']):>11}{r['labelled']:>10}{_pct(r['recall']):>9}")
    lines += ["", "Verdict per rule (bar: %d%% precision, %d+ fired cases):" % (PRECISION_BAR * 100, MIN_SAMPLES)]
    lines += [f"  - {v}" for v in verdicts(report)]
    if report["wrong"]:
        lines += ["", f"Wrong firings ({len(report['wrong'])}): a rule answered what should have gone to the LLM or another rule"]
        for w in report["wrong"]:
            lines.append(f"  - {w['text']!r} (step={w['step']}): labelled {w['label']}, rule {w['fired']} fired")
    else:
        lines += ["", "No wrong firings."]
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Precision of the Tier 1 rules on a golden set.")
    ap.add_argument("golden", nargs="?", default=_DEFAULT_SET, help="JSONL golden set (default: tests/golden/tier1_seed.jsonl)")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    args = ap.parse_args(argv)
    report = evaluate(read_set(args.golden), _load_rules().match)
    is_seed = os.path.abspath(args.golden) == os.path.abspath(_DEFAULT_SET)
    if is_seed and not args.json:
        print("NOTE: this is the hand-written seed set, written together with the rules. It checks the rules still\n"
              "behave, it does NOT prove they are safe. Run on real, labelled messages (nlu_logs) before going live.\n")
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else render(report))
    under = any(r["precision"] is not None and r["precision"] < PRECISION_BAR for r in report["rules"].values())
    return 1 if under else 0


if __name__ == "__main__":
    sys.exit(main())
