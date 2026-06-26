"""
Unit tests for email_decoder.py

Run with:  python -m pytest test_email_decoder.py -v
These tests use only the standard library, so they run without the crawling stack.
"""

import email_decoder as ed


# --------------------------------------------------------------------------- #
# Spec examples — the 4 canonical obfuscation cases
# --------------------------------------------------------------------------- #

def test_spec_example_attherate_concatenated():
    assert ed.deobfuscate("anirudhm22attherateiitkdotacdotin") == "anirudhm22@iitk.ac.in"


def test_spec_example_spaced():
    assert ed.deobfuscate("john dot doe at iitk dot ac dot in") == "john.doe@iitk.ac.in"


def test_spec_example_brackets():
    assert ed.deobfuscate("john[dot]doe[at]university[dot]edu") == "john.doe@university.edu"


def test_spec_example_underscores():
    assert ed.deobfuscate("sharma_at_iimb_dot_ac_dot_in") == "sharma@iimb.ac.in"


# --------------------------------------------------------------------------- #
# Individual "at" variants
# --------------------------------------------------------------------------- #

def test_at_variants():
    cases = {
        "user(at)example.com": "user@example.com",
        "user{at}example.com": "user@example.com",
        "user [at] example.com": "user@example.com",
        "user-at-example.com": "user@example.com",
        "user at example.com": "user@example.com",
        "user at the rate example.com": "user@example.com",
    }
    for raw, expected in cases.items():
        assert ed.deobfuscate(raw) == expected, raw


# --------------------------------------------------------------------------- #
# Individual "dot" variants
# --------------------------------------------------------------------------- #

def test_dot_variants():
    cases = {
        "user@sub(dot)example(dot)com": "user@sub.example.com",
        "user@sub{dot}example{dot}com": "user@sub.example.com",
        "user@sub [dot] example [dot] com": "user@sub.example.com",
        "user@sub-dot-example-dot-com": "user@sub.example.com",
        "user@sub dot example dot com": "user@sub.example.com",
    }
    for raw, expected in cases.items():
        assert ed.deobfuscate(raw) == expected, raw


# --------------------------------------------------------------------------- #
# Step 1-3 normalisation
# --------------------------------------------------------------------------- #

def test_strip_invisible():
    raw = "a​b‌c‍d﻿e"
    assert ed.strip_invisible(raw) == "abcde"


def test_invisible_inside_email():
    raw = "ra​hul@i‌itk.ac.in"
    assert ed.decode(raw) == "rahul@iitk.ac.in"


def test_html_entities():
    assert ed.replace_html_entities("a&#64;b&#46;com") == "a@b.com"
    assert ed.replace_html_entities("a&#x40;b&#x2e;com") == "a@b.com"


def test_html_entity_email_decode():
    assert ed.decode("rahul&#64;iitk&#46;ac&#46;in") == "rahul@iitk.ac.in"


def test_unicode_lookalikes():
    assert ed.replace_unicode_lookalikes("user＠example．com") == "user@example.com"
    assert ed.decode("user＠example．com") == "user@example.com"


# --------------------------------------------------------------------------- #
# Cloudflare e-mail protection
# --------------------------------------------------------------------------- #

def _cf_encode(email: str, key: int = 0x42) -> str:
    """Reference encoder so we can round-trip the decoder."""
    out = f"{key:02x}"
    for ch in email:
        out += f"{ord(ch) ^ key:02x}"
    return out


def test_cfemail_roundtrip():
    for email in ["a@b.com", "rahul.sharma@iitk.ac.in", "x_y+z@dept.uni.edu"]:
        for key in (0x00, 0x42, 0x7b, 0xff):
            token = _cf_encode(email, key)
            assert ed.decode_cfemail(token) == email, (email, key)


def test_cfemail_known_vector():
    # "email@example.com" encoded with key 0x60 -> verify against the reference encoder
    token = _cf_encode("email@example.com", 0x60)
    assert ed.decode_cfemail(token) == "email@example.com"


def test_cfemail_in_html():
    token = _cf_encode("prof@uni.edu", 0x1a)
    html = f'<a href="/cdn-cgi/l/email-protection" class="__cf_email__" data-cfemail="{token}">[email protected]</a>'
    found = ed.decode_cfemails_in_html(html)
    assert len(found) == 1
    assert found[0]["email"] == "prof@uni.edu"
    assert found[0]["email_raw"] == f"cfemail:{token}"


def test_cfemail_bad_input():
    assert ed.decode_cfemail("") is None
    assert ed.decode_cfemail("zz") is None
    assert ed.decode_cfemail("abc") is None  # odd length


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #

def test_is_valid_email():
    assert ed.is_valid_email("a@b.com")
    assert ed.is_valid_email("rahul.sharma@iitk.ac.in")
    assert not ed.is_valid_email("not-an-email")
    assert not ed.is_valid_email("a@b..com")
    assert not ed.is_valid_email("@b.com")
    assert not ed.is_valid_email("a@.com")


def test_normalize_email():
    assert ed.normalize_email("  Rahul.Sharma@IITK.ac.in.  ") == "rahul.sharma@iitk.ac.in"
    assert ed.normalize_email("<a@b.com>") == "a@b.com"


# --------------------------------------------------------------------------- #
# Full-text extraction
# --------------------------------------------------------------------------- #

def test_extract_plain_emails():
    text = "Contact Prof. Sharma at rahul.sharma@iitk.ac.in or the office a@b.edu."
    emails = {e["email"] for e in ed.extract_emails(text)}
    assert "rahul.sharma@iitk.ac.in" in emails
    assert "a@b.edu" in emails


def test_extract_obfuscated_embedded():
    text = "Reach me: john[dot]doe[at]university[dot]edu for queries."
    emails = {e["email"] for e in ed.extract_emails(text)}
    assert "john.doe@university.edu" in emails


def test_extract_dedupes():
    text = "a@b.com and again a@b.com"
    assert len(ed.extract_emails(text)) == 1


def test_find_all_emails_combines_sources():
    token = _cf_encode("hidden@uni.edu", 0x33)
    html = f'<span data-cfemail="{token}"></span> visible: open@uni.edu'
    emails = {e["email"] for e in ed.find_all_emails(html_text=html)}
    assert "hidden@uni.edu" in emails
    assert "open@uni.edu" in emails


def test_no_false_positive_on_plain_prose():
    text = "The cat sat on the mat. Nothing to see here."
    assert ed.extract_emails(text) == []
