"""
Checks for app/llm/pii_detector.py and scripts/pii_score.py. No network, no DB, no env vars.
Run directly: python3 tests/test_pii_detector.py
"""
import importlib.util
import os
import subprocess
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


pii = _load("pii_detector", "app/llm/pii_detector.py")
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
        print(f"FAIL: {msg}")


def dirty(text, cat):
    r = pii.check(text)
    check((not r.clean) and cat in r.categories, f"{text!r} should be dirty ({cat}), got {r}")


def clean(text):
    r = pii.check(text)
    check(r.clean, f"{text!r} should be clean, got {r}")


# --- gate: every category ---
for t in ("9876543210", "+91 98765 43210", "98765-43210", "९८७६५४३२१०", "আমার নম্বর ৯৮৭৬৫৪৩২১০", "1234 5678 9012",
          "91-1234-5678-9012", "Purnea 854301"):
    dirty(t, "phone")
for t in ("a.b@gmail.com", "rahul@abdm", "priya@sbx"):
    dirty(t, "email")
for t in ("mera naam Rahul hai", "my name is Priya Sharma", "naam: Sunita", "s/o Ramesh", "मेरा नाम राहुल है",
          "আমার নাম রাহুল", "I am Rahul", "Aquib, 25, Male", "naam Rahul"):
    dirty(t, "name")
for t in ("12/03/1990", "born 1990", "DOB: 01.01.85"):
    dirty(t, "dob")
for t in ("house no 12", "flat 4B", "ward 7", "near railway station", "gali no 5"):
    dirty(t, "address")

# --- gate: things that must stay cacheable ---
for t in ("10 baje, 15 din, 20 saal", "sir dard hai", "Dr. Ashok Sharma ke saath appointment", "dusre doctor ka naam Nizami",
          "hospital ka naam batao", "name of the hospital", "i am sick", "near me doctor", "Purnea", "hello", "",
          "bukhar hai 3 din se", "डॉक्टर का नाम निज़ामी"):
    clean(t)

# --- failures count as dirty, never as clean ---
for bad in (None, 123, b"bytes"):
    r = pii.check(bad)
    check((not r.clean) and r.categories == ("error",), f"{bad!r} must be dirty (error)")
    check(pii.mask(bad) is None, f"mask({bad!r}) must return None")

# --- mask ---
M = {
    "mera naam Rahul hai": "mera naam <NAME> hai",
    "my name is Priya Sharma": "my name is <NAME>",
    "naam: Sunita": "naam: <NAME>",
    "9876543210": "<PHONE>",
    "call +91 98765 43210 please": "call <PHONE> please",
    "९८७६५४३२१० pe call karo": "<PHONE> pe call karo",
    "1234 5678 9012": "<PHONE>",
    "mail a.b@gmail.com": "mail <EMAIL>",
    "mera naam Rahul hai aur number 9876543210": "mera naam <NAME> hai aur number <PHONE>",
    "Purnea 854301": "Purnea 854301",                                  # pincode is not masked
    "Dr. Ashok Sharma ke saath": "Dr. Ashok Sharma ke saath",        # a doctor is never masked
    "dusre doctor ka naam Nizami": "dusre doctor ka naam Nizami",
    "10 baje, 15 din, 20 saal": "10 baje, 15 din, 20 saal",
    "sir dard hai": "sir dard hai",
    "मेरा नाम राहुल है": "मेरा नाम <NAME> है",
    "": "",
}
for src, want in M.items():
    got = pii.mask(src)
    check(got == want, f"mask({src!r}) = {got!r}, expected {want!r}")
# the original text is untouched outside the replaced spans, also when digits are in another script
check(pii.mask("९८७६५४३२१० aur ३ din") == "<PHONE> aur ३ din", "other Devanagari digits stay as typed")
# masked text never contains the number or the name
out = pii.mask("mera naam Rahul Kumar hai, 9876543210")
check("Rahul" not in out and "9876543210" not in out, "masked text must not hold the name or the number")
# a masked text is itself clean of phone numbers
check("phone" not in pii.check(out).categories, "no phone number left after masking")

# --- scoring script runs, and a missed row fails it ---
score = os.path.join(ROOT, "scripts", "pii_score.py")
r = subprocess.run([sys.executable, score], capture_output=True, text=True, cwd=ROOT)
check(r.returncode == 0, f"pii_score.py on the synthetic set should pass:\n{r.stdout}\n{r.stderr}")
check("synthetic only" in r.stdout, "pii_score.py must say synthetic data is not proof")
r2 = subprocess.run([sys.executable, score, "--require-real"], capture_output=True, text=True, cwd=ROOT)
check(r2.returncode == 1, "--require-real must fail while there are no real rows")

print("=" * 50)
if failures:
    print(f"FAILED: {len(failures)}")
    sys.exit(1)
print("PASSED — all checks passed")
