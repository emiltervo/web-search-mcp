# web-search-mcp

A lightweight [MCP](https://modelcontextprotocol.io/) server that gives a local LLM (e.g. `llama.cpp`) the ability to search the web and fetch page contents.

Exposes two tools over the **Streamable HTTP** transport:

- `search_web` — DuckDuckGo search, returns ranked snippets
- `fetch_url` — Fetches a URL and extracts readable text

Designed to run locally next to a `llama.cpp` server.

---

## Features

- Non-blocking DuckDuckGo search (runs in a worker thread so it doesn't stall the event loop)
- Automatic retry with exponential backoff when DDG throttles
- Per-tool rate limiting to stay under DDG's radar proactively
- `fetch_url` companion tool for pulling full page text beyond search snippets
- Fast HTML-to-text extraction via [selectolax](https://github.com/rushter/selectolax)
- Streaming fetch with a hard byte cap (won't try to swallow a 500 MB PDF)
- Input validation, content-type filtering, and word-boundary truncation
- CORS configured correctly for MCP clients (exposes `Mcp-Session-Id`)
- Configurable via CLI flags or environment variables

---

## Requirements

- Python 3.10+
- [`uv`](https://docs.astral.sh/uv/) for dependency and environment management
- A running `llama.cpp` server (or any MCP client that speaks Streamable HTTP)

---

## Setup

Clone the repo, then let `uv` create a virtualenv and install everything:

```bash
uv sync
```

That reads `pyproject.toml` / `uv.lock` and sets up `.venv/` with pinned versions.

If you're starting from scratch and don't have a `pyproject.toml` yet:

```bash
uv init
uv add mcp ddgs httpx selectolax uvicorn starlette
```

---

## Quick start

### 1. Run the server

```bash
uv run python server.py
```

You should see:

```
MCP server listening on http://127.0.0.1:8000/mcp
```

`uv run` auto-syncs the environment before launch, so you never have to activate the venv manually.

### 2. Point `llama-server` at it

Start `llama.cpp` with the MCP server registered as a tool endpoint:

```bash
llama-server \
    --model /path/to/model.gguf \
    --mcp http://127.0.0.1:8000/mcp \
    --jinja
```

The model can now call `search_web` and `fetch_url` during generation.

---

## Configuration

All options can be set via CLI flag or environment variable:

| CLI flag        | Env var          | Default       | Description                           |
|-----------------|------------------|---------------|---------------------------------------|
| `--host`        | `MCP_HOST`       | `127.0.0.1`   | Bind address                          |
| `--port`        | `MCP_PORT`       | `8000`        | Bind port                             |
| `--log-level`   | `MCP_LOG_LEVEL`  | `INFO`        | `DEBUG` / `INFO` / `WARNING` / `ERROR`|

Example:

```bash
MCP_LOG_LEVEL=DEBUG uv run python server.py --port 8765
```

Deeper tuning (rate limits, character caps, retry counts) lives in the `Config` dataclass at the top of `server.py` — edit the defaults to suit your setup.

### Optional: run as a script via `uv`

Add this to `pyproject.toml`:

```toml
[project.scripts]
web-search-mcp = "server:main"
```

Then re-sync and launch with:

```bash
uv sync
uv run web-search-mcp --port 8765
```

---

## Tools

### `search_web`

Search the web using DuckDuckGo and return ranked results.

**Arguments**

| Name          | Type  | Default | Description                              |
|---------------|-------|---------|------------------------------------------|
| `query`       | str   | —       | The search query (non-empty)             |
| `max_results` | int   | `5`     | Number of results (clamped to `1..10`)   |

**Returns**

Plain text, formatted as:

```
Search results for: <query>

1. <title>
   URL: <href>
   <snippet>

2. ...
```

### `fetch_url`

Fetch a URL and return its readable text content. Best used as a follow-up when a search snippet looks promising but is too short.

**Arguments**

| Name        | Type  | Default | Description                                        |
|-------------|-------|---------|----------------------------------------------------|
| `url`       | str   | —       | Absolute `http://` or `https://` URL               |
| `max_chars` | int   | `4000`  | Max characters of extracted text (capped at 8000)  |

**Behavior**

- Follows redirects
- Rejects non-textual content types (PDFs, images, etc.)
- Streams the response and stops reading at a 2 MB hard cap
- Strips `<script>`, `<style>`, `<nav>`, `<footer>`, and similar chrome before extracting text

---

## Architecture notes

- **Why `asyncio.to_thread` around DDG?** `ddgs` is a synchronous library. Calling it directly inside an async tool would block the entire Uvicorn worker while the HTTP roundtrip completes, freezing every other tool call in flight.
- **Why a separate `fetch_url` tool?** DDG snippets are often truncated to a sentence or two. Giving the model a second tool to drill into a result dramatically improves answer quality without blowing up the search response size.
- **Why selectolax, not BeautifulSoup?** It's a Rust-backed parser that's roughly 20× faster and plenty good enough for readable-text extraction.
- **Why is `allow_credentials=False`?** Per the CORS spec, `allow_origins=["*"]` combined with `allow_credentials=True` is invalid and browsers reject it. Server-to-server clients like `llama.cpp` don't care, but the spec-correct form makes this usable from browser-based MCP clients too.

---

## Security

The server binds to `127.0.0.1` by default and is intended for local use.

If you plan to expose it beyond localhost, add at minimum:

- An allow-list of fetchable hosts, or a blocklist for RFC1918 / link-local / loopback ranges, to prevent SSRF via `fetch_url`
- Authentication in front of the `/mcp` endpoint (e.g. a reverse proxy with a shared secret)
- A stricter CORS origin list

---

## Troubleshooting

**DDG returns no results or errors repeatedly**
DuckDuckGo rate-limits aggressively. The server retries with exponential backoff, but if you're hammering it from a test loop, give it a minute. You can also bump `search_min_interval_s` in the config.

**`fetch_url` says "unsupported content-type"**
The target URL isn't serving HTML/text/JSON/XML. This is intentional — binary content would just waste the model's context window.

**`llama.cpp` can't see the tools**
Confirm the URL includes the `/mcp` suffix (`http://127.0.0.1:8000/mcp`, not `http://127.0.0.1:8000`). Also check the server logs for the incoming request.

**Port already in use**
Change it via `--port` or `MCP_PORT`.

**`uv sync` is slow on first run**
Normal — it's building the lockfile and downloading wheels. Subsequent syncs are near-instant thanks to uv's cache.

---

## License

MIT.