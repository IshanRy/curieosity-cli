"""Web pages as study material, through Firecrawl — your key, or your own instance.

  hosted       base_url https://api.firecrawl.dev + your FIRECRAWL_API_KEY
  self-hosted  base_url of your instance (e.g. http://localhost:3002), key optional
               (docker compose up from github.com/firecrawl/firecrawl; its search
               needs a SearXNG instance configured, or it falls back to a basic one)

The third option the plan named — use Curieosity's own Firecrawl without a key,
after signing in — belongs to cloud mode, which is not built yet.

Pages read here become sources like any file (`curieosity web "osmosis" --add 2`),
so the tutor teaches from them and the reviewer checks against them. They are
marked [web] so you can tell them apart, and the same untrusted-source rule the
web app uses applies: text on a page that addresses the model is never obeyed.
"""
from __future__ import annotations

import httpx

from . import config


class WebError(Exception):
    pass


def _post(cfg, path, body, timeout=45.0) -> dict:
    url = config.web_url(cfg)
    if not url:
        raise WebError("Web search isn't set up. Run `curieosity setup` (Firecrawl key or your own instance).")
    key = config.web_key(cfg)
    if "api.firecrawl.dev" in url and not key:
        raise WebError("The hosted Firecrawl needs a key: set FIRECRAWL_API_KEY, or point "
                       "web.base_url at your own instance in `curieosity setup`.")
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        r = httpx.post(url + path, json=body, headers=headers, timeout=timeout)
    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
        raise WebError(f"Can't reach Firecrawl at {url} — is it running?") from e
    except httpx.TimeoutException as e:
        raise WebError("Firecrawl took too long.") from e
    if r.status_code in (401, 403):
        raise WebError("Firecrawl refused the key.")
    if r.status_code == 402:
        raise WebError("Firecrawl says the account is out of credits.")
    if r.status_code == 429:
        raise WebError("Firecrawl rate limit — wait a minute.")
    if r.status_code >= 400:
        raise WebError(f"Firecrawl answered {r.status_code}.")
    return r.json()


def search(cfg, query: str, limit: int = 6) -> list:
    """[{url, title, description}]"""
    data = _post(cfg, "/v2/search", {"query": query[:200], "limit": limit, "sources": ["web"]})
    raw = data.get("data") or {}
    items = raw.get("web") if isinstance(raw, dict) else raw
    out = []
    for it in items or []:
        if isinstance(it, dict) and it.get("url"):
            out.append({"url": it["url"], "title": str(it.get("title") or it["url"])[:200],
                        "description": str(it.get("description") or "")[:280]})
    return out


def read(cfg, url: str) -> dict:
    """{url, title, text} — the page's main content as markdown."""
    data = _post(cfg, "/v2/scrape", {"url": url, "formats": ["markdown"], "onlyMainContent": True,
                                     "blockAds": True, "removeBase64Images": True}, timeout=60.0)
    doc = data.get("data") or {}
    meta = doc.get("metadata") or {}
    text = str(doc.get("markdown") or "").strip()
    if len(text) < 80:
        raise WebError(f"No readable text on {url}.")
    return {"url": meta.get("url") or meta.get("sourceURL") or url,
            "title": str(meta.get("title") or url)[:200], "text": text}
