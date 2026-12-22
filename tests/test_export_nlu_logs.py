"""
Checks for scripts/export_nlu_logs.py. No network, no DB, no env vars.
Run directly: python3 tests/test_export_nlu_logs.py
"""
import csv
import importlib.util
import io
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
spec = importlib.util.spec_from_file_location("export_nlu_logs", os.path.join(ROOT, "scripts/export_nlu_logs.py"))
ex = importlib.util.module_from_spec(spec)
sys.modules["export_nlu_logs"] = ex
spec.loader.exec_module(ex)

failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
        print(f"FAIL: {msg}")


# The query is one read-only SELECT and never touches the two excluded columns.
q = ex.QUERY.lower()
check(q.lstrip().startswith("select"), "query is a SELECT")
check(not any(w in q for w in ("insert", "update ", "delete", "drop ", "alter ", "truncate", "exec")), "query writes nothing")
check("phone_number" not in q and "session_id" not in q, "query never selects phone_number or session_id")
check(ex.COLUMNS == ("utterance", "detected_intent", "routed_step", "is_correct", "user_feedback"), "the five wanted columns")

# Masking.
m = lambda s: ex.mask(s)[0]
check(m("call me 9876543210 please") == "call me <PHONE> please", "10-digit mobile")
check(m("+91 98765 43210") == "<PHONE>", "mobile with +91 and spaces")
check(m("९८७६५४३२१०") == "<PHONE>", "Devanagari digits")
check(m("৯৮৭৬৫৪৩২১০") == "<PHONE>", "Bengali digits")
check(m("10 baje 15 din 20 saal") == "10 baje 15 din 20 saal", "separate small numbers stay")
check(m("a.b@gmail.com") == "<EMAIL>", "email")
check(m("rahul@abdm") == "<EMAIL>", "ABHA address")
check(m("my name is Priya Sharma") == "my name is <NAME>", "name after an introduction phrase")
check(m("mera naam Rahul hai") == "mera naam <NAME> hai", "hinglish name phrase")
check(m("sir dard hai") == "sir dard hai", "plain symptom is untouched")
check(m("Dr Ashok Sharma ko dikhana hai") == "Dr Ashok Sharma ko dikhana hai", "doctor name is untouched")

# CSV shape: five columns, one line per row, NULL is_correct is blank, masking applied.
buf = io.StringIO()
stats = ex.export([("hi\nthere 9876543210", "greeting", "welcome", None, None),
                   ("no", "out_of_scope", "confirming", 0, "user_negation")], csv.writer(buf))
rows = list(csv.reader(io.StringIO(buf.getvalue())))
check(rows[0] == list(ex.COLUMNS), "header row")
check(rows[1] == ["hi there <PHONE>", "greeting", "welcome", "", ""], "row 1 masked, single line, blank NULL")
check(rows[2] == ["no", "out_of_scope", "confirming", "0", "user_negation"], "row 2 kept")
check(stats["rows"] == 2 and stats["phone"] == 1, "counts")

# --print-query connects to nothing and needs no env var.
os.environ.pop("SQLSERVER_CONN_STRING", None)
check(ex.main(["--print-query"]) == 0, "--print-query works without a connection string")
check(ex.main([]) == 2, "no connection string: stops, runs nothing")
check(ex.main(["--since", "yesterday"]) == 2, "bad date is refused")

print("\n" + "=" * 50)
if failures:
    print(f"FAILED ({len(failures)}):")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("PASSED — all checks passed")
