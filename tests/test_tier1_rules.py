"""
Checks for app/listener/tier1_rules.py and scripts/tier1_precision.py. No network, no DB, no env vars.
Run directly: python3 tests/test_tier1_rules.py
"""
import importlib.util
import io
import json
import logging
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


t1 = _load("tier1_rules", "app/listener/tier1_rules.py")
prec = _load("tier1_precision", "scripts/tier1_precision.py")

failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
        print(f"FAIL: {msg}")
    else:
        print(f"PASS: {msg}")


def rule(text, step=None):
    m = t1.match(text, step)
    return m.rule if m else None


# --- normalise -------------------------------------------------------------------------------
check(t1.normalise("  Hello!! 👋 ") == "hello", "normalise drops punctuation, emoji and extra spaces")
check(t1.normalise("हाँ") == "हाँ", "normalise keeps Devanagari vowel signs (combining marks)")
check(t1.normalise("") == "" and t1.normalise(None) == "", "normalise is safe on empty and None")

# --- whole-message matching ---------------------------------------------------------------
for text, want in [("Hello", "greeting"), ("hiii", "greeting"), ("Namaste ji", "greeting"), ("नमस्ते", "greeting"),
                   ("Good morning", "greeting"), ("Thank you so much", "thanks"), ("शुक्रिया", "thanks"),
                   ("Bye", "bye"), ("go back", "back"), ("पीछे", "back"), ("menu", "back"),
                   ("cancel my appointment", "cancel"), ("appointment cancel karna hai", "cancel")]:
    check(rule(text) == want, f"{text!r} -> {want}")

# A rule never fires on a message that has anything more in it.
for text in ["hi I need a cardiologist", "hello, book an appointment", "thanks but cancel my booking",
             "back pain ho raha hai", "bye the way what is the fee", "no appointment available kya",
             "cancel", "quit", "cancel kar do", "good morning I have fever"]:
    check(rule(text) is None, f"{text!r} is left to the LLM")

check(rule("hello " * 20) is None, "a long message is never a bare greeting")
check(rule("") is None and rule("   ") is None and rule("👍") is None, "empty or emoji-only messages do not match")

# --- valid_steps -----------------------------------------------------------------------------
check(rule("yes", "confirming") == "yes", "yes fires on a confirmation step")
check(rule("haan", "confirming_language") == "yes", "haan fires on confirming_language")
check(rule("no", "confirming") == "no", "no fires on a confirmation step")
check(rule("yes") is None, "yes does not fire with no step known")
check(rule("yes", "choosing_location") is None, "yes does not fire on a non-confirmation step")
check(rule("no", "awaiting_symptom") is None, "no does not fire on a non-confirmation step")
check(rule("hello", "choosing_location") == "greeting", "greeting has no step limit")

# --- intents map to what the live classifier returns -----------------------------------------
check(t1.match("hello").intent == "greeting", "greeting maps to the greeting intent")
check(t1.match("back").intent == "navigate_back", "back maps to navigate_back")
check(t1.match("cancel my appointment").intent == "cancel_appointment", "cancel maps to cancel_appointment")
check(t1.match("thanks").intent == "greeting", "thanks maps to greeting (WHATSAPP-6 decision)")

# --- every rule's intent exists in the bot's intent registry ---------------------------------
try:
    sys.path.insert(0, ROOT)
    os.environ.setdefault("PYTHONPATH", ROOT)
    from app.listener.nlu_config import INTENT_REGISTRY
    check(all(r.intent in INTENT_REGISTRY for r in t1.RULES), "every rule intent is a real INTENT_REGISTRY intent")
except Exception as exc:                       # registry import needs no network; skip only if the package layout differs
    print(f"SKIP: INTENT_REGISTRY check ({exc})")

# --- shadow_log: logs, holds no text, never raises -------------------------------------------
stream = io.StringIO()
handler = logging.StreamHandler(stream)
lg = logging.getLogger("tier1_rules")
lg.addHandler(handler)
lg.setLevel(logging.INFO)
t1.shadow_log("Namaste", "greeting")
t1.shadow_log("hi I need a cardiologist", "book_appointment")
t1.shadow_log("thanks", "describe_symptom")
lines = [ln for ln in stream.getvalue().splitlines() if ln.startswith("tier1_shadow ")]
check(len(lines) == 3, "shadow_log writes one line per message")
ev = [json.loads(ln[len("tier1_shadow "):]) for ln in lines]
check(ev[0] == {"rule": "greeting", "rule_intent": "greeting", "live_intent": "greeting", "match": True}, "agreement is logged")
check(ev[1] == {"rule": None, "rule_intent": None, "live_intent": "book_appointment", "match": None}, "no rule fired is logged with match null")
check(ev[2]["match"] is False, "disagreement with the live intent is logged")
check("Namaste" not in stream.getvalue() and "cardiologist" not in stream.getvalue(), "no message text is ever logged")
lg.removeHandler(handler)
try:
    t1.shadow_log(None, None)
    check(True, "shadow_log never raises on bad input")
except Exception:
    check(False, "shadow_log never raises on bad input")

# --- precision script ------------------------------------------------------------------------
rows = prec.read_set(prec._DEFAULT_SET)
check(len(rows) >= 100, "the seed golden set has 100+ rows")
labels = {r["label"] for r in rows}
check({"greeting", "thanks", "bye", "yes", "no", "back", "cancel", "none"} <= labels, "the seed set covers every rule and the negatives")
rep = prec.evaluate(rows, t1.match)
check(not rep["wrong"], "no wrong firings on the seed set")
check(all(r["precision"] == 1.0 for r in rep["rules"].values() if r["fired"]), "every rule is 100% on the seed set")

bad = prec.evaluate([{"text": "hello sir", "step": None, "label": "none"},
                     {"text": "hello", "step": None, "label": "greeting"}], t1.match)
check(bad["rules"]["greeting"]["precision"] == 0.5 and len(bad["wrong"]) == 1, "a wrong firing lowers precision and is listed")
check(any("keep it in shadow" in v for v in prec.verdicts(bad)), "a rule under the bar is kept in shadow")
few = prec.evaluate([{"text": "hello", "step": None, "label": "greeting"}], t1.match)
check(any("only 1 fired" in v for v in prec.verdicts(few)), "a rule with too few cases is kept in shadow")
check(prec.main([prec._DEFAULT_SET, "--json"]) == 0, "the script exits 0 when every rule meets the bar")

print("\n" + "=" * 50)
if failures:
    print(f"FAILED ({len(failures)}):")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("PASSED — all checks passed")
