# Faculty Scraper

A command-line tool that crawls any college/university website and extracts every
professor / faculty member's **name, email, research domain, and department**, then
saves the results as both **CSV** and **JSON**.

Everything runs **100% free** — no paid APIs.

---

## Works on any college site (Auto mode)

You don't have to know how a site is built. Leave the engine on **Auto** (default)
and the tool adapts:

1. **Probes the start URL** and picks the engine — fast HTTP for static HTML, or a
   **stealth browser** for JavaScript/SPA pages and Cloudflare-protected sites.
2. **Crawls** the directory and extracts names/emails/departments from every page.
3. **Sitemap discovery** — if a site hides its roster behind JS, it can pull every
   profile URL from the XML sitemap (`--sitemap`).
4. **Profile enrichment (on by default)** — for anyone still missing an email, it
   **auto-discovers the profile-URL pattern** (`…/faculty/{slug}`, `…/people/{slug}`,
   `…/faculty-member/{slug}`, …) by inference or probing, builds the slug from the
   name (both `first-last` and `last-first` conventions), and fetches the profile.

This handles the common shapes — static lists, JS/SPA directories (e.g. HEC), PDF
lists, and per-profile emails — without manual configuration. **Heavily
bot-protected SPA sites (e.g. Cloudflare-gated INSEAD listings)** are the hard edge:
the browser can read individual profiles but the challenge clears inconsistently and
slowly headlessly, so a *complete* roster isn't guaranteed (see below).

## Features

- **Crawls** from a homepage, prioritising faculty-related links
  (`faculty`, `professor`, `people`, `staff`, `academics`, `department`,
  `research`, `team`, `directory`, `about`).
- **Three detection strategies** on every page: title-keyword matching, HTML
  structure patterns (cards / tables / lists), and a full-text scan on
  faculty/people/directory pages.
- **Aggressive email decoding** — standard regex, spelled-out obfuscation
  (`john dot doe at iitk dot ac dot in`), HTML entities, Unicode look-alikes,
  zero-width characters, and **Cloudflare `data-cfemail`** XOR decoding.
- **Research-domain extraction** from "research interests / specialization /
  expertise …" cues and the department name.
- **Auto-categorisation** into one of eight categories.
- **De-duplication** across pages — the same person is merged, keeping the most
  complete record.
- **Robust crawling** — robots.txt, polite random delays, pagination following,
  PDF faculty lists, optional JS rendering, 404/redirect handling.
- **Beautiful terminal UI** (progress bar, live stats table, per-page logs).

---

## Installation

```bash
pip install crawl4ai beautifulsoup4 lxml requests httpx playwright pandas rich
playwright install chromium
```

Or, using the pinned file (core deps only — optional ones are commented):

```bash
pip install -r requirements.txt
playwright install chromium      # only if you use --render
```

> **Minimum to run:** `beautifulsoup4 lxml httpx requests pandas rich pytest`.
> `playwright`, `crawl4ai`, and `pdfplumber` are **optional** and only needed for
> JS rendering, the alternative crawl engine, and PDF parsing respectively. The
> tool degrades gracefully if they are not installed.

---

## Usage

### Option A — Local web UI (browser)

A zero-dependency local web app (Python stdlib only). Paste a URL, pick the crawl
**engine/library** and **parser**, watch live progress, browse the results in a
filterable table, and download CSV/JSON:

```bash
python webapp.py            # opens http://127.0.0.1:8000 in your browser
python webapp.py --port 9000 --no-open
```

- **Engine dropdown:** `httpx` (fast static), `requests` (alternative), `playwright`
  (JS-rendered), `crawl4ai` (advanced). Libraries that aren't installed are detected
  and disabled in the UI.
- **Parser dropdown:** `lxml` or `html.parser`.
- Live progress bar + stats (professors / emails decoded / categories / pages) + activity log.
- Filter the results by text, category, and confidence; click column headers to sort.
- **Download CSV / JSON** buttons; each run is also saved under `web_output/`.

### Option B — Command line

```bash
python scraper.py --url https://www.iitk.ac.in --output results/iitk
```

This creates:

```
results/iitk_professors.csv
results/iitk_professors.json
```

### Options

| Flag            | Default | Description                                            |
|-----------------|---------|--------------------------------------------------------|
| `--url`         | —       | **(required)** homepage URL to start from              |
| `--output`      | —       | **(required)** output prefix (`results/iitk`)          |
| `--max-pages`   | `300`   | maximum pages to crawl                                 |
| `--max-depth`   | `4`     | maximum crawl depth                                    |
| `--concurrency` | `8`     | parallel page fetches (static engines; render uses 1)  |
| `--no-enrich`   | off     | disable the profile-enrichment pass (on by default)    |
| `--enrich-render` | off   | use the stealth browser for Cloudflare-blocked profiles during enrichment (slow) |
| `--profile-template` | auto | profile URL template with `{slug}` (auto-inferred/probed if omitted) |
| `--delay-min`   | `0.8`   | minimum delay between requests (seconds)               |
| `--delay-max`   | `1.2`   | maximum delay between requests (seconds)               |
| `--no-robots`   | off     | ignore `robots.txt`                                    |
| `--render`      | off     | render JS-heavy faculty pages with Playwright          |
| `--no-pdf`      | off     | do not download / parse faculty PDF lists              |
| `--all-domains` | off     | allow crawling outside the start domain                |
| `--skip-tests`  | off     | skip the email_decoder self-test at startup            |

The decoder unit tests run automatically at startup (per spec). Run them directly with:

```bash
python -m pytest test_email_decoder.py -v
```

---

## Output schema

Each record:

```json
{
  "id": 1,
  "name": "Prof. Rahul Sharma",
  "title": "Associate Professor",
  "email": "rahul.sharma@iitk.ac.in",
  "email_raw": "rahul dot sharma at iitk dot ac dot in",
  "research_domains": ["Machine Learning", "Computer Vision"],
  "department": "Department of Computer Science and Engineering",
  "primary_category": "Science & Engineering",
  "profile_url": "https://www.iitk.ac.in/cse/rahul-sharma",
  "source_page": "https://www.iitk.ac.in/cse/faculty",
  "confidence": "high"
}
```

**Confidence:**
- `high` — name + email + department + research domains all present
- `medium` — name + at least 2 of the above
- `low` — name only, or name + 1 other field

`email_raw` always preserves the originally-found (possibly obfuscated) string so
you can manually verify any decoded address. Professors with no email are still
included with `email: null`.

---

## Project structure

```
professor_scraper/
├── scraper.py          # CLI entry point (rich UI, orchestration)
├── webapp.py           # local web UI server (stdlib http.server, no deps)
├── index.html          # web UI front-end (served by webapp.py)
├── crawler.py          # URL crawling logic (httpx/requests + optional Playwright/crawl4ai/PDF)
├── extractor.py        # name + title detection (all 3 strategies) + dedup
├── email_decoder.py    # all email decoding methods
├── test_email_decoder.py  # unit tests for the decoder
├── categorizer.py      # domain categorization
├── exporter.py         # CSV + JSON export (pandas)
├── requirements.txt
└── README.md
```

---

## Notes on the crawling engine

The spec lists `crawl4ai`. The implemented default engine is **`httpx` +
BeautifulSoup + an optional Playwright fallback**, which is lighter, more reliable
across environments, and provides the same capabilities (JS rendering, polite
crawling). `crawl4ai` is kept in `requirements.txt` and can be plugged in; the
tool works fully without it.

### Email extraction techniques

Beyond standard regex, the decoder handles: spelled-out obfuscation
(`john dot doe at iitk dot ac dot in`), HTML entities, Unicode look-alikes,
zero-width characters, **Cloudflare `data-cfemail`**, **JS-injected** addresses
(via the Playwright/crawl4ai engines), addresses **split across `<span>`s**,
**hidden decoy junk** inside an address (`john<span style="display:none">X</span>@uni.edu`),
emails stored in **attributes** (`title`, `data-email`, `aria-label`…), and
**CSS-reversed** addresses (`direction:rtl` / `unicode-bidi:bidi-override`).

> **Note on font-glyph obfuscation:** a few sites display emails using a *custom
> web font* that remaps glyphs (the source characters differ from what you see).
> Decoding that requires the font's cmap and is not attempted — those addresses
> can't be recovered by any scraper without the font file.

### Profile enrichment (`--enrich`) — for JS-only directories

Some directories (e.g. **hec.edu**) render the faculty list with client-side
JavaScript and navigate to profiles via `onclick`/framework routing rather than
`<a href>` links, and show **no emails on the listing**. The crawler can see the
**names** but can't follow JS-only navigation to the profile pages where emails live.

`--enrich` solves this: after crawling, it infers the profile-URL pattern from the
profile pages it *did* reach (e.g. `…/faculty-member/{slug}`), builds the slug for
every professor still missing an email (`Mohammed Abdellaoui` → `abdellaoui-mohammed`),
and fetches those profile pages directly and concurrently to pull the email.

> Real result on `hec.edu`: emails went from **118 → 270** (2.3×) in ~3 minutes.
> The profile pages are server-rendered, so enrichment uses fast plain HTTP — no
> browser needed. The slug builder handles SURNAME-first directory names, accents,
> hyphenated names, and tries several slug variants.

### Sitemap discovery (`--sitemap`) — the complete roster

When a JS directory won't reveal its full list at all (HEC loads cards from an
AJAX endpoint that a scraper can't reliably page through), the **XML sitemap** is
the authoritative source — it lists every page. `--sitemap` fetches the sitemap,
collects every profile URL (e.g. all `…/faculty-member/<slug>`), de-dupes language
variants, and scrapes each profile directly for name + email + department.

```bash
python scraper.py --url https://www.hec.edu --output results/hec --sitemap
```

> Real result on `hec.edu`: the sitemap yielded **367 unique professors**; scraping
> them gave **365 professors with 309 emails (85%)** in ~2 minutes — the complete,
> authoritative roster, versus ~118 emails from crawling alone.

### Performance

- **Parallel fetching** — static engines (`httpx`/`requests`) fetch up to
  `--concurrency` pages at once (default 8). Measured ~**3.7× faster** on a
  12-page crawl (15.8 s → 4.3 s). Raise it for big sites, lower it to be gentler.
- **Reused browser** — the Playwright engine launches Chromium **once** and opens
  a lightweight page per URL, instead of relaunching the browser for every page.
- JS rendering (`playwright`/`crawl4ai`, or `--render`) runs **sequentially**
  (the Playwright sync API is single-threaded), so concurrency applies to static
  crawls. Use a static engine where possible and only render JS-heavy pages.

### Bot-protected sites (Cloudflare)

Some sites (e.g. **insead.edu**) sit behind a Cloudflare "Just a moment…" challenge
that blocks plain HTTP (403). The `playwright` engine runs a **stealth** browser
(masked `navigator.webdriver`, realistic UA/viewport/locale, `--disable-blink-features`)
and **waits out the challenge**, which clears it for profile pages. Emails delivered
as a `mailto:` link with tracking params (`mailto:x@uni.edu?utm_source=…`) are decoded
correctly (the query string is stripped).

> Caveat: Cloudflare clears inconsistently in headless mode — individual profile
> pages usually pass, but a JavaScript **listing/search** page (no sitemap, SPA) may
> not, so auto-enumerating the *full* roster of such a site isn't guaranteed. When it
> can't list everyone, point the tool at known profile URLs, or supply the names so
> the slug builder can construct `…/faculty/<first>-<last>` URLs and fetch each.

### Edge cases handled

JS/SPA pages (`--render`), paginated lists (`/page/2`, `?page=2`, `?start=20`),
the same professor on many pages (dedup + merge), PDF faculty lists (`pdfplumber`),
name normalisation — `"Sharma, R.K."` → `"R.K. Sharma"`, `"EVRARD Yves Emeritus
Professor Marketing"` → name `"Yves Evrard"` + title `"Emeritus Professor"`,
ALL-CAPS surnames title-cased — garbled department repair (sentence fragments
trimmed to `"School of Economics"`), non-English / transliterated names (kept
as-is), 404s (skipped + logged), and circular redirects (visited-set).
