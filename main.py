"""
MCP Web Search Server for llama.cpp

Provides two tools over Streamable HTTP:
  - search_web: DuckDuckGo search with snippet results
  - fetch_url:  Fetch and extract readable text from a URL

Designed to be called from a llama.cpp server via the MCP streamable_http transport.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Any

import httpx
from ddgs import DDGS
from mcp.server.fastmcp import Context, FastMCP
from selectolax.parser import HTMLParser

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Config:
    host: str = "127.0.0.1"
    port: int = 8000
    # Search limits
    max_results_cap: int = 10
    default_max_results: int = 5
    snippet_char_limit: int = 400
    # Fetch limits
    fetch_timeout_s: float = 10.0
    fetch_char_limit: int = 8_000
    fetch_max_bytes: int = 2_000_000  # 2 MB hard cap
    # Rate limiting (token bucket, per-tool)
    search_min_interval_s: float = 1.0  # DDG is aggressive about throttling
    fetch_min_interval_s: float = 0.25
    # Retry
    search_retries: int = 3
    search_backoff_base_s: float = 1.5


def load_config() -> Config:
    """Allow overrides via env vars or CLI."""
    parser = argparse.ArgumentParser(description="MCP Web Search Server")
    parser.add_argument("--host", default=os.getenv("MCP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("MCP_PORT", "8000")))
    parser.add_argument(
        "--log-level",
        default=os.getenv("MCP_LOG_LEVEL", "INFO"),
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=args.log_level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    return Config(host=args.host, port=args.port)


log = logging.getLogger("web-search-mcp")


# ---------------------------------------------------------------------------
# Rate limiter (simple async min-interval gate, per key)
# ---------------------------------------------------------------------------

class MinIntervalLimiter:
    """Ensures at least `min_interval` seconds pass between calls per key."""

    def __init__(self, min_interval: float) -> None:
        self._min = min_interval
        self._last: dict[str, float] = {}
        self._lock = asyncio.Lock()

    async def wait(self, key: str = "default") -> None:
        async with self._lock:
            now = time.monotonic()
            last = self._last.get(key, 0.0)
            delay = self._min - (now - last)
            if delay > 0:
                await asyncio.sleep(delay)
            self._last[key] = time.monotonic()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_WS_RE = re.compile(r"\s+")


def _truncate(text: str, limit: int) -> str:
    text = _WS_RE.sub(" ", text).strip()
    if len(text) <= limit:
        return text
    # Try to cut at a word boundary
    cut = text.rfind(" ", 0, limit)
    if cut < limit // 2:
        cut = limit
    return text[:cut].rstrip() + "…"


def _extract_readable_text(html: str) -> str:
    """Strip script/style/nav and extract visible text with selectolax (fast)."""
    tree = HTMLParser(html)
    for tag in ("script", "style", "noscript", "svg", "nav", "footer", "header", "form"):
        for node in tree.css(tag):
            node.decompose()
    body = tree.body or tree.root
    if body is None:
        return ""
    return body.text(separator=" ", strip=True)


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------

CFG = load_config()
server = FastMCP("web-search-mcp")

_search_limiter = MinIntervalLimiter(CFG.search_min_interval_s)
_fetch_limiter = MinIntervalLimiter(CFG.fetch_min_interval_s)

# One shared httpx client, created lazily
_http_client: httpx.AsyncClient | None = None


def _get_http() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None:
        _http_client = httpx.AsyncClient(
            timeout=CFG.fetch_timeout_s,
            follow_redirects=True,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (compatible; web-search-mcp/1.0; "
                    "+https://github.com/) "
                ),
                "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
                "Accept-Language": "en,sv;q=0.8",
            },
        )
    return _http_client


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

@server.tool()
async def search_web(
    query: str,
    max_results: int = CFG.default_max_results,
    ctx: Context | None = None,
) -> str:
    """
    Search the web using DuckDuckGo and return ranked results.

    Args:
        query: The search query. Must be non-empty.
        max_results: How many results to return (1..10).
    """
    query = (query or "").strip()
    if not query:
        return "Error: query must be a non-empty string."

    max_results = max(1, min(int(max_results), CFG.max_results_cap))

    await _search_limiter.wait("ddg")

    # DDGS is synchronous — run it in a worker thread so we don't block the loop.
    def _do_search() -> list[dict[str, Any]]:
        # `with` ensures the underlying session is cleaned up.
        with DDGS() as ddgs:
            return list(ddgs.text(query, max_results=max_results))

    last_err: Exception | None = None
    for attempt in range(1, CFG.search_retries + 1):
        try:
            if ctx is not None:
                await ctx.info(f"search_web: '{query}' (attempt {attempt})")
            results = await asyncio.to_thread(_do_search)
            break
        except Exception as e:  # noqa: BLE001 - DDGS raises a variety of types
            last_err = e
            log.warning("DDG search failed (attempt %d/%d): %s",
                        attempt, CFG.search_retries, e)
            if attempt < CFG.search_retries:
                await asyncio.sleep(CFG.search_backoff_base_s * (2 ** (attempt - 1)))
    else:
        return f"Error performing search after {CFG.search_retries} attempts: {last_err}"

    if not results:
        return f"No results found for: {query}"

    lines: list[str] = [f"Search results for: {query}\n"]
    for i, r in enumerate(results, 1):
        title = _truncate(r.get("title") or "(no title)", 200)
        href = r.get("href") or r.get("url") or "(no url)"
        body = _truncate(r.get("body") or "", CFG.snippet_char_limit)
        lines.append(f"{i}. {title}\n   URL: {href}\n   {body}")
    return "\n\n".join(lines)


@server.tool()
async def fetch_url(
    url: str,
    max_chars: int = 4000,
    ctx: Context | None = None,
) -> str:
    """
    Fetch a URL and return the readable text content.

    Useful as a follow-up to search_web when you need the full content
    of a promising result, not just its snippet.

    Args:
        url: Absolute http(s) URL to fetch.
        max_chars: Maximum characters of extracted text to return (capped server-side).
    """
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        return "Error: url must start with http:// or https://"

    max_chars = max(200, min(int(max_chars), CFG.fetch_char_limit))

    await _fetch_limiter.wait(url)

    try:
        if ctx is not None:
            await ctx.info(f"fetch_url: {url}")
        client = _get_http()
        async with client.stream("GET", url) as resp:
            resp.raise_for_status()
            ctype = resp.headers.get("content-type", "")
            # Bail early on non-textual content — don't waste bandwidth on PDFs, etc.
            if not any(t in ctype for t in ("text/", "xml", "json")):
                return f"Error: unsupported content-type '{ctype}' for {url}"

            buf = bytearray()
            async for chunk in resp.aiter_bytes():
                buf.extend(chunk)
                if len(buf) > CFG.fetch_max_bytes:
                    break
            body = bytes(buf).decode(
                resp.encoding or "utf-8", errors="replace"
            )
    except httpx.HTTPStatusError as e:
        return f"Error: HTTP {e.response.status_code} for {url}"
    except httpx.HTTPError as e:
        return f"Error fetching {url}: {e}"

    if "html" in ctype:
        text = _extract_readable_text(body)
    else:
        text = body

    text = _truncate(text, max_chars)
    if not text:
        return f"Fetched {url} but no readable text was extracted."
    return f"Content from {url}:\n\n{text}"


# ---------------------------------------------------------------------------
# Server setup
# ---------------------------------------------------------------------------

def main() -> None:
    import uvicorn
    from starlette.middleware.cors import CORSMiddleware

    app = server.streamable_http_app()

    # NB: with credentials + wildcard origin, browsers reject the request.
    # llama.cpp server-to-server doesn't care, but this is the spec-correct form.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
        expose_headers=["Mcp-Session-Id"],
    )

    log.info("MCP server listening on http://%s:%d/mcp", CFG.host, CFG.port)
    uvicorn.run(app, host=CFG.host, port=CFG.port, log_level="info")


if __name__ == "__main__":
    main()