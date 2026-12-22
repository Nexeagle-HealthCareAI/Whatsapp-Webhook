#!/usr/bin/env python3
"""
Read-only export of dbo.nlu_logs for the Tier 1 golden set (board item WHATSAPP-6).

    # 1. See the query and the settings. Connects to nothing.
    python3 scripts/export_nlu_logs.py --print-query

    # 2. Run it where the DB is reachable (the bot container already holds SQLSERVER_CONN_STRING;
    #    the image does not ship scripts/, so feed the file on stdin):
    docker exec -i booking-worker python - --since 2026-11-01 --limit 5000 \
        < scripts/export_nlu_logs.py > nlu_export.csv

Output is CSV on stdout with exactly these columns:
    utterance, detected_intent, routed_step, is_correct, user_feedback
phone_number and session_id are never selected. Counts and warnings go to stderr.

The script only runs one SELECT. It never writes, updates or deletes, and it reads the connection
string from the environment (SQLSERVER_CONN_STRING); it does not accept one on the command line and
it never prints it.

PII: an utterance is text the patient typed, so it can hold a phone number, an email or a name.
By default the script masks mobile and long digit runs, emails, and names that follow an
introduction phrase ("my name is", "mera naam", "naam:", "s/o"). A bare name with no phrase cannot be
found by rules, so READ THE FILE before it leaves the machine it was made on.

What the columns mean (from app/conversation/__init__.py and app/db/analytics.py):
  - Only messages that reach the NLU step are logged. Exact commands handled before it ("back",
    "cancel", "quit", button taps) are NOT in this table.
  - is_correct is NOT an intent label. It is set only by weak signals: 0 when the next message was
    a negation, "cancel" or "back"; 1 or 0 when a booking was made and the extracted doctor name did
    or did not match. Most rows are NULL. The golden set still needs hand labels.
"""
from __future__ import annotations

import argparse
import csv
import os
import re
import sys

COLUMNS = ("utterance", "detected_intent", "routed_step", "is_correct", "user_feedback")

# TOP (?) and the date are bound parameters. No phone_number, no session_id.
QUERY = """\
SELECT TOP (?)
       utterance, detected_intent, routed_step, is_correct, user_feedback
FROM   dbo.nlu_logs
WHERE  created_at >= ?
  AND  utterance IS NOT NULL
  AND  LEN(LTRIM(RTRIM(utterance))) > 0
ORDER BY created_at DESC;"""

_DIGIT_MAP = {ord(c): str(i) for i, c in enumerate("०१२३४५६७८९")}
_DIGIT_MAP.update({ord(c): str(i) for i, c in enumerate("০১২৩৪৫৬৭৮৯")})
_PHONE = re.compile(r"(?<![\w])\+?\d(?:[ \-]?\d){5,}(?![\w])")     # 6+ digits, one space/dash inside
_EMAIL = re.compile(r"[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+")
_ABHA_ADDR = re.compile(r"[\w.\-]+@(?:abdm|sbx)\b", re.IGNORECASE)
_NAME = re.compile(
    r"(?i)\b(my name is|mera naam|mera nam|amar naam|naam|name|s/o|d/o|w/o)\b\s*:?\s*"
    r"(?:hai\s+)?([^\W\d_]+(?:\s+(?!(?:hai|hain|h|hu|hun|hoon|he|ji|and|aur|ko|ka|ki|i|main|me|is|has|have)\b)[^\W\d_]+)?)"
)


def mask(text: str) -> tuple[str, dict]:
    """Return (masked text, counts). Never raises."""
    counts = {"phone": 0, "email": 0, "name": 0}
    try:
        t = text.translate(_DIGIT_MAP)
        t, counts["email"] = _EMAIL.subn("<EMAIL>", _ABHA_ADDR.sub("<EMAIL>", t))
        t, counts["phone"] = _PHONE.subn("<PHONE>", t)
        t, counts["name"] = _NAME.subn(lambda m: f"{m.group(1)} <NAME>", t)
        return t, counts
    except Exception:
        return "<UNMASKABLE>", counts


def export(rows, writer, do_mask: bool = True) -> dict:
    stats = {"rows": 0, "phone": 0, "email": 0, "name": 0, "unmaskable": 0}
    writer.writerow(COLUMNS)
    for utterance, intent, step, ok, feedback in rows:
        text = utterance or ""
        if do_mask:
            text, c = mask(text)
            for k in ("phone", "email", "name"):
                stats[k] += c[k]
            stats["unmaskable"] += text == "<UNMASKABLE>"
        text = " ".join(text.split())            # one line per row, so the CSV stays easy to label
        writer.writerow([text, intent, step, "" if ok is None else int(ok), feedback or ""])
        stats["rows"] += 1
    return stats


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--since", default="2000-01-01", help="only rows created on or after this date (YYYY-MM-DD)")
    ap.add_argument("--limit", type=int, default=5000, help="most recent N rows (default 5000)")
    ap.add_argument("--no-mask", action="store_true", help="do NOT mask phone, email, names (not recommended)")
    ap.add_argument("--print-query", action="store_true", help="print the query and settings, connect to nothing")
    args = ap.parse_args(argv)

    if args.limit < 1 or args.limit > 100000:
        print("--limit must be between 1 and 100000", file=sys.stderr)
        return 2
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.since):
        print("--since must look like 2026-11-01", file=sys.stderr)
        return 2

    if args.print_query:
        print(QUERY)
        print(f"\n-- TOP = {args.limit}, created_at >= {args.since}, masking = {'off' if args.no_mask else 'on'}")
        print("-- columns:", ", ".join(COLUMNS), "(no phone_number, no session_id)")
        return 0

    conn_str = os.environ.get("SQLSERVER_CONN_STRING")
    if not conn_str:
        print("SQLSERVER_CONN_STRING is not set in this environment; nothing was run.", file=sys.stderr)
        return 2
    import pyodbc                                  # imported late: --print-query needs no driver

    conn = pyodbc.connect(conn_str, autocommit=True, timeout=15)
    try:
        cur = conn.cursor()
        cur.execute(QUERY, (args.limit, args.since))
        stats = export(cur.fetchall(), csv.writer(sys.stdout), do_mask=not args.no_mask)
    finally:
        conn.close()
    print(f"exported {stats['rows']} rows; masked phone={stats['phone']} email={stats['email']} "
          f"name={stats['name']} unmaskable={stats['unmaskable']}", file=sys.stderr)
    print("Read the file before sharing it: a name with no introduction phrase is not masked.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
