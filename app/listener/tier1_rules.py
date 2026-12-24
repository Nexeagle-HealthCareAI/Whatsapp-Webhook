"""
Tier 1 rules: answer a handful of very short, very common messages without calling an LLM.

    match("Hello!!")             -> Tier1Match(rule="greeting", intent="greeting")
    match("thank you ji")        -> Tier1Match(rule="thanks", intent="greeting")   # thanks counts as a greeting
    match("yes", step="confirming") -> Tier1Match(rule="yes", ...)
    match("hi I need a cardiologist") -> None      # more than a greeting: the LLM decides

Why it is small and strict (LLD Tier 1): a rule is only worth having if it is almost never wrong.
Every rule is a WHOLE-MESSAGE match (the message, after trimming, must be exactly the phrase and
nothing else), so "hi, I need a cardiologist" is never a greeting. A rule goes live only after
scripts/tier1_precision.py shows 99% or better on the golden set; until then it only runs in
shadow mode (see shadow_log) and never changes a reply.

Pure functions, no I/O, standard library only. Message text is never logged.
"""
from __future__ import annotations

import json
import logging
import re
import unicodedata
from dataclasses import dataclass

logger = logging.getLogger("tier1_rules")

# The conversation steps where a bare "yes" / "no" means "answer to the question I just asked".
# Anywhere else a lone "yes" is ambiguous, so those rules do not fire there.
CONFIRM_STEPS = frozenset({"confirming", "confirming_language", "confirming_followup_booking"})


@dataclass(frozen=True)
class Rule:
    name: str                           # the Tier 1 label, e.g. "greeting"
    intent: str                         # what the live LLM classifier is expected to return for it
    pattern: re.Pattern                 # matched against the whole normalised message
    valid_steps: frozenset | None = None   # None = any step; otherwise only these steps


@dataclass(frozen=True)
class Tier1Match:
    rule: str
    intent: str


# A polite tail that does not change the meaning: "thanks ji", "hello sir", "hi doctor".
_TAIL = r"(?: (?:ji|sir|madam|mam|maam|team|doctor|dr))?"


def _rx(body: str) -> re.Pattern:
    return re.compile(rf"^(?:{body}){_TAIL}$", re.IGNORECASE)


RULES: tuple[Rule, ...] = (
    Rule("greeting", "greeting", _rx(
        r"h+i+|h+e+l+o+|h+e+y+|hlo|helo|hii+|namaste|namaskar|namaskaram|pranam|"
        r"good (?:morning|afternoon|evening|night)|gm|"
        r"नमस्ते|नमस्कार|हेलो|हैलो|हाय|হ্যালো|নমস্কার"
    )),
    Rule("thanks", "greeting", _rx(
        r"thanks?|thanks a lot|thank you(?: so much| very much)?|thankyou|thank u|thanku|thx|tnx|ty|"
        r"shukriya|shukria|dhanyavad|dhanyawad|dhanyavaad|"
        r"धन्यवाद|शुक्रिया|ধন্যবাদ"
    )),
    Rule("bye", "out_of_scope", _rx(
        r"bye+|bye bye|goodbye|good bye|tata|alvida|ok bye|okay bye|see you|"
        r"अलविदा|বিদায়"
    )),
    Rule("yes", "out_of_scope", _rx(
        r"yes|y|yeah|yep|yup|sure|ok|okay|ok(?:ay)? done|confirm|confirmed|"
        r"ha+n?|haa+n+|han+ji|ji ha+n?|ji|theek hai|thik hai|theek|thik|"
        r"हाँ|हां|हा|जी|जी हाँ|जी हां|ठीक है|হ্যাঁ|হ্যা|ঠিক আছে"
    ), CONFIRM_STEPS),
    Rule("no", "out_of_scope", _rx(
        r"no|n|nope|nah|nahi|nahin|nhi|na|nahi ji|"
        r"नहीं|नही|ना|না|নাহ"
    ), CONFIRM_STEPS),
    Rule("back", "navigate_back", _rx(
        r"back|go back|previous|prev|wapas|wapis|wapas jao|piche|peeche|pichhe|piche jao|menu|main menu|"
        r"पीछे|वापस|मेनू|পিছনে|ফিরে যান"
    )),
    Rule("cancel", "cancel_appointment", _rx(
        r"cancel (?:my |the |this )?(?:appointment|booking|appt)|"
        r"(?:my |mera |meri )?(?:appointment|booking|appt) cancel(?: kar(?:na|o|do|dijiye)?(?: hai| h)?)?"
    )),
)

_RULES_BY_NAME = {r.name: r for r in RULES}

def normalise(text: str) -> str:
    """Lower-case, NFKC, drop punctuation, symbols and emoji, collapse spaces. '  Hello!! 👋 ' -> 'hello'.
    Letters, digits and combining marks are kept, so Devanagari and Bengali vowel signs survive."""
    if not text:
        return ""
    t = unicodedata.normalize("NFKC", text).casefold()
    kept = "".join(ch if unicodedata.category(ch)[0] in ("L", "N", "M") else " " for ch in t)
    return " ".join(kept.split())


def match(text: str, step: str | None = None) -> Tier1Match | None:
    """The first rule that matches the whole message, or None (let the LLM decide).
    `step` is the conversation step the user is on; rules with valid_steps only fire on those steps."""
    norm = normalise(text)
    if not norm or len(norm) > 60:          # long messages are never a bare greeting/thanks/yes
        return None
    for rule in RULES:
        if rule.valid_steps is not None and step not in rule.valid_steps:
            continue
        if rule.pattern.match(norm):
            return Tier1Match(rule=rule.name, intent=rule.intent)
    return None


def shadow_log(text: str, live_intent: str | None, step: str | None = None) -> None:
    """Shadow mode: log whether a rule would have fired and whether it agrees with the live
    classifier. Never changes the reply. Holds no message text. Never raises."""
    try:
        m = match(text, step)
        logger.info("tier1_shadow %s", json.dumps({
            "rule": m.rule if m else None,
            "rule_intent": m.intent if m else None,
            "live_intent": live_intent,
            "match": (m.intent == live_intent) if m else None,
        }))
    except Exception:                       # measurement must never break a reply
        logger.warning("tier1 shadow failed", exc_info=True)
