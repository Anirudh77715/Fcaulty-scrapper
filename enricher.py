"""
enricher.py
===========

Profile enrichment for directories that hide professor profiles behind
JavaScript navigation (no static links), but expose them at a predictable URL
pattern such as ``…/faculty-member/<surname>-<firstname>``.

Strategy
--------
1. Look at the profile pages already discovered during the crawl to infer the
   URL *template* (the common prefix before the per-person slug).
2. For every professor still missing an e-mail, build candidate slugs from their
   name and fetch the profile page directly (concurrently, plain HTTP — these
   pages are server-rendered so no browser is needed).
3. Extract the e-mail / department / research from the profile and merge it back.

This turns "names only" results into "names + emails" on JS-only directories.
"""

from __future__ import annotations

import re
import threading
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx

import email_decoder
import extractor

_TITLE_STOP = extractor._TRAILING_TITLE_WORDS


def _ascii(s: str) -> str:
    """Strip accents/diacritics: 'Raphaël' -> 'Raphael'."""
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


def _split_surname_given(raw_name: str) -> Tuple[List[str], List[str]]:
    """
    Split a directory name into (surname_tokens, given_tokens).

    Handles the "SURNAME Given Title ..." format (leading ALL-CAPS surname) and
    falls back to "Given Surname" (last token = surname) for normal names.
    """
    name = _ascii(raw_name or "").strip()
    words = [w for w in name.split() if w]
    if not words:
        return [], []
    i = 0
    while i < len(words) and words[i].replace("-", "").replace("'", "").isupper() \
            and words[i].replace("-", "").replace("'", "").isalpha():
        i += 1
    if 0 < i < len(words):                       # ALL-CAPS surname block first
        surname, rest = words[:i], words[i:]
    else:                                        # "Given ... Surname"
        surname, rest = [words[-1]], words[:-1]
    given: List[str] = []
    for w in rest:
        if re.sub(r"[^\w]", "", w).lower() in _TITLE_STOP:
            break
        given.append(w)
    return surname, given


def _slugify(tok: str) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9\-]", "", _ascii(tok).lower())).strip("-")


def candidate_slugs(raw_name: str) -> List[str]:
    """
    Build ordered candidate profile slugs from a name, covering both common
    conventions: surname-first (HEC: 'abdellaoui-mohammed') and given-first
    (INSEAD: 'vikas-aggarwal'). Middle initials ('A.') are dropped.
    """
    surname, given = _split_surname_given(raw_name)
    if not surname or not given:
        return []
    given_main = [g for g in given if len(re.sub(r"[^\w]", "", g)) > 1] or given
    s_concat = _slugify("".join(surname))            # HENTALL MACCUISH -> hentallmaccuish
    s_hyph = _slugify("-".join(surname))             # -> hentall-maccuish
    g_full = _slugify("-".join(given_main))          # Jean-Noel -> jean-noel
    g_first = _slugify(given_main[0])
    cands = [
        f"{g_first}-{s_concat}",                     # given-first (INSEAD): vikas-aggarwal
        f"{g_full}-{s_concat}",
        f"{s_concat}-{g_full}",                      # surname-first (HEC): abdellaoui-mohammed
        f"{s_hyph}-{g_full}",
        f"{s_concat}-{g_first}",
        f"{g_first}-{s_hyph}",
    ]
    return [c for c in dict.fromkeys(cands) if len(c) > 2]


_SLUG_TEMPLATE_RE = re.compile(r"^(.*/(?:faculty-member|profile|people|person|profil|staff)/)([^/?#]+)$", re.I)

_PROFILE_PATH_KEYWORDS = ("faculty-member", "faculty-directory", "profile", "people", "person", "staff")


def discover_profiles_from_sitemap(
    home_url: str,
    keyword: str = "faculty-member",
    prefer_lang: str = "/en/",
    on_log: Optional[Callable[[str, str], None]] = None,
) -> List[str]:
    """
    Pull the complete set of individual profile URLs from the site's XML sitemap.

    Many JS directories (Drupal Views, SPAs) never expose all profile links in
    HTML, but the sitemap lists every page. We collect URLs whose path contains
    ``keyword`` and de-duplicate language variants (preferring ``prefer_lang``).
    """
    def log(m, l="info"):
        if on_log:
            on_log(m, l)

    parsed = urlparse(home_url)
    base = f"{parsed.scheme}://{parsed.netloc}"
    headers = {"User-Agent": "Mozilla/5.0 (compatible; FacultyScraper/1.0)"}
    urls: set = set()
    with httpx.Client(headers=headers, verify=False, timeout=25.0, follow_redirects=True) as cl:
        try:
            root = cl.get(base + "/sitemap.xml")
        except Exception as exc:
            log(f"sitemap fetch failed: {exc}", "warn")
            return []
        if root.status_code != 200:
            log("no /sitemap.xml found", "warn")
            return []
        locs = re.findall(r"<loc>([^<]+)</loc>", root.text)
        sub_sitemaps = [l for l in locs if "sitemap" in l.lower()]
        pages = sub_sitemaps or [base + "/sitemap.xml"]
        for pg in pages:
            try:
                r = cl.get(pg)
            except Exception:
                continue
            for loc in re.findall(r"<loc>([^<]+)</loc>", r.text):
                if f"/{keyword}/" in loc and not loc.rstrip("/").endswith(keyword) and "/all/" not in loc:
                    urls.add(loc.strip())

    # de-dupe by slug, preferring the desired language
    by_slug: Dict[str, str] = {}
    for u in urls:
        slug = u.rstrip("/").rsplit("/", 1)[-1]
        if slug not in by_slug or (prefer_lang in u and prefer_lang not in by_slug[slug]):
            by_slug[slug] = u
    result = sorted(by_slug.values())
    log(f"sitemap: {len(urls)} '{keyword}' URLs -> {len(result)} unique profiles", "ok")
    return result


def scrape_profiles(
    urls: List[str],
    concurrency: int = 10,
    timeout: float = 15.0,
    on_log: Optional[Callable[[str, str], None]] = None,
) -> List[Dict]:
    """Fetch each profile URL (static HTTP) and extract one record per professor."""
    def log(m, l="info"):
        if on_log:
            on_log(m, l)

    headers = {"User-Agent": "Mozilla/5.0 (compatible; FacultyScraper/1.0)"}
    local = threading.local()
    clients: List[httpx.Client] = []
    lock = threading.Lock()

    def get_client():
        cl = getattr(local, "client", None)
        if cl is None:
            cl = httpx.Client(headers=headers, verify=False, timeout=timeout, follow_redirects=True)
            local.client = cl
            with lock:
                clients.append(cl)
        return cl

    def work(url: str) -> Optional[Dict]:
        try:
            resp = get_client().get(url)
        except Exception:
            return None
        if resp.status_code != 200:
            return None
        recs = extractor.extract_professors(resp.text, url, full_scan=True)
        if not recs:
            return None
        # the page is about one person: prefer the record carrying the e-mail,
        # else the most complete one.
        recs.sort(key=lambda r: (bool(r.get("email")), bool(r.get("department")),
                                 len(r.get("research_domains") or [])), reverse=True)
        return recs[0]

    out: List[Dict] = []
    done = 0
    log(f"Scraping {len(urls)} profile pages from sitemap...", "info")
    try:
        with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
            for fut in as_completed({pool.submit(work, u): u for u in urls}):
                done += 1
                try:
                    rec = fut.result()
                    if rec and rec.get("name"):
                        out.append(rec)
                except Exception:
                    pass
                if done % 50 == 0:
                    log(f"  {done}/{len(urls)} profiles, {sum(1 for r in out if r.get('email'))} emails", "info")
    finally:
        for cl in clients:
            try:
                cl.close()
            except Exception:
                pass
    log(f"Sitemap scrape complete — {len(out)} professors, {sum(1 for r in out if r.get('email'))} with email", "ok")
    return out


def derive_template(records: List[Dict]) -> Optional[str]:
    """
    Infer the profile URL template (prefix + '{slug}') from profile pages already
    found during the crawl. Returns e.g.
    'https://www.hec.edu/en/faculty-research/faculty-directory/faculty-member/{slug}'.
    """
    counts: Dict[str, int] = {}
    for rec in records:
        for url in (rec.get("profile_url"), rec.get("source_page")):
            if not url:
                continue
            m = _SLUG_TEMPLATE_RE.match(url.rstrip("/"))
            if m and not m.group(2).lower() in ("all", "index"):
                counts[m.group(1)] = counts.get(m.group(1), 0) + 1
    if not counts:
        return None
    prefix = max(counts, key=counts.get)
    return prefix + "{slug}"


# Common per-person profile URL paths, tried (with the site base) when no template
# can be inferred from already-discovered profile links.
_PROBE_PATTERNS = [
    "/faculty-research/faculty/{slug}",
    "/faculty/{slug}",
    "/people/{slug}",
    "/faculty-member/{slug}",
    "/faculty-research/faculty-directory/faculty-member/{slug}",
    "/faculty-and-research/faculty/{slug}",
    "/profile/{slug}",
    "/profiles/{slug}",
    "/person/{slug}",
    "/staff/{slug}",
    "/team/{slug}",
    "/directory/{slug}",
    "/~{slug}",
]


def _site_base(records: List[Dict]) -> Optional[str]:
    for rec in records:
        for url in (rec.get("source_page"), rec.get("profile_url")):
            if url and url.startswith("http"):
                p = urlparse(url)
                return f"{p.scheme}://{p.netloc}"
    return None


def probe_template(records: List[Dict], targets: List[Dict],
                   fetch: Callable[[str], Optional[str]],
                   log: Callable[[str, str], None],
                   max_attempts: int = 40) -> Optional[str]:
    """
    Discover the profile URL pattern by trying common paths with a few known names.
    Bounded by ``max_attempts`` so a slow (browser) fetcher can't run away.
    """
    base = _site_base(records)
    if not base:
        return None
    log("Probing for the profile-URL pattern...", "info")
    attempts = 0
    for rec in targets[:6]:
        for slug in candidate_slugs(rec["name"])[:2]:
            for pat in _PROBE_PATTERNS:
                if attempts >= max_attempts:
                    log("  no profile pattern found within probe budget", "warn")
                    return None
                attempts += 1
                html = fetch(base + pat.replace("{slug}", slug))
                if html and email_decoder.find_all_emails(html_text=html):
                    log(f"  matched profile pattern: {pat}", "ok")
                    return base + pat
    return None


def enrich(
    records: List[Dict],
    template: Optional[str] = None,
    concurrency: int = 8,
    timeout: float = 15.0,
    render_fn: Optional[Callable[[str], Optional[str]]] = None,
    max_render_fetches: int = 150,
    on_log: Optional[Callable[[str, str], None]] = None,
) -> List[Dict]:
    """
    Fill in missing e-mails by fetching each professor's profile page directly.

    Works on any site: the profile URL template is inferred from discovered links,
    or *probed* from common patterns. ``render_fn`` (a stealth browser renderer) is
    used for Cloudflare-protected sites where plain HTTP is blocked; otherwise fast
    concurrent HTTP is used.
    """
    def log(msg, level="info"):
        if on_log:
            on_log(msg, level)

    targets = [r for r in records if not r.get("email") and r.get("name")]
    if not targets:
        log("Enrichment: every professor already has an e-mail", "info")
        return records

    headers = {"User-Agent": "Mozilla/5.0 (compatible; FacultyScraper/1.0)"}
    local = threading.local()
    clients: List[httpx.Client] = []
    clients_lock = threading.Lock()

    def get_client() -> httpx.Client:
        cl = getattr(local, "client", None)
        if cl is None:
            cl = httpx.Client(headers=headers, verify=False, timeout=timeout, follow_redirects=True)
            local.client = cl
            with clients_lock:
                clients.append(cl)
        return cl

    # The fetcher returns page HTML (or None). Browser mode is single-threaded.
    if render_fn is not None:
        fetch = lambda u: _safe(render_fn, u)   # noqa: E731
        workers = 1
    else:
        def fetch(u):
            try:
                r = get_client().get(u)
                return r.text if r.status_code == 200 else None
            except Exception:
                return None
        workers = max(1, concurrency)

    try:
        probe_budget = 12 if render_fn else 40   # browser fetches are slow — probe less
        template = (template or derive_template(records)
                    or probe_template(records, targets, fetch, log, max_attempts=probe_budget))
        if not template:
            log("Could not determine a profile URL pattern — skipping enrichment", "warn")
            return records
        # The browser path is slow (~seconds/page on Cloudflare sites); cap it so a
        # huge roster can't run for an hour. HTTP enrichment has no such cap.
        if render_fn and len(targets) > max_render_fetches:
            log(f"Browser enrichment is slow — limiting to {max_render_fetches} of "
                f"{len(targets)} profiles (raise --enrich-max to do more)", "warn")
            targets = targets[:max_render_fetches]
        log(f"Enrichment template: {template}", "info")
        log(f"Enriching {len(targets)} professors without an e-mail "
            f"({'browser' if render_fn else str(workers)+'-way HTTP'})...", "info")

        def work(rec: Dict) -> bool:
            for slug in candidate_slugs(rec["name"]):
                html = fetch(template.replace("{slug}", slug))
                if not html:
                    continue
                found = email_decoder.find_all_emails(html_text=html)
                if not found:
                    continue
                rec["email"] = found[0]["email"]
                rec["email_raw"] = found[0]["email_raw"]
                rec["profile_url"] = template.replace("{slug}", slug)
                if not rec.get("department"):
                    from bs4 import BeautifulSoup
                    dept = extractor.extract_department(BeautifulSoup(html, "html.parser"), html)
                    if dept:
                        rec["department"] = dept
                return True
            return False

        hits = done = 0
        if workers == 1:
            for rec in targets:
                done += 1
                if work(rec):
                    hits += 1
                if done % 25 == 0:
                    log(f"  enriched {hits} emails ({done}/{len(targets)})", "info")
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for fut in as_completed({pool.submit(work, r): r for r in targets}):
                    done += 1
                    try:
                        if fut.result():
                            hits += 1
                    except Exception:
                        pass
                    if done % 50 == 0:
                        log(f"  enriched {hits} emails ({done}/{len(targets)})", "info")
        log(f"Enrichment complete — added {hits} e-mails", "ok")
    finally:
        for cl in clients:
            try:
                cl.close()
            except Exception:
                pass
    return records


def _safe(fn, url):
    try:
        return fn(url)
    except Exception:
        return None
