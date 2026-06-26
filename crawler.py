"""
crawler.py
==========

Polite, breadth-first site crawler tuned for faculty discovery.

Engine
------
The default fetch engine is ``httpx`` (fast, reliable, no browser needed).  For
JavaScript-rendered pages an optional Playwright fallback can be enabled with
``render_js=True`` (``pip install playwright && playwright install chromium``).
``crawl4ai`` / ``pdfplumber`` are optional and imported lazily only if installed.

Behaviour (per spec)
--------------------
- start from the homepage, prioritise links whose path contains faculty keywords
- crawl up to ``max_pages`` (default 300), ``max_depth`` (default 4)
- 0.8-1.2 s random delay between requests
- skip external links, media files, and login-walled pages
- track visited URLs to avoid loops / circular redirects
- respect robots.txt (unless disabled)
- detect & follow pagination (/page/2, ?page=2, ?start=20)
"""

from __future__ import annotations

import random
import re
import time
from dataclasses import dataclass, field
from typing import Callable, Iterator, List, Optional, Set, Tuple
from urllib.parse import urljoin, urlparse, urldefrag
from urllib.robotparser import RobotFileParser

import httpx

# Path keywords that mark a high-priority (faculty-related) link.
PRIORITY_KEYWORDS = [
    "faculty", "professor", "people", "staff", "academics", "department",
    "research", "team", "directory", "about",
]

# File extensions we never crawl as HTML (PDFs handled separately).
_SKIP_EXT = (
    ".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp", ".ico", ".bmp",
    ".css", ".js", ".json", ".xml", ".rss", ".zip", ".rar", ".gz", ".tar",
    ".mp3", ".mp4", ".avi", ".mov", ".wmv", ".doc", ".docx", ".ppt", ".pptx",
    ".xls", ".xlsx", ".woff", ".woff2", ".ttf", ".eot",
)

# URL substrings that indicate a login / auth wall -> skip.
_LOGIN_HINTS = ("login", "signin", "sign-in", "logout", "auth", "register",
                "account", "wp-admin", "wp-login", "cart", "checkout")

_DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 FacultyScraper/1.0"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

# Stealth settings used by the Playwright engine to pass managed bot challenges
# (e.g. Cloudflare "Just a moment...") that block plain headless requests.
_STEALTH_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_STEALTH_JS = (
    "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
    "window.chrome={runtime:{}};"
    "Object.defineProperty(navigator,'languages',{get:()=>['en-US','en']});"
    "Object.defineProperty(navigator,'plugins',{get:()=>[1,2,3,4,5]});"
)
_CHALLENGE_TITLES = ("just a moment", "attention required", "error 403", "403 forbidden")


@dataclass
class PageResult:
    url: str
    html: str
    depth: int
    is_faculty: bool
    content_type: str = "text/html"
    status: int = 200


@dataclass
class CrawlStats:
    fetched: int = 0
    skipped: int = 0
    errors: int = 0
    pdfs: int = 0


@dataclass
class Crawler:
    start_url: str
    max_pages: int = 300
    max_depth: int = 4
    delay_range: Tuple[float, float] = (0.8, 1.2)
    respect_robots: bool = True
    render_js: bool = False
    follow_pdfs: bool = True
    timeout: float = 20.0
    same_domain_only: bool = True
    # HTTP/crawl engine: "httpx" | "requests" | "playwright" | "crawl4ai".
    # playwright / crawl4ai additionally render JavaScript (fall back gracefully).
    http_engine: str = "httpx"
    # Number of pages fetched in parallel (static engines only). Render engines are
    # pinned to 1 because the Playwright sync API is not thread-safe.
    concurrency: int = 8
    # How many times to retry a render when a bot challenge (Cloudflare) is shown.
    render_retries: int = 3
    # Keep the Playwright browser open after crawl() so an enrichment pass can reuse it.
    keep_browser: bool = False
    # callbacks for UI hooks: on_log(msg, level) where level in {info, ok, warn, error}
    on_log: Optional[Callable[[str, str], None]] = None

    visited: Set[str] = field(default_factory=set, init=False)
    stats: CrawlStats = field(default_factory=CrawlStats, init=False)
    pdf_links: List[str] = field(default_factory=list, init=False)
    _robots: Optional[RobotFileParser] = field(default=None, init=False)
    _client: object = field(default=None, init=False)
    _base_netloc: str = field(default="", init=False)
    # persistent Playwright handles (reused across pages instead of re-launching)
    _pw: object = field(default=None, init=False)
    _browser: object = field(default=None, init=False)
    _pw_context: object = field(default=None, init=False)

    # ------------------------------------------------------------------ #
    def _log(self, msg: str, level: str = "info") -> None:
        if self.on_log:
            self.on_log(msg, level)

    def _setup(self) -> None:
        self._base_netloc = urlparse(self.start_url).netloc
        self._client = self._make_client()
        if (self.http_engine or "auto").lower() == "auto":
            self.http_engine = self._auto_detect_engine()
        if self.render_js or self.http_engine in ("playwright", "crawl4ai"):
            self._log(f"Engine: {self.http_engine} (JS rendering enabled)", "info")
        else:
            self._log(f"Engine: {self.http_engine}", "info")
        if self.respect_robots:
            self._load_robots()

    @staticmethod
    def _playwright_available() -> bool:
        try:
            import playwright  # noqa: F401
            return True
        except Exception:
            return False

    @staticmethod
    def _is_spa_shell(html: str) -> bool:
        """True only for a JavaScript app *shell* (mount node, little text) — NOT
        merely a short page, so static sites like example.com stay on httpx."""
        if not html:
            return True
        text_len = len(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).strip())
        has_mount = bool(re.search(r'id=["\'](root|app|__next|__nuxt|application)["\']', html, re.I))
        n_scripts = html.lower().count("<script")
        n_links = html.lower().count("<a ")
        return (has_mount and text_len < 1500) or (text_len < 250 and n_links < 5 and n_scripts > 3)

    def _auto_detect_engine(self) -> str:
        """Probe the start URL and pick the cheapest engine that will actually work:
        httpx for static HTML, Playwright when the page is JS-rendered or behind a
        bot challenge (Cloudflare)."""
        blocked = empty = False
        try:
            resp = self._http_get(self.start_url)
            blocked = resp.status_code in (403, 503) or (
                resp.status_code == 200 and self._is_challenge(resp.text))
            empty = resp.status_code == 200 and self._is_spa_shell(resp.text)
        except Exception:
            blocked = True
        if blocked or empty:
            if self._playwright_available():
                why = "anti-bot challenge" if blocked else "JavaScript-rendered content"
                self._log(f"Auto: detected {why} — using Playwright (stealth)", "info")
                return "playwright"
            self._log("Auto: page needs a browser but Playwright isn't installed — "
                      "using httpx (results may be limited)", "warn")
        else:
            self._log("Auto: static HTML works — using httpx (fast)", "info")
        return "httpx"

    def _make_client(self):
        """Create the HTTP transport for the chosen engine (httpx or requests)."""
        engine = (self.http_engine or "httpx").lower()
        if engine == "requests":
            import requests
            try:                       # silence the verify=False InsecureRequestWarning
                import urllib3
                urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            except Exception:
                pass
            sess = requests.Session()
            sess.headers.update(_DEFAULT_HEADERS)
            sess.verify = False
            return sess
        # httpx / playwright / crawl4ai all use httpx as the base HTTP transport;
        # the latter two additionally render JS in _fetch().
        return httpx.Client(
            headers=_DEFAULT_HEADERS, follow_redirects=True,
            timeout=self.timeout, verify=False,
        )

    def _http_get(self, url: str):
        """Engine-agnostic GET returning a response with .status_code/.headers/.text/.content/.url."""
        if (self.http_engine or "").lower() == "requests":
            return self._client.get(url, timeout=self.timeout, allow_redirects=True)
        return self._client.get(url)

    def _load_robots(self) -> None:
        parsed = urlparse(self.start_url)
        robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
        rp = RobotFileParser()
        try:
            resp = self._http_get(robots_url)
            if resp.status_code == 200:
                rp.parse(resp.text.splitlines())
                self._robots = rp
                self._log(f"Loaded robots.txt from {robots_url}", "info")
            else:
                self._log("No robots.txt found (status %d) — crawling allowed" % resp.status_code, "info")
        except Exception as exc:                       # network error -> don't block crawl
            self._log(f"Could not fetch robots.txt ({exc}); proceeding", "warn")

    # ------------------------------------------------------------------ #
    def _allowed_by_robots(self, url: str) -> bool:
        if not self.respect_robots or self._robots is None:
            return True
        try:
            return self._robots.can_fetch(_DEFAULT_HEADERS["User-Agent"], url)
        except Exception:
            return True

    def _is_internal(self, url: str) -> bool:
        netloc = urlparse(url).netloc
        if not netloc:
            return True
        if not self.same_domain_only:
            return True
        base = self._base_netloc.replace("www.", "")
        cur = netloc.replace("www.", "")
        return cur == base or cur.endswith("." + base)

    @staticmethod
    def _normalize(url: str) -> str:
        url, _ = urldefrag(url)
        return url.rstrip("/") or url

    def _should_skip(self, url: str) -> Tuple[bool, str]:
        low = url.lower()
        if any(low.split("?")[0].endswith(ext) for ext in _SKIP_EXT):
            return True, "media/static file"
        if any(h in low for h in _LOGIN_HINTS):
            return True, "requires authentication"
        if not self._is_internal(url):
            return True, "external link"
        if not self._allowed_by_robots(url):
            return True, "disallowed by robots.txt"
        return False, ""

    @staticmethod
    def _priority(url: str) -> int:
        path = urlparse(url).path.lower()
        return 0 if any(k in path for k in PRIORITY_KEYWORDS) else 1

    @staticmethod
    def _is_challenge(html: str) -> bool:
        """Detect a Cloudflare / bot-challenge interstitial in the HTML."""
        if not html:
            return False
        h = html[:5000].lower()
        return any(s in h for s in (
            "just a moment", "challenge-platform", "cf-browser-verification",
            "attention required", "/cdn-cgi/challenge", "enable javascript and cookies",
        ))

    # ------------------------------------------------------------------ #
    def _fetch(self, url: str) -> Optional[PageResult]:
        render_engine = self.http_engine in ("playwright", "crawl4ai")
        want_render = self.render_js or render_engine

        resp = None
        try:
            resp = self._http_get(url)
        except Exception as exc:
            if not want_render:
                self.stats.errors += 1
                self._log(f"Error fetching {url}: {exc}", "error")
                return None

        # A Cloudflare/bot challenge shows up as 403/503 or a 200 interstitial.
        # With a render engine we retry through the (stealth) browser, which can
        # clear it — instead of skipping the page as "auth required".
        blocked = (resp is None or resp.status_code in (403, 503)
                   or (resp.status_code == 200 and self._is_challenge(resp.text)))
        if blocked and want_render:
            html = self._render(url)
            if html and not self._is_challenge(html):
                is_fac = self._priority(url) == 0
                return PageResult(url=url, html=html, depth=0, is_faculty=is_fac, status=200)
            self.stats.skipped += 1
            self._log(f"Skipped {self._short(url)} — bot challenge not cleared", "warn")
            return None

        if resp is None:
            self.stats.errors += 1
            self._log(f"Error fetching {url}", "error")
            return None
        if resp.status_code == 404:
            self.stats.errors += 1
            self._log(f"Skipped {self._short(url)} — 404 not found", "warn")
            return None
        if resp.status_code in (401, 403):
            self.stats.skipped += 1
            self._log(f"Skipped {self._short(url)} — requires authentication ({resp.status_code})", "warn")
            return None
        if resp.status_code >= 400:
            self.stats.errors += 1
            self._log(f"Skipped {self._short(url)} — HTTP {resp.status_code}", "warn")
            return None

        ctype = resp.headers.get("content-type", "").lower()
        if "html" not in ctype and "xml" not in ctype:
            self.stats.skipped += 1
            return None

        html = resp.text
        final_url = str(resp.url)
        is_fac = self._priority(final_url) == 0

        # JS rendering for render engines on faculty pages, or empty SPA shells.
        if want_render and is_fac and (render_engine or self._looks_empty(html)):
            rendered = self._render(final_url)
            if rendered:
                html = rendered

        return PageResult(url=final_url, html=html, depth=0, is_faculty=is_fac,
                          content_type=ctype, status=resp.status_code)

    @staticmethod
    def _looks_empty(html: str) -> bool:
        # crude SPA detector: little text, or a root mount node with no content
        text_len = len(re.sub(r"<[^>]+>", "", html)) if html else 0
        return text_len < 800 or 'id="root"' in html or 'id="app"' in html

    def _ensure_browser(self) -> bool:
        """Launch the shared Playwright browser+context once (lazy). Returns success."""
        if self._pw_context is not None:
            return True
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return False
        try:
            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch(
                headless=True,
                args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
            )
            self._pw_context = self._browser.new_context(
                user_agent=_STEALTH_UA, locale="en-US",
                viewport={"width": 1366, "height": 900}, timezone_id="Europe/Paris",
            )
            self._pw_context.add_init_script(_STEALTH_JS)
            return True
        except Exception as exc:
            self._log(f"Playwright launch failed: {exc}", "warn")
            return False

    def _close_browser(self) -> None:
        for obj, meth in ((self._pw_context, "close"), (self._browser, "close"), (self._pw, "stop")):
            try:
                if obj is not None:
                    getattr(obj, meth)()
            except Exception:
                pass
        self._pw = self._browser = self._pw_context = None

    def _render(self, url: str) -> Optional[str]:
        """Render a page (crawl4ai if that engine is chosen, else Playwright)."""
        if self.http_engine == "crawl4ai":
            html = self._render_crawl4ai(url)
            if html:
                return html
            # fall through to Playwright / static if crawl4ai is unavailable
        if not self._ensure_browser():
            self._log("Playwright/crawl4ai not installed — using static HTML for this page", "warn")
            return None
        # Cloudflare's managed challenge clears inconsistently in headless mode, so
        # retry the navigation a few times — each attempt has a fresh chance.
        last_html = None
        for attempt in range(self.render_retries):
            page = None
            try:
                page = self._pw_context.new_page()
                # domcontentloaded is reliable; networkidle often never settles on heavy
                # marketing sites and would hard-timeout, so only wait for it briefly.
                page.goto(url, wait_until="domcontentloaded", timeout=int(self.timeout * 1000))
                # wait out a managed bot challenge ("Just a moment...") if present
                for _ in range(15):
                    try:
                        title = (page.title() or "").lower()
                    except Exception:
                        title = ""
                    if not any(t in title for t in _CHALLENGE_TITLES):
                        break
                    page.wait_for_timeout(1000)
                try:
                    page.wait_for_load_state("networkidle", timeout=5000)
                except Exception:
                    pass
                try:
                    page.wait_for_selector(
                        "a[href^='mailto:'], [class*=faculty], [class*=profile], "
                        "[class*=people], [class*=person], [class*=member], table",
                        timeout=3000,
                    )
                except Exception:
                    pass
                page.wait_for_timeout(500)   # final settle for late JS injection
                last_html = page.content()
                if not self._is_challenge(last_html):
                    self._log(f"Rendered {self._short(url)} with Playwright", "info")
                    return last_html
                # still challenged — wait a beat and retry
                page.wait_for_timeout(1500)
            except Exception as exc:
                self._log(f"Playwright render attempt {attempt + 1} failed for {url}: {exc}", "warn")
            finally:
                if page is not None:
                    try:
                        page.close()
                    except Exception:
                        pass
        if last_html and self._is_challenge(last_html):
            self._log(f"Bot challenge persisted after {self.render_retries} attempts: {self._short(url)}", "warn")
        return last_html

    def _render_crawl4ai(self, url: str) -> Optional[str]:
        """Best-effort render via crawl4ai (optional, API-version tolerant)."""
        try:
            import asyncio
            from crawl4ai import AsyncWebCrawler
        except Exception:
            self._log("crawl4ai not installed — falling back", "warn")
            return None
        try:
            async def _run():
                async with AsyncWebCrawler(verbose=False) as c:
                    res = await c.arun(url=url)
                    return getattr(res, "html", None) or getattr(res, "cleaned_html", None)
            html = asyncio.run(_run())
            if html:
                self._log(f"Rendered {self._short(url)} with crawl4ai", "info")
            return html
        except Exception as exc:
            self._log(f"crawl4ai render failed for {url}: {exc}", "warn")
            return None

    # ------------------------------------------------------------------ #
    def _extract_links(self, html: str, base_url: str) -> List[str]:
        links: List[str] = []
        for m in re.finditer(r'href\s*=\s*["\']([^"\']+)["\']', html, re.IGNORECASE):
            href = m.group(1).strip()
            if href.lower().startswith(("mailto:", "tel:", "javascript:", "#", "data:")):
                continue
            links.append(self._normalize(urljoin(base_url, href)))
        return links

    @staticmethod
    def _pagination_links(html: str, base_url: str) -> List[str]:
        """Detect explicit pagination links so paginated faculty lists are followed."""
        out: List[str] = []
        for m in re.finditer(
            r'href\s*=\s*["\']([^"\']*(?:[?&](?:page|start|p|offset)=\d+|/page/\d+)[^"\']*)["\']',
            html, re.IGNORECASE,
        ):
            out.append(urljoin(base_url, m.group(1)))
        return out

    @staticmethod
    def _short(url: str) -> str:
        p = urlparse(url)
        path = p.path or "/"
        return path if len(path) < 60 else path[:57] + "..."

    def _sleep(self) -> None:
        time.sleep(random.uniform(*self.delay_range))

    # ------------------------------------------------------------------ #
    def _pop_crawlable(self, heap) -> Optional[Tuple[str, int]]:
        """Pop the next allowed, unvisited URL from the priority heap."""
        import heapq
        while heap:
            _, depth, _, url = heapq.heappop(heap)
            if url in self.visited:
                continue
            self.visited.add(url)
            skip, reason = self._should_skip(url)
            if skip:
                self.stats.skipped += 1
                if reason in ("requires authentication", "disallowed by robots.txt"):
                    self._log(f"Skipped {self._short(url)} — {reason}", "warn")
                continue
            return url, depth
        return None

    def _enqueue_links(self, result: "PageResult", depth: int, heap, queued: Set[str],
                       counter: List[int]) -> None:
        """Push the in-scope links found on ``result`` onto the heap."""
        import heapq
        if depth >= self.max_depth:
            return
        new_links = self._extract_links(result.html, result.url)
        new_links += self._pagination_links(result.html, result.url)
        for link in new_links:
            link = self._normalize(link)
            if link in self.visited or link in queued:
                continue
            low = link.lower().split("?")[0]
            if any(low.endswith(ext) for ext in _SKIP_EXT):
                if self.follow_pdfs and low.endswith(".pdf") and result.is_faculty:
                    if link not in self.pdf_links:
                        self.pdf_links.append(link)
                        self.stats.pdfs += 1
                continue
            if not self._is_internal(link):
                continue
            counter[0] += 1
            queued.add(link)
            heapq.heappush(heap, (self._priority(link), depth + 1, counter[0], link))

    def crawl(self) -> Iterator[PageResult]:
        """
        Yield :class:`PageResult` for each successfully fetched HTML page.

        Static engines (httpx/requests) fetch up to ``concurrency`` pages in
        parallel; render engines run sequentially on a single reused browser.
        """
        self._setup()
        from concurrent.futures import ThreadPoolExecutor, as_completed

        # Anything that drives Playwright must stay single-threaded (sync API is
        # thread-affine), so JS rendering forces sequential crawling.
        render_active = self.render_js or self.http_engine in ("playwright", "crawl4ai")
        workers = 1 if render_active else max(1, int(self.concurrency))

        counter = [0]
        start = self._normalize(self.start_url)
        heap: List[Tuple[int, int, int, str]] = [(0, 0, 0, start)]
        queued: Set[str] = {start}

        def _task(u: str):
            self._sleep()           # polite delay; overlaps across parallel workers
            return self._fetch(u)

        try:
            if workers == 1:
                # --- sequential path (render engines) ---
                while self.stats.fetched < self.max_pages:
                    nxt = self._pop_crawlable(heap)
                    if nxt is None:
                        break
                    url, depth = nxt
                    result = _task(url)
                    if result is None:
                        continue
                    result.depth = depth
                    self.stats.fetched += 1
                    yield result
                    self._enqueue_links(result, depth, heap, queued, counter)
            else:
                # --- concurrent path (static engines) ---
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    while self.stats.fetched < self.max_pages:
                        budget = min(workers, self.max_pages - self.stats.fetched)
                        batch: List[Tuple[str, int]] = []
                        while len(batch) < budget:
                            nxt = self._pop_crawlable(heap)
                            if nxt is None:
                                break
                            batch.append(nxt)
                        if not batch:
                            break
                        futures = {pool.submit(_task, u): (u, d) for u, d in batch}
                        for fut in as_completed(futures):
                            u, depth = futures[fut]
                            try:
                                result = fut.result()
                            except Exception as exc:
                                self.stats.errors += 1
                                self._log(f"Error fetching {u}: {exc}", "error")
                                continue
                            if result is None or self.stats.fetched >= self.max_pages:
                                continue
                            result.depth = depth
                            self.stats.fetched += 1
                            yield result
                            self._enqueue_links(result, depth, heap, queued, counter)
        finally:
            # Keep the browser alive so a follow-up enrichment pass can reuse it
            # (the caller closes it via close()); only drop the HTTP client here.
            if not self.keep_browser:
                self._close_browser()
            if self._client:
                try:
                    self._client.close()
                except Exception:
                    pass
                self._client = None

    def render(self, url: str) -> Optional[str]:
        """Public stealth render (used by the enricher for bot-protected profiles)."""
        if self._pw_context is None and not self._ensure_browser():
            return None
        return self._render(url)

    def close(self) -> None:
        """Release the browser and HTTP client. Safe to call multiple times."""
        self._close_browser()
        if self._client:
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None

    # ------------------------------------------------------------------ #
    def fetch_pdf_text(self, url: str) -> Optional[str]:
        """Download a PDF (faculty list) and extract its text via pdfplumber (optional)."""
        try:
            import pdfplumber
            import io
        except ImportError:
            self._log("pdfplumber not installed — skipping PDF extraction", "warn")
            return None
        try:
            if self._client is None:
                self._client = self._make_client()
            resp = self._http_get(url)
            if resp.status_code != 200:
                return None
            text_parts = []
            with pdfplumber.open(io.BytesIO(resp.content)) as pdf:
                for page in pdf.pages:
                    text_parts.append(page.extract_text() or "")
            return "\n".join(text_parts)
        except Exception as exc:
            self._log(f"PDF extraction failed for {url}: {exc}", "warn")
            return None
