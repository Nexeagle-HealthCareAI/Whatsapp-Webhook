# PII detector for the Tier 2 cache: design for sign-off

Board: WHATSAPP-7. Status: **decisions signed off by the product owner, no code written.**
Parent design: `docs/llm-gateway-and-tier-router-lld.md` (section 5.3 says Tier 2 does not ship until this detector exists).

## 1. What problem this solves

Tier 2 stores the model's answer for a message so the same message later skips the LLM. The risk is one thing only: **a message that contains personal data must never be stored or reused.** The detector is the gate that decides "this message is safe to cache".

The detector does two jobs (decision 3, taken by the product owner):

1. **Gate** (all categories in section 3): decides whether the message may touch the cache.
2. **Mask** (mobile numbers and patient names only): replaces them with `<PHONE>` and `<NAME>` before the text goes to the LLM provider. The patient never sees the masked text.

Masking applies to the text sent through the LLM gateway. The live path stays as it is until the gateway mode is `on`.

## 2. How it is used

```
message text
  -> detector.check(text)  ->  clean / dirty (+ the categories it found)
       dirty -> skip the cache completely (no read, no write)
       clean -> cache may be read and written (other cache rules in LLD 5.3 still apply)
  -> mask(text)            ->  text with <PHONE> / <NAME> in place of mobile numbers and names
       the masked text is what the LLM provider receives (dirty or clean)
```

Masking rules:
- Mobile: a 10-digit number (optional +91 or 0, spaces or dashes inside it, Devanagari and Bengali digits converted) and 12-digit Aadhaar-style numbers become `<PHONE>`. A bare 6-digit pincode is **not** masked, so "Purnea 854301" still reaches the model as a location.
- Name: only the part after a name-introduction phrase (`mera naam`, `my name is`, `naam:`, `s/o`, ...) becomes `<NAME>`. A doctor's name ("Dr. Ashok Sharma") is never masked. A bare name with no phrase ("Rahul ko bukhar hai") cannot be found by rules and is not masked; this is a known limit.
- Masking must never raise. On any error the gateway sends nothing to the provider and falls back to the live path.
- Entities the model returns that equal a placeholder are dropped.

- The cache key is an HMAC-SHA-256 of the normalised text, keyed with a secret that lives only in the environment (never in code, config files or logs). A plain hash of a short message can be reversed by guessing, so the secret is needed. The text itself is never stored in the cache.
- The cached value is the raw model JSON, only for clean messages.
- Only messages of **12 words or fewer** are cached. Long messages carry names, addresses and stories, and they rarely repeat.
- **Output check before writing:** the cache write is skipped if the model's entities contain `doctor_name`, `old_doctor_name` or `new_doctor_name` that does not match a doctor in the directory (the model can put a patient's name there), or contain a `<PHONE>` or `<NAME>` placeholder. Allowed entities: `specialty`, `location`, `symptom`, `datetime`, `time_of_day`, and a directory-matched doctor name. This is the second wall if the detector misses something.
- If the detector fails or throws, the message counts as **dirty**.

## 3. What counts as personal data

| Category | Examples | Rule |
|---|---|---|
| Phone number | `9876543210`, `+91 98765 43210`, `98765-43210`, digits in Devanagari or Bengali script | a run of 6 or more digits, after converting Devanagari and Bengali digits to 0-9. A single space or dash **inside** one number is ignored (`98765 43210`); separate numbers are not joined, so "10 baje, 15 din, 20 saal" is not a phone number |
| Aadhaar | `1234 5678 9012` | covered by the digit rule (12 digits) |
| ABHA number / address | `91-1234-5678-9012`, `name@abdm`, `name@sbx` | covered by the digit rule, plus the `@abdm` and `@sbx` suffixes |
| Email | `a.b@gmail.com` | contains `@` followed by a domain |
| Patient or guardian name given by the user | `mera naam Rahul hai`, `my name is Priya`, `naam: Sunita`, `I am Rahul`, `s/o Ramesh`, `pita ka naam ...` | name-introduction phrases in en, hi, hg, bn, followed by a word |
| Name with age and gender in one line | `Aquib, 25, Male` | a word, then an age (1 to 3 digits), then a gender word |
| Date of birth | `12/03/1990`, `born 1990` | a full date, or the words DOB / born / janm followed by a date |
| Street-level address | `house no 12`, `flat 4B`, `ward 7`, `near <place>, gali` | address words (house, flat, ward, gali, mohalla, near) with a number or a place |

Not personal data (the cache may keep these):
- a doctor's name ("Dr. Ashok Sharma"), a hospital name, a specialty
- a city or district ("Purnea"), a pincode on its own is treated as a digit run of 6, so it is skipped (safe side)
- words like "kal", "today", "morning"

## 4. Decisions I need from you

| # | Question | My recommendation |
|---|---|---|
| 1 | Is **symptom text** cacheable ("sir dard", "bukhar hai")? It is health information, but it does not identify anyone on its own. It is also the most repeated kind of message, so it is where most cache hits come from. | **Decided: yes**, as long as the rest of the message is clean. |
| 2 | Is a **city or locality** name cacheable? | **Decided: yes.** Street-level addresses are not (see table). |
| 3 | Should the detector also **mask** personal data before it goes to the LLM provider? | **Decided: yes, mobile numbers and patient names, at least.** Address and date of birth stay gate-only for now. Effect on answers is measured before it ships (section 5). |
| 4 | When the detector is unsure, which way does it fail? | **Decided: toward "dirty".** A false alarm only costs a cache miss. A miss costs a leak. |
| 5 | Keep the 24 h retention from the LLD (D2)? | **Decided: yes.** Confirm with legal later if it must change (LLD Q5). |
| 6 | Also added: 12-word cap, output entity check, HMAC key (section 2). | **Decided: yes.** |

## 5. How we prove it before it ships

- **Test set:** real messages from `nlu_logs` (utterance only; phone numbers and session ids removed), plus synthetic cases for every row in section 3, in en, hi, hg and bn. Each is labelled clean or dirty.
- **Hard bar:** 100% of phone, Aadhaar, ABHA and email cases must be caught. Name-phrase and address cases: at least 98%, every miss is reviewed one by one. The name bar covers names given with an introduction phrase only; a bare name cannot be found by rules (the output check and the 12-word cap are the cover for that). A 100% score on synthetic cases proves little, so the bars count only on real `nlu_logs` messages.
- **Masking effect:** run the golden set twice, raw and masked, through the same model. Intent and entity answers must match on at least 99% of messages that contain a mobile number or a name phrase; every difference is read by hand.
- **Report:** false-alarm rate, so we know how much cache value the safe-side bias costs.
- **Shadow first:** the cache runs in shadow (counts would-be hits, checks the cached answer equals the live LLM answer) with the detector on, before any cached answer is used.
- **Ship gate:** Tier 2 stays off until the bars above are met on real data and you have signed off section 4.

## 6. What this does not cover

- `dbo.nlu_logs` already stores the raw message text, including anything a patient typed. That is existing behaviour and a separate retention question; it is noted here, not changed.
- The provider still receives everything that is not a mobile number or an introduced name (addresses, dates of birth, symptoms, bare names).
- Masking runs only inside the gateway. Until the gateway mode is `on`, the live path sends text as today.
- Semantic cache (LLD phase 2b) is out of scope.

## 7. Build plan after sign-off

1. `app/llm/pii_detector.py`: pure functions `check(text)` and `mask(text)`, standard library only, with tests.
2. A script that scores the detector on a labelled set (same style as `scripts/tier1_precision.py`).
3. Tier 2 cache behind a flag, in shadow mode first.
