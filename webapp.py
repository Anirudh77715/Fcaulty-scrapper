#!/usr/bin/env python3
"""
webapp.py
=========

A tiny local web UI for the faculty scraper — no extra dependencies (uses Python's
standard-library ``http.server``).

Run:
    python webapp.py            # then open http://127.0.0.1:8000
    python webapp.py --port 9000 --no-open

Features
--------
- Paste a college/university URL and start a crawl from the browser.
- Choose the crawl **engine/library** (httpx / requests / playwright / crawl4ai)
  and the HTML **parser** (lxml / html.parser).  Unavailable libraries are detected
  and disabled in the UI.
- Live progress bar, stats and activity log (polled while the crawl runs).
- Browse the results in a filterable table and download them as CSV or JSON.

Each completed job is also saved server-side under ``web_output/``.
"""

from __future__ import annotations

import argparse
import json
import os
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import crawler as crawler_mod
import extractor
import exporter

HERE = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = os.path.join(HERE, "web_output")

# job_id -> job dict
JOBS: dict = {}
JOBS_LOCK = threading.Lock()


# --------------------------------------------------------------------------- #
# Library availability
# --------------------------------------------------------------------------- #

def available_libraries() -> dict:
    libs = {"httpx": True, "requests": True}  # required core deps
    for name in ("playwright", "crawl4ai", "pdfplumber", "lxml"):
        try:
            __import__(name)
            libs[name] = True
        except Exception:
            libs[name] = False
    return libs


# --------------------------------------------------------------------------- #
# Job runner
# --------------------------------------------------------------------------- #

def _new_job() -> dict:
    return {
        "status": "running",          # running | done | error
        "logs": [],                   # list of {msg, level}
        "professors": 0, "emails": 0, "categories": 0,
        "pages": 0, "skipped": 0, "errors": 0, "pdfs": 0,
        "max_pages": 0, "elapsed": 0.0,
        "records": None, "error": None,
        "csv": None, "json": None, "url": "", "engine": "",
    }


def run_job(job_id: str, params: dict) -> None:
    job = JOBS[job_id]
    start = time.time()

    def on_log(msg: str, level: str = "info") -> None:
        with JOBS_LOCK:
            job["logs"].append({"msg": msg, "level": level})
            if len(job["logs"]) > 400:
                del job["logs"][:200]

    try:
        url = params["url"].strip()
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        engine = params.get("engine", "httpx")
        parser = params.get("parser", "lxml")
        max_pages = int(params.get("max_pages", 300))
        job["max_pages"] = max_pages
        job["url"] = url
        job["engine"] = engine

        crawler = crawler_mod.Crawler(
            start_url=url,
            max_pages=max_pages,
            max_depth=int(params.get("max_depth", 4)),
            delay_range=(float(params.get("delay_min", 0.8)), float(params.get("delay_max", 1.2))),
            respect_robots=bool(params.get("respect_robots", True)),
            render_js=bool(params.get("render", False)),
            follow_pdfs=bool(params.get("follow_pdfs", True)),
            same_domain_only=not bool(params.get("all_domains", False)),
            http_engine=engine,
            concurrency=int(params.get("concurrency", 8) or 8),
            keep_browser=True,          # reused by the enrichment pass
            on_log=on_log,
        )

        all_records: list = []
        for page in crawler.crawl():
            recs = extractor.extract_professors(page.html, page.url,
                                                full_scan=page.is_faculty, parser=parser)
            if recs:
                all_records.extend(recs)
                on_log(f"Crawled {crawler_mod.Crawler._short(page.url)} — {len(recs)} professors found", "ok")
            else:
                on_log(f"Crawled {crawler_mod.Crawler._short(page.url)} — 0 professors", "info")

            finalized = extractor.finalize(all_records)
            with JOBS_LOCK:
                job["professors"] = len(finalized)
                job["emails"] = sum(1 for r in finalized if r.get("email"))
                job["categories"] = len({r.get("primary_category") for r in finalized if r.get("primary_category")})
                job["pages"] = crawler.stats.fetched
                job["skipped"] = crawler.stats.skipped
                job["errors"] = crawler.stats.errors
                job["pdfs"] = crawler.stats.pdfs

        # optional PDF faculty lists
        if crawler.pdf_links and params.get("follow_pdfs", True):
            on_log(f"Found {len(crawler.pdf_links)} faculty PDF(s); extracting...", "info")
            for pdf_url in crawler.pdf_links[:20]:
                text = crawler.fetch_pdf_text(pdf_url)
                if text:
                    recs = extractor.extract_from_text(text, pdf_url)
                    all_records.extend(recs)
                    on_log(f"PDF {crawler_mod.Crawler._short(pdf_url)} — {len(recs)} professors", "ok")

        # optional sitemap discovery: scrape the complete roster of profile pages
        if params.get("sitemap"):
            import enricher
            urls = enricher.discover_profiles_from_sitemap(
                url, keyword=params.get("sitemap_keyword", "faculty-member"), on_log=on_log)
            if urls:
                all_records.extend(enricher.scrape_profiles(
                    urls, concurrency=int(params.get("concurrency", 8) or 8), on_log=on_log))

        finalized = extractor.finalize(all_records)

        # profile enrichment (default on): fetch per-person profile pages for missing emails.
        # Fast HTTP by default; the slow stealth-browser path is opt-in (enrich_render).
        if params.get("enrich", True):
            import enricher
            use_browser = bool(params.get("enrich_render")) and crawler.http_engine in ("playwright", "crawl4ai")
            if use_browser:
                crawler.render_retries = 1
            render_fn = crawler.render if use_browser else None
            enricher.enrich(finalized, concurrency=int(params.get("concurrency", 8) or 8),
                            render_fn=render_fn, on_log=on_log)
            finalized = extractor.finalize(finalized)
            with JOBS_LOCK:
                job["professors"] = len(finalized)
                job["emails"] = sum(1 for r in finalized if r.get("email"))
        crawler.close()

        # save server-side
        os.makedirs(OUTPUT_DIR, exist_ok=True)
        prefix = os.path.join(OUTPUT_DIR, _safe_name(url))
        csv_path, json_path = exporter.export(finalized, prefix)

        with JOBS_LOCK:
            job["records"] = finalized
            job["professors"] = len(finalized)
            job["emails"] = sum(1 for r in finalized if r.get("email"))
            job["categories"] = len({r.get("primary_category") for r in finalized if r.get("primary_category")})
            job["csv"] = os.path.relpath(csv_path, HERE)
            job["json"] = os.path.relpath(json_path, HERE)
            job["elapsed"] = round(time.time() - start, 1)
            job["status"] = "done"
        on_log(f"Done — {len(finalized)} professors in {job['elapsed']}s", "ok")

    except Exception as exc:  # noqa: BLE001 - surface any failure to the UI
        with JOBS_LOCK:
            job["status"] = "error"
            job["error"] = str(exc)
            job["elapsed"] = round(time.time() - start, 1)
        on_log(f"Error: {exc}", "error")


def _safe_name(url: str) -> str:
    netloc = urlparse(url).netloc.replace("www.", "") or "site"
    return "".join(c if c.isalnum() else "_" for c in netloc)[:40]


# --------------------------------------------------------------------------- #
# HTTP handler
# --------------------------------------------------------------------------- #

class Handler(BaseHTTPRequestHandler):
    server_version = "FacultyScraperUI/1.0"

    def log_message(self, fmt, *args):  # keep the console quiet
        pass

    # --- helpers ---
    def _send_json(self, obj, status=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path, content_type, download_name=None):
        if not os.path.isfile(path):
            self._send_json({"error": "file not found"}, 404)
            return
        with open(path, "rb") as fh:
            data = fh.read()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        if download_name:
            self.send_header("Content-Disposition", f'attachment; filename="{download_name}"')
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    # --- routes ---
    def do_GET(self):
        parsed = urlparse(self.path)
        route = parsed.path
        if route in ("/", "/index.html"):
            self._send_file(os.path.join(HERE, "index.html"), "text/html; charset=utf-8")
            return
        if route == "/api/libraries":
            self._send_json(available_libraries())
            return
        if route == "/api/status":
            qs = parse_qs(parsed.query)
            job_id = (qs.get("job") or [""])[0]
            job = JOBS.get(job_id)
            if not job:
                self._send_json({"error": "unknown job"}, 404)
                return
            with JOBS_LOCK:
                payload = {k: v for k, v in job.items() if k != "records"}
                payload["logs"] = job["logs"][-40:]
                payload["has_records"] = job["records"] is not None
                if job["status"] == "done":
                    payload["records"] = job["records"]
            self._send_json(payload)
            return
        if route == "/download":
            qs = parse_qs(parsed.query)
            job_id = (qs.get("job") or [""])[0]
            fmt = (qs.get("fmt") or ["csv"])[0]
            job = JOBS.get(job_id)
            if not job or not job.get(fmt):
                self._send_json({"error": "not ready"}, 404)
                return
            path = os.path.join(HERE, job[fmt])
            ctype = "text/csv" if fmt == "csv" else "application/json"
            self._send_file(path, ctype, os.path.basename(path))
            return
        self._send_json({"error": "not found"}, 404)

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path != "/api/scrape":
            self._send_json({"error": "not found"}, 404)
            return
        length = int(self.headers.get("Content-Length", 0))
        try:
            params = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self._send_json({"error": "invalid JSON"}, 400)
            return
        if not params.get("url"):
            self._send_json({"error": "url is required"}, 400)
            return
        job_id = uuid.uuid4().hex[:12]
        JOBS[job_id] = _new_job()
        threading.Thread(target=run_job, args=(job_id, params), daemon=True).start()
        self._send_json({"job": job_id})


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Local web UI for the faculty scraper")
    # Cloud hosts (Render/Railway/Fly/HF Spaces) inject $PORT and need 0.0.0.0.
    in_cloud = bool(os.environ.get("PORT"))
    ap.add_argument("--host", default="0.0.0.0" if in_cloud else "127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8000)))
    ap.add_argument("--no-open", action="store_true", help="do not auto-open the browser")
    args = ap.parse_args(argv)
    if in_cloud:
        args.no_open = True

    if not os.path.isfile(os.path.join(HERE, "index.html")):
        print("ERROR: index.html not found next to webapp.py")
        return 1

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}"
    print(f"Faculty Scraper UI running at {url}")
    print("Press Ctrl+C to stop.")
    if not args.no_open:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
        server.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
