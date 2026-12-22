"""
app/llm/pii_detector.py
------------------------
Personal-data detector for the Tier 2 cache and for masking text before it goes to an LLM provider
(board WHATSAPP-7, design: docs/pii-detector-design.md). Pure functions, standard library only, no
settings, no I/O, so it can be tested and scored without the app.

    check(text)  -> PiiResult(clean, categories)   gate: may this message touch the cache at all?
    mask(text)   -> str | None                     mobile numbers, long ID numbers and introduced names
                                                   become <PHONE> / <NAME>; None when masking failed

Rules of the design that the code keeps:
  - "Unsure means dirty": check() fails toward dirty, also on any error or a non-string input.
  - mask() never raises. It returns None on any error; the caller must then send nothing to the
    provider and use the live path.
  - A doctor's name ("Dr. Ashok Sharma") is never masked. A 6-digit pincode is not masked ("Purnea 854301"
    still reaches the model), but it IS dirty for the cache (the digit rule is the safe side).
  - A bare name with no introduction phrase cannot be found by rules (known limit, see the design).
  - Nothing here logs or stores the message.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# Devanagari and Bengali digits -> 0-9. The mapping is 1:1 per character, so positions found in the
# converted text are valid positions in the original text.
_DIGITS = {ord(c): str(i) for i, c in enumerate("०१२३४५६७८९")}
_DIGITS.update({ord(c): str(i) for i, c in enumerate("০১২৩৪৫৬৭৮৯")})

# A letter of any script we serve. \w alone misses Devanagari and Bengali vowel signs, so name words
# would be cut in the middle; these ranges keep them whole (danda U+0964/0965 and digits excluded).
_L = r"(?:[^\W\d_]|[\u0900-\u0963\u0966-\u097F\u0980-\u09FF])"
_WORD = rf"{_L}+"

# --- categories -----------------------------------------------------------------------------------
# 6 or more digits; ONE space or dash is allowed between two digits ("98765 43210"), anything else
# ends the number, so "10 baje, 15 din, 20 saal" is not joined.
_DIGIT_RUN = re.compile(r"(?<!\d)\+?\d(?:[ \-]?\d){5,}(?!\d)")
_EMAIL = re.compile(r"[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+")
_ABHA_ADDR = re.compile(r"[\w.\-]+@(?:abdm|sbx)\b", re.IGNORECASE)

# Introduction phrases. STRONG ones say "my/this person's name": the next word really is a name, so it is
# gated AND masked. GENERIC ones ("naam Rahul", "name: X") are gate only: they also appear in "doctor ka
# naam Nizami" or "name of the hospital", where nothing must be masked (a doctor's name is never masked).
_STOP = (r"hai|hain|h|hu|hun|hoon|he|ji|and|aur|ko|ka|ki|ke|i|main|me|is|has|have|am|was|of|the|for|kya|"
         r"batao|bataiye|btao|pata|"
         r"है|हैं|हूँ|हूं|जी|और|को|का|की|के|मैं|আমি|এবং|হয়|আছে")
_STRONG_PHRASE = (r"my name is|my name's|mera naam|mera nam|mere naam|meri naam|amar naam|amar nam|"
                  r"s/o|d/o|w/o|c/o|father'?s name|pita ka naam|pita ji ka naam|patient'?s name|patient ka naam|"
                  r"मेरा नाम|पिता का नाम|मरीज़ का नाम|আমার নাম|বাবার নাম")
_GENERIC_PHRASE = r"naam|nam|name|नाम|নাম"
_AFTER = (rf"[ \t]*[:\-]?[ \t]*(?:(?:hai|है|হয়|আছে)[ \t]+)?"
          rf"(?P<name>(?!(?:{_STOP})(?!{_L})){_WORD}(?:[ \t]+(?!(?:{_STOP})(?!{_L})){_WORD})?)")
_NAME_AFTER_PHRASE = re.compile(rf"(?i)(?<!{_L})(?:{_STRONG_PHRASE})(?!{_L}){_AFTER}")
_NAME_GENERIC = re.compile(rf"(?i)(?<!{_L})(?:{_GENERIC_PHRASE})(?!{_L}){_AFTER}")
_DOCTOR_WORD = re.compile(r"(?i)(?:\bdoctor|\bdr\b|\bdr\.|डॉक्टर|ডাক্তার|\bhospital|\bclinic|\bcentre|\bcenter)\W*(?:\w+\W+){0,2}$")


def _generic_names(t: str):
    """GENERIC phrase matches that are not about a doctor or a place ("doctor ka naam Nizami")."""
    for m in _NAME_GENERIC.finditer(t):
        if not _DOCTOR_WORD.search(t[max(0, m.start() - 30):m.start()]):
            yield m


# "I am Rahul", "I'm Priya", "main Rahul hoon": weak (could be "I am sick"), so gate only, and only when
# the next word is capitalised.
_WEAK_NAME = re.compile(r"(?<![A-Za-z])(?:I am|I'm|Im|This is|this is|main|Main)[ \t]+[A-Z][a-z]{2,}")
# "Aquib, 25, Male"
_NAME_AGE_GENDER = re.compile(
    rf"(?i)(?<!{_L})(?P<name>{_WORD})[ \t]*[,/\-]?[ \t]*\d{{1,3}}[ \t]*(?:yrs?|years?|saal|sal|বছর|साल)?[ \t]*[,/\-]?[ \t]*"
    r"(?:male|female|m|f|man|woman|boy|girl|ladka|ladki|purush|mahila|पुरुष|महिला|ছেলে|মেয়ে)(?!" + _L + r")"
)
_DOB = re.compile(
    r"(?<!\d)\d{1,2}[/\-.]\d{1,2}[/\-.](?:\d{4}|\d{2})(?!\d)"
    r"|(?i:\b(?:dob|d\.o\.b|date of birth|born|janm|janam|जन्म|জন্ম)\b)[^\n]{0,15}?(?:\d{4}|\d{1,2}[/\-.]\d{1,2})"
)
_ADDRESS = re.compile(
    r"(?i)(?<![A-Za-z])(?:house|flat|ward|plot|room|floor|h\.? ?no\.?|door)[ \t]*(?:no\.?|number|#)?[ \t]*[:\-]?[ \t]*\d+[A-Za-z]?\b"
    r"|(?<![A-Za-z])(?:gali|galli|mohalla|mohalle|muhalla|mahalla|colony|nagar)[ \t]+(?:no\.?[ \t]*)?\w+"
    r"|(?<![A-Za-z])near[ \t]+(?!me\b|by\b|my\b|here\b|hospital\b)\w+"
)

# 10 or more digits (mobile with +91 or 0, Aadhaar, ABHA number) are masked as a phone number.
_MASK_MIN_DIGITS = 10


@dataclass(frozen=True)
class PiiResult:
    clean: bool
    categories: tuple[str, ...] = ()      # sorted, e.g. ("name", "phone")


def check(text) -> PiiResult:
    """Gate: clean=True only when no personal-data rule matched. Any problem counts as dirty."""
    try:
        if not isinstance(text, str):
            return PiiResult(False, ("error",))
        t = text.translate(_DIGITS)
        found = set()
        if _DIGIT_RUN.search(t):
            found.add("phone")
        if _EMAIL.search(t) or _ABHA_ADDR.search(t):
            found.add("email")
        if (_NAME_AFTER_PHRASE.search(t) or next(_generic_names(t), None) or _WEAK_NAME.search(t)
                or _NAME_AGE_GENDER.search(t)):
            found.add("name")
        if _DOB.search(t):
            found.add("dob")
        if _ADDRESS.search(t):
            found.add("address")
        return PiiResult(not found, tuple(sorted(found)))
    except Exception:
        return PiiResult(False, ("error",))


def mask(text) -> str | None:
    """Text with mobile/ID numbers as <PHONE>, e-mails as <EMAIL> and introduced names as <NAME>.
    Returns None if anything goes wrong; the caller must then not send the text to a provider."""
    try:
        if not isinstance(text, str):
            return None
        t = text.translate(_DIGITS)                      # same length as `text`
        spans: list[tuple[int, int, str]] = []
        for rx in (_ABHA_ADDR, _EMAIL):
            spans += [(m.start(), m.end(), "<EMAIL>") for m in rx.finditer(t)]
        for m in _DIGIT_RUN.finditer(t):
            if sum(c.isdigit() for c in m.group()) >= _MASK_MIN_DIGITS:
                spans.append((m.start(), m.end(), "<PHONE>"))
        for m in _NAME_AFTER_PHRASE.finditer(t):
            spans.append((m.start("name"), m.end("name"), "<NAME>"))
        for m in _generic_names(t):                      # "naam: Sunita" is masked, "naam Sunita" is gate only
            if ":" in t[m.start():m.start("name")]:
                spans.append((m.start("name"), m.end("name"), "<NAME>"))
        for m in _NAME_AGE_GENDER.finditer(t):
            spans.append((m.start("name"), m.end("name"), "<NAME>"))
        out, pos = [], 0
        for start, end, token in sorted(spans):
            if start < pos:                              # overlaps one already replaced: keep the first
                continue
            out.append(text[pos:start])
            out.append(token)
            pos = end
        out.append(text[pos:])
        return "".join(out)
    except Exception:
        return None
