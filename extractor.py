"""
extractor.py
============

Professor / faculty detection.  Implements the three strategies from the spec:

  Strategy 1 — title keyword matching (Prof., Dr., Associate Professor, ...)
  Strategy 2 — HTML structure patterns (cards, tables, faculty-class lists)
  Strategy 3 — full-text scan on faculty/people/directory pages (everyone listed
               is treated as faculty even without a title prefix)

plus name normalisation, research-domain extraction, and cross-page de-duplication.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

from bs4 import BeautifulSoup, Tag

import email_decoder
from categorizer import categorize

# --------------------------------------------------------------------------- #
# Keyword tables
# --------------------------------------------------------------------------- #

# Canonical rank titles, ordered longest/most-specific first so that
# "Associate Professor" wins over "Professor", etc.
TITLE_PATTERNS = [
    ("Associate Professor", r"associate\s+professor|assoc\.?\s*prof\.?"),
    ("Assistant Professor", r"assistant\s+professor|asst\.?\s*prof\.?"),
    ("Visiting Professor", r"visiting\s+professor"),
    ("Emeritus Professor", r"emeritus"),
    ("Principal Investigator", r"principal\s+investigator"),
    ("Professor", r"\bprofessor\b|\bprof\.?\b"),
    ("Lecturer", r"\blecturer\b"),
    ("Reader", r"\breader\b"),
    ("Senior Scientist", r"senior\s+scientist"),
    ("Scientist", r"\bscientist\b"),
    ("Research Fellow", r"research\s+fellow"),
    ("Fellow", r"\bfellow\b"),
    ("Doctor", r"\bdr\.?\b"),
]
_TITLE_RES = [(label, re.compile(pat, re.IGNORECASE)) for label, pat in TITLE_PATTERNS]

# Any-title detector (Strategy 1) — does a string mention a faculty title at all?
_ANY_TITLE_RE = re.compile(
    r"\b(prof\.?|professor|dr\.?|associate\s+professor|assistant\s+professor|"
    r"asst\.?\s*prof\.?|assoc\.?\s*prof\.?|lecturer|reader|fellow|scientist|"
    r"principal\s+investigator|emeritus|visiting\s+professor)\b",
    re.IGNORECASE,
)

# Honorifics stripped when building the dedup key and the clean display name.
_HONORIFICS = [
    "associate professor", "assistant professor", "visiting professor",
    "assoc. prof.", "asst. prof.", "assoc prof", "asst prof",
    "professor", "prof.", "prof", "dr.", "dr", "mr.", "mr", "ms.", "ms",
    "mrs.", "mrs", "shri", "smt.", "smt", "kum.", "er.", "engr.",
]
_HONORIFIC_RE = re.compile(
    r"^(?:" + "|".join(re.escape(h) for h in _HONORIFICS) + r")\s+",
    re.IGNORECASE,
)

# Classes / ids that hint a "person" container (Strategy 2).
_PERSON_HINT_RE = re.compile(
    r"(faculty|professor|member|people|staff|person|profile|teacher|"
    r"scientist|researcher|directory|card|team)",
    re.IGNORECASE,
)

# Research-interest cue phrases (Research Domain Extraction).
_RESEARCH_CUES = [
    "research interests", "research interest", "areas of interest",
    "area of interest", "specialization", "specialisation", "expertise",
    "works on", "research focus", "research areas", "research area",
    "fields of interest", "interests",
]
_RESEARCH_CUE_RE = re.compile(
    r"(?:" + "|".join(re.escape(c) for c in _RESEARCH_CUES) + r")\s*[:\-–—]?\s*(.+)",
    re.IGNORECASE,
)

# Department capture. NOT case-insensitive on purpose: real department names are
# Title Case, so requiring capitalised words stops the match from running into
# lower-case prose ("School of Economics, where he teaches ...").
_DEPT_RE = re.compile(
    r"\b(Department|Dept\.?|School|Centre|Center|Faculty|Division|Institute)\s+of\s+"
    r"([A-Z][\w.&\-]*(?:\s+(?:and|of|for|the|&)\s+[A-Z][\w.&\-]*|\s+[A-Z][\w.&\-]*){0,5})"
)

# Leading rank phrases to lift out of a name into the title field.
_LEAD_RANK_RE = re.compile(
    r"^(?:(?:senior|principal|distinguished|chaired|full|associate|assistant|affiliate|"
    r"visiting|emeritus|adjunct|academic|research|clinical)\s+)*"
    r"(?:professor|director|lecturer|reader|fellow|scientist|instructor|chair)\b\.?\s+",
    re.IGNORECASE,
)
_LEAD_QUALIFIER_RE = re.compile(
    r"^(?:associate|assistant|affiliate|visiting|emeritus|adjunct|academic)\s+(?=[A-ZÀ-ﾟ])",
    re.IGNORECASE,
)

# A plausible human name: 1-5 tokens, each starting upper / non-ASCII, no digits.
_NAME_TOKEN = r"[A-ZÀ-￿][\w.À-￿'\-]*"
_NAME_RE = re.compile(r"^(?:" + _NAME_TOKEN + r"\.?\s+){0,4}" + _NAME_TOKEN + r"\.?$")

_NON_NAME_WORDS = {
    "home", "about", "contact", "faculty", "people", "staff", "research",
    "department", "school", "menu", "search", "login", "email", "phone",
    "more", "view", "profile", "read", "click", "here", "details", "biography",
    "publications", "courses", "teaching", "overview", "news", "events",
    # section / nav / marketing words that masquerade as 2-3 word "names"
    "directory", "emeritus", "adjunct", "honoris", "causa", "visiting",
    "professors", "researchers", "faculties", "alumni", "ranking", "rankings",
    "admission", "admissions", "executive", "mba", "phd", "bachelor", "master",
    "masters", "programme", "programmes", "program", "programs", "campus",
    "tour", "centre", "center", "chair", "dean", "library", "recherche",
    "faculté", "faculté", "faculte", "accueil", "directory", "list",
    "departments", "content", "course", "section", "sections", "division",
    "divisions", "chairs", "grants", "grant", "summary", "menu",
}


# --------------------------------------------------------------------------- #
# Name helpers
# --------------------------------------------------------------------------- #

# Trailing words that are really a designation tacked onto a name in directory
# listings (e.g. "ABDELLAOUI Mohammed CNRS Research Professor").
_TRAILING_TITLE_WORDS = {
    "associate", "assistant", "affiliate", "visiting", "emeritus", "adjunct",
    "full", "research", "cnrs", "hdr", "professor", "professors", "lecturer",
    "reader", "fellow", "scientist", "director", "instructor", "faculty",
}


def _is_caps_token(t: str) -> bool:
    """True for an ALL-CAPS surname token (e.g. 'ALEMANNO', 'BAYLE-TOURTOULOU')."""
    core = t.replace("-", "").replace("'", "")
    return len(core) >= 2 and core.isupper() and core.isalpha()


def _titlecase_token(t: str) -> str:
    return "".join(p if p in "-'" else p.capitalize() for p in re.split(r"([-'])", t.lower()))


def clean_name(raw: str) -> str:
    """
    Tidy a raw name string into a consistent display form.

    - collapse whitespace
    - drop a trailing designation ("BERGEAUD Antonin Associate Professor" -> "BERGEAUD Antonin")
    - "Sharma, R.K."          -> "R.K. Sharma"
    - "ABDELLAOUI Mohammed"    -> "Mohammed Abdellaoui"  (LASTNAME-first + ALL-CAPS surname)
    - "Alberto ALEMANNO"       -> "Alberto Alemanno"
    - keep any honorific prefix that was displayed (e.g. "Prof. Rahul Sharma")
    """
    name = re.sub(r"\s+", " ", raw or "").strip().strip(",;:|")
    if not name:
        return ""

    # "Last, First" -> "First Last"
    if name.count(",") == 1:
        left, right = (p.strip() for p in name.split(","))
        if left and right and len(left.split()) <= 2 and len(right.split()) <= 3:
            name = f"{right} {left}"

    words = name.split()
    # Leading ALL-CAPS surname block (directory style "EVRARD Yves Emeritus
    # Professor Marketing"): surname first, then given name, then title + field.
    i = 0
    while i < len(words) and _is_caps_token(words[i]):
        i += 1
    if 0 < i < len(words):
        caps = words[:i]                       # the surname
        given: List[str] = []                  # given name = tokens up to first title/section word
        for w in words[i:]:
            wl = re.sub(r"[^\w]", "", w).lower()
            if wl in _TRAILING_TITLE_WORDS or wl in _NON_NAME_WORDS:
                break
            given.append(w)
        if given:
            words = given + caps
    else:
        # plain order: drop any trailing designation words ("... Associate Professor")
        while len(words) > 1 and re.sub(r"[^\w]", "", words[-1]).lower() in _TRAILING_TITLE_WORDS:
            words.pop()

    # normalise ALL-CAPS surname tokens to Title Case
    return " ".join(_titlecase_token(w) if _is_caps_token(w) else w for w in words)


def normalize_name_key(name: str) -> str:
    """Lower-case, drop honorifics & punctuation -> the key used for de-duplication."""
    n = re.sub(r"\s+", " ", (name or "")).strip()
    prev = None
    while prev != n:                       # strip stacked honorifics ("Prof. Dr. X")
        prev = n
        n = _HONORIFIC_RE.sub("", n).strip()
    n = re.sub(r"[^\w\sÀ-￿]", "", n)   # drop punctuation
    n = re.sub(r"\s+", " ", n).strip().lower()
    return n


def _strip_titles(s: str) -> str:
    """Remove rank-title words from a string (used to spot designation-only cells)."""
    out = s
    for _, rx in _TITLE_RES:
        out = rx.sub(" ", out)
    return re.sub(r"\s+", " ", out).strip()


def looks_like_name(text: str) -> bool:
    """Heuristic: does ``text`` look like a person's name?"""
    if not text:
        return False
    t = text.strip().strip(".,;:|")
    if len(t) < 3 or len(t) > 60 or "@" in t or any(ch.isdigit() for ch in t):
        return False
    t = clean_name(t)                      # normalise "Last, First" before judging
    bare = _HONORIFIC_RE.sub("", t).strip()
    if not bare:
        return False
    # reject strings that are *only* a designation ("Lecturer", "Associate Professor")
    if not re.sub(r"[^\wÀ-￿]", "", _strip_titles(bare)):
        return False
    words = bare.split()
    if not (1 <= len(words) <= 5):
        return False
    if all(w.lower() in _NON_NAME_WORDS for w in words):
        return False
    return bool(_NAME_RE.match(bare))


def _name_from_text(text: str) -> Optional[str]:
    """Pull a name out of a free-text blob like 'Dr. Ramesh Iyer — ramesh@uni.edu'."""
    if not text:
        return None
    t = re.sub(email_decoder.EMAIL_RE, " ", text)
    t = re.split(r"\s+[—–\-|·•:]\s+", t)[0]      # text before a separator
    t = t.strip(" ,;:|-–—\t")
    if looks_like_name(t):
        return clean_name(t)
    words = t.split()
    for n in (4, 3, 2):
        if len(words) >= n:
            cand = " ".join(words[:n])
            if looks_like_name(cand):
                return clean_name(cand)
    return None


def detect_title(text: str) -> Optional[str]:
    """Return the canonical rank title found in ``text`` (most specific wins)."""
    if not text:
        return None
    for label, rx in _TITLE_RES:
        if rx.search(text):
            return label
    return None


# --------------------------------------------------------------------------- #
# Field extraction
# --------------------------------------------------------------------------- #

def extract_research_domains(text: str, department: Optional[str] = None) -> List[str]:
    """Pull research areas from cue phrases + the department name."""
    domains: List[str] = []
    if text:
        for line in re.split(r"[\n\r]|(?<=[.;])\s", text):
            m = _RESEARCH_CUE_RE.search(line.strip())
            if m:
                chunk = m.group(1)
                chunk = re.split(
                    r"(?i)(?:\.\s|\bphone\b|\bemail\b|\boffice\b|\bprofile\b|"
                    r"\bcontact\b|\btel\b|\bview\b|\bread\s+more\b|[\[\]|@])",
                    chunk, 1,
                )[0]
                for part in re.split(r"[,;/|·•&]|\band\b", chunk):
                    part = part.strip(" .;:-–—\t")
                    if 2 < len(part) < 60 and "@" not in part and not part.lower().startswith("http"):
                        domains.append(_titlecase_domain(part))
    if department:
        dm = _DEPT_RE.search(department)
        derived = dm.group(1).strip(" .,") if dm else department
        derived = re.sub(r"\s+and\s+engineering$", "", derived, flags=re.IGNORECASE).strip()
        if derived and len(derived) < 60:
            domains.append(_titlecase_domain(derived))
    # de-dupe, preserve order
    seen, out = set(), []
    for d in domains:
        k = d.lower()
        if k not in seen:
            seen.add(k)
            out.append(d)
    return out


def _titlecase_domain(s: str) -> str:
    s = re.sub(r"\s+", " ", s).strip()
    return s if (s.isupper() or any(c.isupper() for c in s[1:])) else s.title()


_SUBTITLE_CLASS_RE = re.compile(
    r"subtitle|discipline|department|field--name|teaser__|node__field|position|function", re.I)


def _looks_like_discipline(text: str) -> bool:
    """True if a short label maps to a known academic category (Law & Tax, Marketing, ...)."""
    from categorizer import categorize, FALLBACK_CATEGORY
    return categorize(text, None) != FALLBACK_CATEGORY


def extract_department(soup: BeautifulSoup, page_text: str) -> Optional[str]:
    """Best-effort department for the page (headings, profile subtitle, breadcrumbs)."""
    # 1) explicit "Department / School of X"
    for tag in soup.find_all(["h1", "h2", "title"]):
        m = _DEPT_RE.search(tag.get_text(" ", strip=True))
        if m:
            return _clean_dept(m.group(0))
    # 2) profile subtitle / discipline labels that have no "of" (e.g. HEC's
    #    "Law & Tax", "Economics and Decision Sciences", "Management & Human Resources")
    for el in soup.find_all(attrs={"class": _SUBTITLE_CLASS_RE}):
        t = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip(" .,;:")
        if t and 3 < len(t) < 70 and "@" not in t and detect_title(t) is None and _looks_like_discipline(t):
            return t
    # 3) "Department / School of X" anywhere in the page text
    m = _DEPT_RE.search(page_text or "")
    return _clean_dept(m.group(0)) if m else None


def _clean_dept(s: str) -> str:
    s = re.sub(r"\s+", " ", s).strip().strip(".,;:")
    # drop a dangling connector left at the end ("School of Economics in")
    s = re.sub(r"\s+(?:and|of|for|the|in|at|where|which|&)$", "", s, flags=re.IGNORECASE).strip()
    return s


def clean_department(raw: Optional[str]) -> Optional[str]:
    """Re-extract a clean 'X of Y' department from a possibly-garbled string."""
    if not raw:
        return None
    m = _DEPT_RE.search(raw)
    if m:
        return _clean_dept(m.group(0))
    s = _clean_dept(raw)
    # keep only if it's short and prose-free, otherwise it's a sentence fragment
    if 0 < len(s.split()) <= 6 and not re.search(r"\b(where|which|who|his|her|whose|teaches?)\b", s, re.IGNORECASE):
        return s or None
    return None


def _strip_leading_rank(name: str) -> Tuple[str, Optional[str]]:
    """Split a leading rank phrase off a name: 'Professor Mohammed Abdellaoui'
    -> ('Mohammed Abdellaoui', 'Professor'). Short honorifics (Dr./Prof.) stay."""
    m = _LEAD_RANK_RE.match(name)
    if m and name[m.end():].strip():
        return name[m.end():].strip(), m.group(0).strip()
    m2 = _LEAD_QUALIFIER_RE.match(name)            # truncated "Associate <Name>"
    if m2 and name[m2.end():].strip():
        return name[m2.end():].strip(), None
    return name, None


# --------------------------------------------------------------------------- #
# Record assembly
# --------------------------------------------------------------------------- #

def _blank_record(source_page: str) -> Dict:
    return {
        "name": None, "title": None, "email": None, "email_raw": None,
        "research_domains": [], "department": None,
        "profile_url": None, "source_page": source_page,
    }


_RTL_RE = re.compile(r"bidi-override|direction\s*:\s*rtl|unicode-bidi", re.IGNORECASE)


def _emails_in(node: Tag, base_url: str) -> List[Dict[str, str]]:
    """Collect e-mails from a node: mailto links, Cloudflare tokens, text, and attributes."""
    found: List[Dict[str, str]] = []
    seen = set()
    # only attempt reversed-text decoding if this card actually uses an RTL/bidi trick
    try_reversed = bool(_RTL_RE.search(str(node)))

    def add(email, raw):
        e = email_decoder.normalize_email(email)
        if email_decoder.is_valid_email(e) and e not in seen:
            seen.add(e)
            found.append({"email": e, "email_raw": raw})

    for a in node.find_all("a", href=True):
        href = a["href"]
        if href.lower().startswith("mailto:"):
            addr = href[7:].split("?")[0].strip()
            if addr:
                add(addr, addr)
    for el in node.find_all(attrs={"data-cfemail": True}):
        dec = email_decoder.decode_cfemail(el["data-cfemail"])
        if dec:
            add(dec, f"cfemail:{el['data-cfemail']}")
    # visible text (handles emails split across <span>s + reversed/obfuscated forms)
    for item in email_decoder.extract_emails(node.get_text(" ", strip=True), try_reversed=try_reversed):
        add(item["email"], item["email_raw"])
    # attribute-stored emails (title, data-email, aria-label, content, ...)
    for el in node.find_all(True):
        for attr, val in el.attrs.items():
            sval = " ".join(val) if isinstance(val, list) else str(val)
            if "@" in sval or "(at)" in sval.lower() or " at " in sval.lower():
                for item in email_decoder.extract_emails(sval):
                    add(item["email"], item["email_raw"])
    return found


def _find_name_in(node: Tag) -> Optional[str]:
    """Find the most name-like piece of text inside a person container."""
    # Prefer prominent elements first.
    for tag in node.find_all(["h1", "h2", "h3", "h4", "h5", "a", "strong", "b", "span", "td"]):
        txt = tag.get_text(" ", strip=True)
        if looks_like_name(txt) and detect_title(txt) is None:
            return clean_name(txt)
    # Fall back to a name that may carry a title prefix (Prof. X).
    for tag in node.find_all(["h1", "h2", "h3", "h4", "h5", "a", "strong", "b"]):
        txt = tag.get_text(" ", strip=True)
        if looks_like_name(txt):
            return clean_name(txt)
    # Last resort: pull a name out of the block's text lines.
    for line in node.get_text("\n", strip=True).split("\n"):
        nm = _name_from_text(line)
        if nm:
            return nm
    return None


def _profile_url_in(node: Tag, base_url: str, person_name: Optional[str]) -> Optional[str]:
    from urllib.parse import urljoin
    for a in node.find_all("a", href=True):
        href = a["href"]
        if href.lower().startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        txt = a.get_text(" ", strip=True)
        if person_name and txt and normalize_name_key(txt) == normalize_name_key(person_name):
            return urljoin(base_url, href)
        if re.search(r"(profile|faculty|people|person|/~|/u/|staff)", href, re.IGNORECASE):
            return urljoin(base_url, href)
        # link text says "profile / homepage / view profile / webpage"
        if re.search(r"\b(profile|home\s*page|web\s*page|website|view\s+profile|"
                     r"full\s+profile|details)\b", txt, re.IGNORECASE):
            return urljoin(base_url, href)
    return None


# --------------------------------------------------------------------------- #
# Strategy implementations
# --------------------------------------------------------------------------- #

def _candidate_containers(soup: BeautifulSoup) -> List[Tag]:
    """Strategy 2 — elements that look like an individual person card."""
    out: List[Tag] = []
    for el in soup.find_all(attrs={"class": _PERSON_HINT_RE}):
        out.append(el)
    for el in soup.find_all(attrs={"id": _PERSON_HINT_RE}):
        out.append(el)
    return out


def _extract_cards(soup: BeautifulSoup, url: str, dept: Optional[str]) -> List[Dict]:
    records: List[Dict] = []
    for el in _candidate_containers(soup):
        emails = _emails_in(el, url)
        text = el.get_text(" ", strip=True)
        # A wrapper holding many people, not a single card -> let other passes handle it.
        if len(emails) > 1:
            continue
        has_signal = bool(emails) or detect_title(text) is not None
        name = _find_name_in(el)
        if not name or not has_signal:
            continue
        records.append(_assemble(el, url, dept, name, emails))
    return records


def _extract_tables(soup: BeautifulSoup, url: str, dept: Optional[str]) -> List[Dict]:
    """Strategy 2 — table rows where a cell has a title and/or an e-mail."""
    records: List[Dict] = []
    for row in soup.find_all("tr"):
        cells = row.find_all(["td", "th"])
        if len(cells) < 2:
            continue
        emails = _emails_in(row, url)
        row_text = row.get_text(" ", strip=True)
        if not emails and detect_title(row_text) is None:
            continue
        name = None
        for c in cells:
            ctext = c.get_text(" ", strip=True)
            if looks_like_name(ctext):
                name = clean_name(ctext)
                break
        if not name:
            name = _find_name_in(row)
        if not name:
            continue
        records.append(_assemble(row, url, dept, name, emails))
    return records


def _extract_email_anchored(soup: BeautifulSoup, url: str, dept: Optional[str]) -> List[Dict]:
    """
    Strategy 1 & 3 — for every e-mail on the page, climb to a sensible container
    and read the name beside it.  Great for plain directory listings.
    """
    records: List[Dict] = []
    anchors: List[Tag] = list(soup.find_all("a", href=re.compile(r"^mailto:", re.I)))
    anchors += list(soup.find_all(attrs={"data-cfemail": True}))
    for a in anchors:
        container = a
        for _ in range(4):
            if container.parent is None:
                break
            container = container.parent
            if container.name in ("li", "tr", "article", "section", "div"):
                if _find_name_in(container):
                    break
        emails = _emails_in(container, url)
        name = _find_name_in(container)
        if name and emails:
            records.append(_assemble(container, url, dept, name, emails))
    return records


# Hrefs that point at an *individual* profile (must have a per-person slug), not a
# section/landing page. Deliberately narrow to avoid matching nav like
# "/faculty-research" or "/faculty-directory/faculty-emeritus".
_PROFILE_HREF_RE = re.compile(
    r"(/~[a-z0-9]|/u/[a-z0-9]|find-professor/|/professor/|/profile/|/profil/|"
    r"/people/[^/]+$|/person/[^/]+$|/staff/[^/]+$|/faculty/[^/?#]+$|/member/[^/]+$|"
    r"/cv/[^/]+$|/bio/[^/]+$)",
    re.IGNORECASE,
)


def _extract_fulltext_people(soup: BeautifulSoup, url: str, dept: Optional[str]) -> List[Dict]:
    """
    Strategy 3 — on faculty/people/directory pages, capture faculty even without a
    title prefix.  To avoid pulling in section headings ("Faculty Directory", "HEC
    Paris", ...), a candidate must have a real corroborating signal: a link to an
    individual profile page, an e-mail, or a rank title.
    """
    from urllib.parse import urljoin
    records: List[Dict] = []

    # Part 1 — names that link to an individual profile page (typical directory grid).
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if href.lower().startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        txt = a.get_text(" ", strip=True)
        if not looks_like_name(txt) or not _PROFILE_HREF_RE.search(href):
            continue
        # A real person name has at least two words — drops single-word nav links
        # ("Chairs", "Grants", "GREGHEC") that slip past the href check.
        if len(_HONORIFIC_RE.sub("", clean_name(txt)).split()) < 2:
            continue
        container = a.find_parent(["li", "article", "td", "div"]) or a
        emails = _emails_in(container, url)
        rec = _assemble(container, url, dept, clean_name(txt), emails)
        if not rec.get("profile_url"):
            rec["profile_url"] = urljoin(url, href)
        records.append(rec)

    # Part 2 — list items / headings that carry an e-mail or a rank title.
    for el in soup.find_all(["li", "h2", "h3", "h4", "article"]):
        emails = _emails_in(el, url)
        txt = el.get_text(" ", strip=True)
        if not emails and detect_title(txt) is None:
            continue
        name = _find_name_in(el) or _name_from_text(txt)
        if not name:
            continue
        records.append(_assemble(el, url, dept, name, emails))
    return records


def _assemble(node: Tag, url: str, dept: Optional[str], name: str,
              emails: List[Dict[str, str]]) -> Dict:
    rec = _blank_record(url)
    block_text = node.get_text(" ", strip=True)
    rec["title"] = detect_title(block_text)
    # lift a leading rank out of the display name ("Professor X" -> name "X", title "Professor")
    name, lead_title = _strip_leading_rank(name)
    rec["name"] = name
    if lead_title and not rec["title"]:
        rec["title"] = detect_title(lead_title) or lead_title.title()
    if emails:
        rec["email"] = emails[0]["email"]
        rec["email_raw"] = emails[0]["email_raw"]
    # department: a local "Dept of X" inside the block beats the page default
    local_dept = None
    dm = _DEPT_RE.search(block_text)
    if dm:
        local_dept = _clean_dept(dm.group(0))
    rec["department"] = local_dept or dept
    rec["research_domains"] = extract_research_domains(block_text, rec["department"])
    rec["profile_url"] = _profile_url_in(node, url, name)
    return rec


# --------------------------------------------------------------------------- #
# Public entry point
# --------------------------------------------------------------------------- #

def is_faculty_page(url: str) -> bool:
    return bool(re.search(r"(faculty|people|directory)", url, re.IGNORECASE))


def extract_from_text(text: str, source_url: str, department: Optional[str] = None) -> List[Dict]:
    """
    Plain-text fallback used for PDF faculty lists (and other non-HTML sources).
    Pairs each e-mail with the nearest name-like text on the same or previous line.
    """
    if not text:
        return []
    records: List[Dict] = []
    lines = [ln.strip() for ln in text.splitlines()]
    for idx, line in enumerate(lines):
        emails = email_decoder.extract_emails(line)
        if not emails:
            continue
        name = None
        # search this line (minus the email) then the line above for a name
        stripped = re.sub(email_decoder.EMAIL_RE, "", line).strip(" ,;:-|")
        for cand in (stripped, lines[idx - 1] if idx > 0 else ""):
            for piece in re.split(r"\s{2,}|[|,]", cand):
                if looks_like_name(piece):
                    name = clean_name(piece)
                    break
            if name:
                break
        if not name:
            continue
        rec = _blank_record(source_url)
        rec["name"] = name
        rec["title"] = detect_title(line) or (detect_title(lines[idx - 1]) if idx > 0 else None)
        rec["email"] = emails[0]["email"]
        rec["email_raw"] = emails[0]["email_raw"]
        rec["department"] = department
        rec["research_domains"] = extract_research_domains("", department)
        records.append(rec)
    return deduplicate(records)


def extract_professors(html: str, url: str, full_scan: Optional[bool] = None,
                       parser: str = "lxml") -> List[Dict]:
    """
    Run all three strategies on one page and return de-duplicated person records
    (without ``id`` / ``confidence`` / ``primary_category`` — those are finalised later).

    ``parser`` selects the BeautifulSoup backend ("lxml" or "html.parser").
    """
    if not html:
        return []
    try:
        soup = BeautifulSoup(html, parser)
    except Exception:
        soup = BeautifulSoup(html, "html.parser")

    # Drop noise that pollutes text extraction.
    for bad in soup(["script", "style", "noscript", "nav", "footer", "header"]):
        bad.decompose()

    # Drop invisible decoy elements — a common anti-scraper trick is to inject hidden
    # junk *inside* an email (e.g. john<span style="display:none">X</span>@uni.edu).
    for bad in soup.find_all(style=re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.I)):
        bad.decompose()
    for bad in soup.find_all(attrs={"aria-hidden": "true"}):
        bad.decompose()
    for bad in soup.find_all(class_=re.compile(r"\b(sr-only|visually-hidden|screen-reader[-\w]*)\b", re.I)):
        bad.decompose()

    page_text = soup.get_text(" ", strip=True)
    dept = extract_department(soup, page_text)
    if full_scan is None:
        full_scan = is_faculty_page(url)

    candidates: List[Dict] = []
    candidates += _extract_cards(soup, url, dept)
    candidates += _extract_tables(soup, url, dept)
    candidates += _extract_email_anchored(soup, url, dept)
    if full_scan:
        candidates += _extract_fulltext_people(soup, url, dept)

    return deduplicate(candidates)


# --------------------------------------------------------------------------- #
# De-duplication & finalisation
# --------------------------------------------------------------------------- #

def _completeness(rec: Dict) -> int:
    score = 0
    if rec.get("email"):
        score += 2
    if rec.get("department"):
        score += 1
    if rec.get("research_domains"):
        score += 1
    if rec.get("title"):
        score += 1
    if rec.get("profile_url"):
        score += 1
    return score


def _merge_two(a: Dict, b: Dict) -> Dict:
    """Merge ``b`` into ``a``, keeping the most complete value for each field."""
    keep, other = (a, b) if _completeness(a) >= _completeness(b) else (b, a)
    out = dict(keep)
    for field in ("email", "email_raw", "title", "department", "profile_url"):
        if not out.get(field) and other.get(field):
            out[field] = other[field]
    # union research domains
    seen = {d.lower() for d in out.get("research_domains", [])}
    for d in other.get("research_domains", []):
        if d.lower() not in seen:
            seen.add(d.lower())
            out.setdefault("research_domains", []).append(d)
    # prefer the longer display name (usually carries the honorific)
    if other.get("name") and len(other["name"]) > len(out.get("name") or ""):
        out["name"] = other["name"]
    return out


def deduplicate(records: List[Dict]) -> List[Dict]:
    """Merge records that refer to the same person (by normalised name or e-mail)."""
    by_key: Dict[str, Dict] = {}
    email_index: Dict[str, str] = {}   # email -> name key

    for rec in records:
        if not rec.get("name"):
            continue
        key = normalize_name_key(rec["name"])
        if not key:
            continue
        email = rec.get("email")
        # if this e-mail was already seen under another name, unify on that name
        if email and email in email_index:
            key = email_index[email]
        if key in by_key:
            by_key[key] = _merge_two(by_key[key], rec)
        else:
            by_key[key] = rec
        if email:
            email_index[email] = key
    return list(by_key.values())


def _is_probable_person(rec: Dict) -> bool:
    """Final guard. Always keep a record that has a real e-mail (the address is the
    valuable data, even if the name extracted as a fragment). Otherwise require a
    2+ word name, which drops email-less section headings ("Careers", "Departments")
    and stray single first-names."""
    if rec.get("email"):
        return True
    name = rec.get("name") or ""
    bare = _HONORIFIC_RE.sub("", clean_name(name)).strip()
    return len(bare.split()) >= 2


def finalize(records: List[Dict]) -> List[Dict]:
    """Assign id, primary_category and confidence; return display-ready records."""
    final: List[Dict] = []
    for i, rec in enumerate([r for r in deduplicate(records) if _is_probable_person(r)], start=1):
        rec = dict(rec)
        rec["primary_category"] = categorize(rec.get("department"), rec.get("research_domains"))
        rec["confidence"] = _confidence(rec)
        rec_out = {
            "id": i,
            "name": rec.get("name"),
            "title": rec.get("title"),
            "email": rec.get("email"),
            "email_raw": rec.get("email_raw"),
            "research_domains": rec.get("research_domains", []),
            "department": rec.get("department"),
            "primary_category": rec["primary_category"],
            "profile_url": rec.get("profile_url"),
            "source_page": rec.get("source_page"),
            "confidence": rec["confidence"],
        }
        final.append(rec_out)
    return final


def _confidence(rec: Dict) -> str:
    have = sum(bool(rec.get(f)) for f in ("email", "department", "research_domains"))
    if rec.get("email") and rec.get("department") and rec.get("research_domains"):
        return "high"
    if have >= 2:
        return "medium"
    return "low"
