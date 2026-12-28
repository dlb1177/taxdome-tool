"""`record`: capture the requests the TaxDome web app sends, for building and repairing
commands. CLI only; the MCP server does not offer it.

With no --visit, it opens a visible Chrome window on the tool's own profile (so it uses the
tool's session and bumps nobody) and records while someone does an action by hand on TC1,
until the window is closed or --wait runs out. With --visit, it loads those pages headless,
one after another, and records what they load; that only ever reads.

The HAR file goes to debug/ and is cleaned after 24 hours like the other debug files. Before
it is saved, secrets and sensitive fields are stripped:
- the values of the cookie, set-cookie, authorization, x-csrf-token and x-xsrf-token headers,
  and the parsed cookie lists
- Rails `authenticity_token` values in request bodies
- every sensitive field (sensitive.py) in request and response bodies
Only requests to the portal are recorded, and not its scripts, styles, images or fonts.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time
from urllib.parse import urlsplit

from . import config, sensitive
from .browser import Session
from .errors import BAD_ARGS, ToolError

SECRET_HEADERS = {"cookie", "set-cookie", "authorization", "x-csrf-token", "x-xsrf-token"}
_STATIC = r"\.(?:js|mjs|css|png|jpe?g|gif|svg|webp|ico|woff2?|ttf|otf|map)(?:\?|$)"
_TOKEN_FORM_RE = re.compile(r"(authenticity_token=)[^&]*")
# A visited page counts as loaded once no request has been open for IDLE_SECONDS, but never
# before PAGE_MIN_SECONDS: the app's scripts come from another host, so the portal can go
# quiet for a few seconds before the page asks it for its data.
IDLE_SECONDS = 3
PAGE_MIN_SECONDS = 8
PAGE_MAX_SECONDS = 25


def har_url_filter() -> re.Pattern:
    host = re.escape(urlsplit(config.BASE_URL).netloc)
    # Not Cloudflare's own /cdn-cgi/ calls either: their paths carry challenge tokens.
    return re.compile(rf"^https://{host}/(?!cdn-cgi/)(?!.*{_STATIC})")


def _strip_token(o):
    if isinstance(o, dict):
        return {k: (sensitive.REMOVED if k == "authenticity_token" else _strip_token(v)) for k, v in o.items()}
    if isinstance(o, list):
        return [_strip_token(v) for v in o]
    return o


def _clean_body(text: str | None) -> str | None:
    if not text:
        return text
    try:
        return json.dumps(sensitive.redact(_strip_token(json.loads(text))), ensure_ascii=False)
    except (ValueError, TypeError):
        return sensitive.scrub_text(_TOKEN_FORM_RE.sub(r"\1" + sensitive.REMOVED, text))


def sanitize_har(har: dict) -> dict:
    """Strip secrets and sensitive fields from a HAR (in place) and return it."""
    for e in har.get("log", {}).get("entries", []):
        for part in (e.get("request", {}), e.get("response", {})):
            for h in part.get("headers", []):
                if h.get("name", "").lower() in SECRET_HEADERS:
                    h["value"] = sensitive.REMOVED
            part["cookies"] = []
        post = e.get("request", {}).get("postData")
        if post:
            post["text"] = _clean_body(post.get("text"))
            for p in post.get("params") or []:
                if p.get("name") == "authenticity_token" or sensitive.is_sensitive(p.get("name")):
                    p["value"] = sensitive.REMOVED
        content = e.get("response", {}).get("content") or {}
        if content.get("text"):
            text = content["text"]
            if content.get("encoding") == "base64":
                try:
                    text = base64.b64decode(text).decode("utf-8")
                    content.pop("encoding")
                except (ValueError, UnicodeDecodeError):
                    content["text"] = sensitive.REMOVED  # binary (a PDF, a file): not needed
                    content.pop("encoding")
                    continue
            content["text"] = _clean_body(text)
    return har


def summarize(har: dict) -> dict:
    """Each distinct request once (method, path without query, status, count), and every
    request that isn't a GET in the order it was sent."""
    seen: dict[tuple, dict] = {}
    writes = []
    for e in har.get("log", {}).get("entries", []):
        req, res = e.get("request", {}), e.get("response", {})
        parts = urlsplit(req.get("url", ""))
        method = req.get("method")
        key = (method, parts.path)
        if key not in seen:
            seen[key] = {"method": method, "path": parts.path, "status": res.get("status"), "count": 0}
        seen[key]["count"] += 1
        if method != "GET":
            writes.append({"method": method, "path": parts.path, "query": parts.query or None,
                           "status": res.get("status")})
    return {"requests": list(seen.values()), "writes": writes}


async def _wait_idle(page, inflight: set, max_seconds: float = PAGE_MAX_SECONDS) -> None:
    start = time.time()
    deadline = start + max_seconds
    quiet_since = None
    while time.time() < deadline:
        if inflight:
            quiet_since = None
        else:
            quiet_since = quiet_since or time.time()
            if time.time() - quiet_since >= IDLE_SECONDS and time.time() - start >= PAGE_MIN_SECONDS:
                return
        await asyncio.sleep(0.25)


async def _page_facts(page) -> dict:
    """Where the page keeps its CSRF token. Names and presence only, never values."""
    try:
        meta = await page.evaluate("() => !!document.querySelector('meta[name=\"csrf-token\"]')")
    except Exception:  # noqa: BLE001
        meta = None
    try:
        cookies = sorted({c["name"] for c in await page.context.cookies(config.BASE_URL)})
    except Exception:  # noqa: BLE001
        cookies = []
    return {"csrf_meta_tag": meta, "cookie_names": cookies}


def _url(path: str) -> str:
    if path.startswith("http"):
        if not path.startswith(config.BASE_URL):
            raise ToolError(BAD_ARGS, f"only pages on {config.BASE_URL} can be recorded")
        return path
    return config.BASE_URL + "/" + path.lstrip("/")


async def run_record(start: str = "/app", visits: list[str] | None = None, wait_seconds: int = 900) -> dict:
    config.ensure_dirs()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    raw = config.DEBUG_DIR / f"{stamp}-record.raw.har"
    final = config.DEBUG_DIR / f"{stamp}-record.har"
    pages = [_url(v) for v in visits] if visits else [_url(start)]
    facts: dict = {}
    try:
        async with Session(headless=bool(visits), downloads=False, har_path=raw, har_url_filter=har_url_filter()) as s:
            inflight: set = set()
            s.context.on("request", lambda r: inflight.add(r))
            s.context.on("requestfinished", lambda r: inflight.discard(r))
            s.context.on("requestfailed", lambda r: inflight.discard(r))
            for url in pages:
                await s.goto(url)
                await _wait_idle(s.page, inflight)
            facts = await _page_facts(s.page)
            if not visits:
                # A person is using the window: record until they close it.
                deadline = time.time() + wait_seconds
                while time.time() < deadline and s.context.pages:
                    await asyncio.sleep(1)
        # Leaving the Session closes the browser, which is when Playwright writes the HAR.
        if not raw.exists():
            raise ToolError("nothing_recorded", "no HAR was written (was Chrome quit instead of the window closed?)")
        har = sanitize_har(json.loads(raw.read_text()))
        final.write_text(json.dumps(har, ensure_ascii=False, indent=1))
        os.chmod(final, 0o600)
    finally:
        raw.unlink(missing_ok=True)
    return {"ok": True, "har": str(final), "entries": len(har["log"]["entries"]), **facts, **summarize(har)}
