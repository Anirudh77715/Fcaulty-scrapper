"""
email_decoder.py
================

All e-mail extraction and de-obfuscation logic for the faculty scraper.

This module is intentionally dependency-free (standard library only) so that its
unit tests can run on any machine without installing the heavy crawling stack.

Public API
----------
- ``deobfuscate(text)``       -> turn a single obfuscated candidate into a clean string
- ``decode(text)``            -> deobfuscate + validate, returns an e-mail or ``None``
- ``decode_cfemail(hex_str)`` -> Cloudflare ``data-cfemail`` XOR decoder
- ``decode_cfemails_in_html(html)`` -> find & decode every Cloudflare token in a page
- ``extract_emails(text)``    -> list of ``{"email", "email_raw"}`` from arbitrary text
- ``find_all_emails(text, html)`` -> combine text + Cloudflare extraction
- ``is_valid_email(s)`` / ``normalize_email(s)``
"""

from __future__ import annotations

import html as _html
import re
from typing import Dict, List, Optional

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

# Standard, strict-ish e-mail regex (Method 1 from the spec).
EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")

# Zero-width / invisible characters that get sprinkled into e-mails to defeat scrapers.
_INVISIBLE_CHARS = {
    "​",  # zero-width space
    "‌",  # zero-width non-joiner
    "‍",  # zero-width joiner
    "﻿",  # zero-width no-break space / BOM
    "⁠",  # word joiner
    "­",  # soft hyphen
}
_INVISIBLE_RE = re.compile("[" + "".join(_INVISIBLE_CHARS) + "]")

# Unicode look-alike characters mapped to their ASCII equivalents.
_UNICODE_LOOKALIKES = {
    "＠": "@",  # ＠ fullwidth commercial at
    "﹫": "@",  # ﹫ small commercial at
    "．": ".",  # ． fullwidth full stop
    "。": ".",  # 。 ideographic full stop
    "｡": ".",  # ｡ halfwidth ideographic full stop
    "․": ".",  # ․ one dot leader
    "ａ": "a",  # occasionally fullwidth letters sneak in
}

# A "unit" is a normal chunk of a local-part / domain label.
_UNIT = r"[A-Za-z0-9%+\-]+"

# Separator alternations.  Order matters inside ``deobfuscate`` (most specific first).
_AT_ALTS = [
    r"at\s*the\s*rate",          # "attherate" / "at the rate"
    r"\[\s*at\s*\]",             # [at]
    r"\(\s*at\s*\)",             # (at)
    r"\{\s*at\s*\}",             # {at}
    r"_at_",                     # _at_
    r"-at-",                     # -at-
    r"\s+at\s+",                 # spaced  at
    r"@",                        # already a real @
]
_DOT_ALTS = [
    r"\[\s*dot\s*\]",            # [dot]
    r"\(\s*dot\s*\)",            # (dot)
    r"\{\s*dot\s*\}",            # {dot}
    r"_dot_",                    # _dot_
    r"-dot-",                    # -dot-
    r"\s+dot\s+",                # spaced  dot
    r"\.",                       # already a real .
    r"dot",                      # concatenated "dot" (handled with look-around below)
]

# Plausible TLDs — used to reject false positives from the ambiguous spaced " at "
# form (e.g. prose "society at large. Find..." must not become society@large.find).
# Any 2-letter ccTLD is accepted plus this set of common generic TLDs.
_COMMON_TLDS = {
    "com", "org", "net", "edu", "gov", "mil", "int", "info", "biz", "name",
    "pro", "aero", "coop", "museum", "ac", "co", "io", "ai", "app", "dev",
    "edu", "academy", "university", "school", "institute", "tech", "online",
}

# Common English words that should never be a domain in the ambiguous spaced-" at "
# form ("society at large." must not decode to society@large.*).
_RISKY_WORD_DOMAINS = {
    "large", "all", "most", "least", "work", "home", "best", "first", "last",
    "once", "hand", "heart", "will", "risk", "stake", "odds", "play", "ease",
}

# Candidate matcher used by ``extract_emails`` to locate obfuscated e-mails inside
# a larger blob of text.  It allows spelled-out dots inside both the local part and
# the domain, plus any of the "at" separators in the middle.
_AT_SEP = r"(?:\s*(?:" + "|".join(_AT_ALTS) + r")\s*)"
_DOT_SEP = r"(?:\s*(?:" + "|".join(_DOT_ALTS) + r")\s*)"
_LOCAL = _UNIT + r"(?:" + _DOT_SEP + _UNIT + r")*"
_DOMAIN = _UNIT + r"(?:" + _DOT_SEP + _UNIT + r")+"
_CANDIDATE_RE = re.compile(_LOCAL + _AT_SEP + _DOMAIN, re.IGNORECASE)


# --------------------------------------------------------------------------- #
# Normalisation helpers (decoding steps 1-3 from the spec)
# --------------------------------------------------------------------------- #

def strip_invisible(text: str) -> str:
    """Step 1 — remove zero-width / invisible characters."""
    return _INVISIBLE_RE.sub("", text)


def replace_html_entities(text: str) -> str:
    """Step 2 — decode HTML entities (``&#64;`` -> ``@``, ``&#46;`` -> ``.``, ``&#x40;`` -> ``@`` ...)."""
    return _html.unescape(text)


def replace_unicode_lookalikes(text: str) -> str:
    """Step 3 — map Unicode look-alikes (``＠`` -> ``@``, ``．`` -> ``.``)."""
    for src, dst in _UNICODE_LOOKALIKES.items():
        text = text.replace(src, dst)
    return text


# --------------------------------------------------------------------------- #
# Core de-obfuscation (steps 4-7)
# --------------------------------------------------------------------------- #

def deobfuscate(text: str) -> str:
    """
    Run the full de-obfuscation pipeline on a *single* candidate string and return
    a cleaned string (ideally a bare e-mail address).

    Steps, in order:
      1. strip invisible chars
      2. decode HTML entities
      3. map Unicode look-alikes
      4. bracket variants        [at] (at) {at} -> @ | [dot] (dot) {dot} -> .
      5. spaced variants         " at " -> @     | " dot " -> .
      6. underscore/hyphen       _at_ -at-  -> @ | _dot_ -dot- -> .
      7. concatenated            "attherate" -> @ | "dot" between word chars -> .
    """
    s = strip_invisible(text)
    s = replace_html_entities(s)
    s = replace_unicode_lookalikes(s)

    # --- "at" replacements (most specific first) ---
    s = re.sub(r"(?i)at\s*the\s*rate", "@", s)                      # attherate / at the rate
    s = re.sub(r"(?i)\[\s*at\s*\]|\(\s*at\s*\)|\{\s*at\s*\}", "@", s)  # bracket variants
    s = re.sub(r"(?i)_at_|-at-", "@", s)                           # underscore / hyphen
    s = re.sub(r"(?i)\s+at\s+", "@", s)                            # spaced

    # --- "dot" replacements (most specific first) ---
    s = re.sub(r"(?i)\[\s*dot\s*\]|\(\s*dot\s*\)|\{\s*dot\s*\}", ".", s)  # bracket variants
    s = re.sub(r"(?i)_dot_|-dot-", ".", s)                         # underscore / hyphen
    s = re.sub(r"(?i)\s+dot\s+", ".", s)                           # spaced
    # concatenated "dot" only when wedged between two word characters (iitkdotacdotin)
    s = re.sub(r"(?i)(?<=[A-Za-z0-9])dot(?=[A-Za-z0-9])", ".", s)

    # collapse any whitespace left inside the address
    s = re.sub(r"\s+", "", s)
    # tidy duplicate dots that obfuscation sometimes produces
    s = re.sub(r"\.{2,}", ".", s)
    return s


def decode(text: str) -> Optional[str]:
    """De-obfuscate ``text`` and return a validated, normalised e-mail or ``None``."""
    candidate = deobfuscate(text)
    m = EMAIL_RE.search(candidate)
    if m and is_valid_email(m.group(0)):
        return normalize_email(m.group(0))
    return None


# --------------------------------------------------------------------------- #
# Cloudflare e-mail protection (Method 3)
# --------------------------------------------------------------------------- #

_CFEMAIL_RE = re.compile(r'data-cfemail="([0-9a-fA-F]+)"')


def decode_cfemail(hex_str: str) -> Optional[str]:
    """
    Decode a Cloudflare ``data-cfemail`` hex string with the XOR scheme:

        r = int(hex[0:2], 16)
        email = ''.join(chr(int(hex[i:i+2],16) ^ r) for i in range(2, len(hex), 2))
    """
    hex_str = hex_str.strip()
    if len(hex_str) < 4 or len(hex_str) % 2 != 0:
        return None
    try:
        r = int(hex_str[0:2], 16)
        decoded = "".join(
            chr(int(hex_str[i:i + 2], 16) ^ r) for i in range(2, len(hex_str), 2)
        )
    except ValueError:
        return None
    return decoded


def decode_cfemails_in_html(html_text: str) -> List[Dict[str, str]]:
    """Find every ``data-cfemail`` token in a page and decode it."""
    out: List[Dict[str, str]] = []
    for m in _CFEMAIL_RE.finditer(html_text):
        token = m.group(1)
        decoded = decode_cfemail(token)
        if decoded and is_valid_email(decoded):
            out.append({"email": normalize_email(decoded), "email_raw": f"cfemail:{token}"})
    return out


# --------------------------------------------------------------------------- #
# Validation helpers
# --------------------------------------------------------------------------- #

def is_valid_email(s: str) -> bool:
    """True if ``s`` is a full, valid e-mail address (and not absurdly long)."""
    if not s or len(s) > 254:
        return False
    if EMAIL_RE.fullmatch(s) is None:
        return False
    # guard against obvious junk that the loose regex would otherwise accept
    local, _, domain = s.partition("@")
    if not local or domain.startswith(".") or domain.endswith(".") or ".." in domain:
        return False
    return True


def normalize_email(s: str) -> str:
    """Lower-case and strip surrounding punctuation/whitespace from an e-mail."""
    return s.strip().strip(".,;:<>()[]{}\"'").lower()


# --------------------------------------------------------------------------- #
# High level extraction
# --------------------------------------------------------------------------- #

def extract_emails(text: str, try_reversed: bool = False) -> List[Dict[str, str]]:
    """
    Extract every e-mail (plain *and* obfuscated) from a blob of text.

    Returns a de-duplicated list of ``{"email": <decoded>, "email_raw": <as found>}``.

    ``try_reversed`` additionally checks the text reversed (for CSS ``direction:rtl`` /
    ``unicode-bidi:bidi-override`` tricks). Keep it off unless the page actually uses
    those styles, to avoid matching garbage that happens to be valid e-mail syntax.
    """
    if not text:
        return []

    # Normalisation that is always safe to apply to the whole document.
    norm = strip_invisible(text)
    norm = replace_html_entities(norm)
    norm = replace_unicode_lookalikes(norm)

    seen: set[str] = set()
    results: List[Dict[str, str]] = []

    # --- Pass A: plain, already-valid e-mails (Method 1) ---
    # We blank out each match afterwards so that the obfuscation scanner below can
    # never bind a spelled-out " at "/" dot " across a real address (e.g. the prose
    # "Sharma at rahul.sharma@iitk.ac.in" must not become "sharma@rahul.sharma").
    masked = list(norm)
    for m in EMAIL_RE.finditer(norm):
        email = normalize_email(m.group(0))
        if is_valid_email(email) and email not in seen:
            seen.add(email)
            results.append({"email": email, "email_raw": m.group(0)})
        for i in range(m.start(), m.end()):
            masked[i] = " "
    masked_text = "".join(masked)

    # --- Pass B: obfuscated candidates (Methods 2) ---
    for m in _CANDIDATE_RE.finditer(masked_text):
        raw = m.group(0)
        decoded_full = deobfuscate(raw)
        em = EMAIL_RE.search(decoded_full)
        if not em:
            continue
        email = normalize_email(em.group(0))
        if not is_valid_email(email) or email in seen:
            continue
        # The spaced " at " form is ambiguous with English prose ("... at large.
        # Find ..."), so when that's the *only* at-marker, require a plausible TLD.
        risky = bool(re.search(r"\s+at\s+", raw, re.I)) and not re.search(
            r"@|\[\s*at\s*\]|\(\s*at\s*\)|\{\s*at\s*\}|attherate|_at_|-at-", raw, re.I)
        if risky:
            tld = email.rsplit(".", 1)[-1]
            if not (len(tld) == 2 or tld in _COMMON_TLDS):
                continue
            # "... at large. It is ..." -> society@large.it : reject common-word domains
            domain_sld = email.split("@")[-1].split(".")[0]
            if domain_sld in _RISKY_WORD_DOMAINS:
                continue
        seen.add(email)
        results.append({"email": email, "email_raw": raw.strip()})

    # --- Pass C: reversed text (CSS direction:rtl / unicode-bidi:bidi-override) ---
    # Some sites store the address backwards in the source and flip it with CSS so
    # it reads correctly on screen. Only done when the caller saw such styles.
    if try_reversed:
        for m in EMAIL_RE.finditer(norm[::-1]):
            email = normalize_email(m.group(0))
            if not is_valid_email(email):
                continue
            # the forward form is the scrambled source string — drop it if Pass A
            # picked it up (it only matched because it happens to be valid syntax)
            fwd = normalize_email(m.group(0)[::-1])
            if fwd != email:
                results = [r for r in results if r["email"] != fwd]
                seen.discard(fwd)
            if email not in seen:
                seen.add(email)
                results.append({"email": email, "email_raw": m.group(0)[::-1] + " (reversed)"})

    return results


def find_all_emails(text: Optional[str] = None, html_text: Optional[str] = None) -> List[Dict[str, str]]:
    """Combine plain/obfuscated text extraction with Cloudflare token decoding."""
    seen: set[str] = set()
    out: List[Dict[str, str]] = []

    def _add(items: List[Dict[str, str]]) -> None:
        for item in items:
            if item["email"] not in seen:
                seen.add(item["email"])
                out.append(item)

    if html_text:
        _add(decode_cfemails_in_html(html_text))
    if text:
        _add(extract_emails(text))
    if html_text and not text:
        _add(extract_emails(html_text))

    return out
