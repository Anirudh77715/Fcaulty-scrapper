# Faculty Scraper — container image for any Docker-capable host
# (Render, Railway, Fly.io, Hugging Face Spaces). NOT for Netlify (static-only).
#
# Uses the official Playwright Python image, which ships Chromium + all the system
# libraries the headless browser needs — so JS / Cloudflare rendering works in the cloud.
FROM mcr.microsoft.com/playwright/python:v1.47.0-jammy

WORKDIR /app

# Core dependencies (crawl4ai is intentionally omitted to keep the image lean —
# the tool degrades gracefully without it; Playwright covers JS rendering).
RUN pip install --no-cache-dir \
        beautifulsoup4 lxml httpx requests pandas rich pdfplumber "playwright>=1.44"
RUN python -m playwright install chromium

COPY . .

ENV PORT=8080
EXPOSE 8080

# Bind to 0.0.0.0 and the host-provided $PORT.
CMD ["sh", "-c", "python webapp.py --host 0.0.0.0 --port ${PORT:-8080} --no-open"]
