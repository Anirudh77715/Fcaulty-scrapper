# Deploying the Faculty Scraper

## ⚠️ Netlify won't work for this app

Netlify hosts **static sites and short serverless functions only**. This tool is a
**Python web service** that:

- runs a long-lived server (`webapp.py`) with background crawl jobs that take minutes,
- launches a **headless Chromium** (Playwright) for JS / Cloudflare sites,
- needs the heavy Python stack (httpx, BeautifulSoup, pandas, Playwright).

None of that fits Netlify: no persistent Python server, function timeouts (~10–26s)
far shorter than a crawl, and no real browser. Putting just `index.html` on Netlify
would give a page whose **Scrape button can't work** (the `/api/*` backend wouldn't exist).

**Deploy it on a container host instead** (it's a one-service Docker app):

## Recommended: a Docker web host

The repo includes a `Dockerfile` (based on the official Playwright image, so Chromium
works in the cloud).

| Host | Free tier | Notes |
|------|-----------|-------|
| **Hugging Face Spaces** (Docker SDK) | ✅ generous RAM | Best free option for the **browser** engine (Playwright needs ~1 GB). |
| **Render** | ✅ 512 MB | Use the included `render.yaml`. Free tier may OOM Chromium — fine for static/HTTP sites; use a paid plan for JS/Cloudflare. |
| **Railway** | trial credit | `railway up` with the Dockerfile. |
| **Fly.io** | small free VMs | `fly launch` (give it ≥1 GB for the browser engine). |

### Render (uses `render.yaml`)
1. Push this repo to GitHub.
2. Render → **New + → Blueprint** → select the repo → deploy.
3. Open the service URL → use the UI (engine **Auto**).

### Hugging Face Spaces (best free for browser engine)
1. Create a **Space** → SDK: **Docker**.
2. Push this repo to the Space (it builds from the `Dockerfile`).
3. The Space serves the UI on its public URL.

## Important caveats for a *public* deployment
- **Resources:** the Playwright engine needs ~1 GB RAM; tiny free tiers can OOM. The
  fast `httpx`/`auto` path is light and works anywhere.
- **Abuse/cost:** a public scraper can be used against any site. Consider adding auth
  or keeping it private. Long crawls consume CPU/bandwidth.
- **Respect target sites' robots.txt / terms** — the tool honours robots.txt by default.

## Run locally (no deploy)
```bash
python webapp.py            # http://127.0.0.1:8000
```
