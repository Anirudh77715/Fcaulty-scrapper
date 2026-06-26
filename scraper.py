#!/usr/bin/env python3
"""
scraper.py
==========

College / university faculty scraper — main entry point.

Usage
-----
    python scraper.py --url https://www.iitk.ac.in --output results/iitk

Creates:
    results/iitk_professors.csv
    results/iitk_professors.json

Run ``python scraper.py --help`` for all options.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from collections import deque
from typing import Deque, Dict, List, Tuple

from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.progress import (
    BarColumn, MofNCompleteColumn, Progress, SpinnerColumn,
    TextColumn, TimeElapsedColumn,
)
from rich.table import Table

import crawler as crawler_mod
import extractor
import exporter

# Windows legacy consoles default to cp1252 and choke on non-Latin names — force UTF-8.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

console = Console()

LEVEL_STYLE = {"ok": "green", "info": "cyan", "warn": "yellow", "error": "red"}
LEVEL_ICON = {"ok": "✓", "info": "•", "warn": "⚠", "error": "✗"}


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Crawl a college/university website and extract faculty "
                    "names, emails, research domains and departments.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--url", required=True, help="Homepage URL to start crawling from")
    p.add_argument("--output", required=True,
                   help="Output path prefix, e.g. results/iitk -> results/iitk_professors.{csv,json}")
    p.add_argument("--max-pages", type=int, default=300, help="Maximum pages to crawl")
    p.add_argument("--max-depth", type=int, default=4, help="Maximum crawl depth")
    p.add_argument("--concurrency", type=int, default=8,
                   help="Parallel page fetches (static engines; JS rendering forces 1)")
    p.add_argument("--delay-min", type=float, default=0.8, help="Minimum delay between requests (s)")
    p.add_argument("--delay-max", type=float, default=1.2, help="Maximum delay between requests (s)")
    p.add_argument("--no-robots", action="store_true", help="Do NOT respect robots.txt")
    p.add_argument("--render", action="store_true",
                   help="Use Playwright to render JS-heavy faculty pages (needs playwright)")
    p.add_argument("--no-pdf", action="store_true", help="Do not download/parse faculty PDF lists")
    p.add_argument("--no-enrich", action="store_true",
                   help="Disable the post-crawl enrichment pass (which fetches each professor's "
                        "profile page to fill missing emails). Enrichment is ON by default.")
    p.add_argument("--enrich-render", action="store_true",
                   help="During enrichment, use the stealth browser for profiles blocked by "
                        "Cloudflare (slow). Default: fast HTTP only.")
    p.add_argument("--enrich-max", type=int, default=150,
                   help="Max profiles to fetch via the browser during enrichment (--enrich-render)")
    p.add_argument("--profile-template", default=None,
                   help="Profile URL template with {slug}, e.g. "
                        "'https://site.edu/faculty-member/{slug}' (auto-inferred if omitted)")
    p.add_argument("--sitemap", action="store_true",
                   help="Discover ALL profile pages from the site's XML sitemap and scrape them "
                        "directly (best for JS directories that hide the full roster)")
    p.add_argument("--sitemap-keyword", default="faculty-member",
                   help="Path keyword that marks a profile URL in the sitemap")
    p.add_argument("--all-domains", action="store_true",
                   help="Allow crawling outside the start domain (off by default)")
    p.add_argument("--skip-tests", action="store_true",
                   help="Skip running email_decoder unit tests at startup")
    return p.parse_args(argv)


# --------------------------------------------------------------------------- #
# Startup self-test
# --------------------------------------------------------------------------- #

def run_unit_tests() -> bool:
    """Run the email_decoder unit tests (spec requirement) and report the result."""
    console.print("[bold]Running email_decoder unit tests...[/bold]")
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "test_email_decoder.py", "-q"],
            capture_output=True, text=True, cwd=_here(),
        )
    except FileNotFoundError:
        console.print("[yellow]⚠ pytest not available — skipping self-test "
                      "(install with: pip install pytest)[/yellow]")
        return True

    tail = proc.stdout.strip().splitlines()[-1:] if proc.stdout else []
    if proc.returncode == 0:
        console.print(f"[green]✓ Unit tests passed[/green] [dim]({' '.join(tail)})[/dim]\n")
        return True
    console.print("[red]✗ Unit tests FAILED:[/red]")
    console.print(proc.stdout)
    console.print(proc.stderr)
    return False


def _here() -> str:
    import os
    return os.path.dirname(os.path.abspath(__file__))


# --------------------------------------------------------------------------- #
# Live UI
# --------------------------------------------------------------------------- #

class UI:
    def __init__(self, max_pages: int):
        self.logs: Deque[Tuple[str, str]] = deque(maxlen=10)
        self.progress = Progress(
            SpinnerColumn(),
            TextColumn("[bold blue]Crawling"),
            BarColumn(),
            MofNCompleteColumn(),
            TextColumn("pages"),
            TimeElapsedColumn(),
        )
        self.task = self.progress.add_task("crawl", total=max_pages)
        self.professors = 0
        self.emails = 0
        self.categories = 0

    def log(self, msg: str, level: str = "info") -> None:
        self.logs.append((msg, level))

    def stats_table(self) -> Table:
        t = Table(show_header=True, header_style="bold magenta", expand=False)
        t.add_column("Professors found", justify="right")
        t.add_column("Emails decoded", justify="right")
        t.add_column("Categories assigned", justify="right")
        t.add_row(str(self.professors), str(self.emails), str(self.categories))
        return t

    def log_panel(self) -> Panel:
        lines = []
        for msg, level in self.logs:
            icon = LEVEL_ICON.get(level, "•")
            style = LEVEL_STYLE.get(level, "white")
            lines.append(f"[{style}]{icon} {msg}[/{style}]")
        body = "\n".join(lines) if lines else "[dim]starting...[/dim]"
        return Panel(body, title="Activity", border_style="dim", height=12)

    def render(self) -> Group:
        return Group(self.progress, self.stats_table(), self.log_panel())


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def main(argv=None) -> int:
    args = parse_args(argv)

    if not args.skip_tests:
        if not run_unit_tests():
            console.print("[red]Aborting: fix the decoder or re-run with --skip-tests.[/red]")
            return 1

    console.rule(f"[bold]Faculty Scraper[/bold]  —  {args.url}")
    start_time = time.time()

    ui = UI(args.max_pages)
    crawler = crawler_mod.Crawler(
        start_url=args.url,
        max_pages=args.max_pages,
        max_depth=args.max_depth,
        delay_range=(args.delay_min, args.delay_max),
        respect_robots=not args.no_robots,
        render_js=args.render,
        follow_pdfs=not args.no_pdf,
        same_domain_only=not args.all_domains,
        http_engine="playwright" if args.render else "auto",
        concurrency=args.concurrency,
        keep_browser=True,          # reused by the enrichment pass below
        on_log=ui.log,
    )

    all_records: List[Dict] = []

    def recount() -> None:
        finalized = extractor.finalize(all_records)
        ui.professors = len(finalized)
        ui.emails = sum(1 for r in finalized if r.get("email"))
        ui.categories = len({r.get("primary_category") for r in finalized if r.get("primary_category")})

    with Live(ui.render(), console=console, refresh_per_second=4) as live:
        try:
            for page in crawler.crawl():
                records = extractor.extract_professors(page.html, page.url, full_scan=page.is_faculty)
                if records:
                    all_records.extend(records)
                    short = crawler_mod.Crawler._short(page.url)
                    ui.log(f"Crawled {short} — {len(records)} professors found", "ok")
                else:
                    ui.log(f"Crawled {crawler_mod.Crawler._short(page.url)} — 0 professors", "info")
                recount()
                ui.progress.update(ui.task, completed=crawler.stats.fetched)
                live.update(ui.render())
        except KeyboardInterrupt:
            ui.log("Interrupted by user — finalising what we have", "warn")
            live.update(ui.render())

        # --- PDF faculty lists (optional) ---
        if crawler.pdf_links and not args.no_pdf:
            ui.log(f"Found {len(crawler.pdf_links)} faculty PDF(s); extracting...", "info")
            live.update(ui.render())
            for pdf_url in crawler.pdf_links[:20]:
                text = crawler.fetch_pdf_text(pdf_url)
                if text:
                    recs = extractor.extract_from_text(text, pdf_url)
                    all_records.extend(recs)
                    ui.log(f"PDF {crawler_mod.Crawler._short(pdf_url)} — {len(recs)} professors", "ok")
                    recount()
                    live.update(ui.render())

    # --- sitemap profile discovery (complete roster for JS directories) ---
    if args.sitemap:
        import enricher
        console.print("[bold]Discovering profiles from sitemap...[/bold]")
        urls = enricher.discover_profiles_from_sitemap(
            args.url, keyword=args.sitemap_keyword,
            on_log=lambda m, l: console.print(f"  [dim]{m}[/dim]"))
        if urls:
            all_records.extend(enricher.scrape_profiles(
                urls, concurrency=args.concurrency,
                on_log=lambda m, l: console.print(f"  [dim]{m}[/dim]")))

    # --- finalise ---
    finalized = extractor.finalize(all_records)

    # --- profile enrichment (on by default): fetch per-person profile pages for missing emails ---
    if not args.no_enrich:
        import enricher
        console.print("[bold]Enriching profiles for missing emails...[/bold]")
        # Fast HTTP enrichment by default. Only use the (slow) stealth browser for
        # Cloudflare-blocked profiles when explicitly requested with --enrich-render.
        use_browser = args.enrich_render and crawler.http_engine in ("playwright", "crawl4ai")
        if use_browser:
            crawler.render_retries = 1   # fail fast per page during enrichment
        render_fn = crawler.render if use_browser else None
        enricher.enrich(finalized, template=args.profile_template,
                        concurrency=args.concurrency, render_fn=render_fn,
                        max_render_fetches=args.enrich_max,
                        on_log=lambda m, l: console.print(f"  [dim]{m}[/dim]"))
        finalized = extractor.finalize(finalized)   # recompute confidence/category with new emails
    crawler.close()

    # --- export ---
    csv_path, json_path = exporter.export(finalized, args.output)
    elapsed = time.time() - start_time

    _print_summary(finalized, crawler, csv_path, json_path, elapsed)
    return 0


def _print_summary(records, crawler, csv_path, json_path, elapsed) -> None:
    console.rule("[bold green]Done[/bold green]")

    summary = Table(title="Summary", header_style="bold cyan")
    summary.add_column("Metric")
    summary.add_column("Value", justify="right")
    summary.add_row("Total professors", str(len(records)))
    summary.add_row("With email", str(sum(1 for r in records if r.get("email"))))
    summary.add_row("Pages crawled", str(crawler.stats.fetched))
    summary.add_row("Pages skipped", str(crawler.stats.skipped))
    summary.add_row("Errors / 404s", str(crawler.stats.errors))
    summary.add_row("PDFs found", str(crawler.stats.pdfs))
    summary.add_row("Time taken", f"{elapsed:.1f} s")
    console.print(summary)

    breakdown = exporter.category_breakdown(records)
    if breakdown:
        cat = Table(title="By category", header_style="bold magenta")
        cat.add_column("Category")
        cat.add_column("Count", justify="right")
        for name, count in breakdown.items():
            cat.add_row(name, str(count))
        console.print(cat)

    conf = Table(title="By confidence", header_style="bold yellow")
    conf.add_column("Confidence")
    conf.add_column("Count", justify="right")
    for level in ("high", "medium", "low"):
        conf.add_row(level, str(sum(1 for r in records if r.get("confidence") == level)))
    console.print(conf)

    console.print(f"\n[bold]CSV :[/bold] {csv_path}")
    console.print(f"[bold]JSON:[/bold] {json_path}")


if __name__ == "__main__":
    sys.exit(main())
