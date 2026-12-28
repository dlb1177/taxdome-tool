"""`login`: open a normal, visible Chrome window on the tool's profile and wait for the user to
sign in themselves with "Log in with Google".

The window is plain Chrome, not driven by Playwright, so Google sees an ordinary browser.
The tool never types a password, never touches a two-factor code and never clicks a consent
screen. It only watches the open tab's address (via Chrome's local DevTools HTTP list, which
does not attach to the page) until it is inside the portal's /app.

Both this window and the headless runs use --use-mock-keychain / --password-store=basic, so
cookies written here can be read by the headless Chrome later.
"""

from __future__ import annotations

import asyncio
import json
import socket
import subprocess
import time
import urllib.request

from . import config
from .browser import is_login_url, profile_lock
from .errors import TIMEOUT, ToolError


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _tab_urls(port: int) -> list[str]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=2) as r:
            return [t.get("url", "") for t in json.load(r) if t.get("type") == "page"]
    except Exception:  # noqa: BLE001
        return []


def _signed_in_url(url: str) -> bool:
    return url.startswith(config.BASE_URL + "/app") and not is_login_url(url)


async def run_login(wait_seconds: int = config.LOGIN_WAIT_SECONDS) -> dict:
    config.require_portal()
    config.ensure_dirs()
    with profile_lock(wait_seconds=10):
        port = _free_port()
        proc = subprocess.Popen(
            [
                config.CHROME_PATH,
                f"--user-data-dir={config.PROFILE_DIR}",
                f"--remote-debugging-port={port}",
                "--remote-allow-origins=http://127.0.0.1",
                "--use-mock-keychain",
                "--password-store=basic",
                "--no-first-run",
                "--no-default-browser-check",
                f"--profile-directory={config.chrome_profile_name()}",
                "--new-window",
                f"{config.BASE_URL}/app",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + wait_seconds
        signed_in_since = None
        try:
            while time.time() < deadline:
                if proc.poll() is not None:
                    break  # window closed by hand
                urls = _tab_urls(port)
                if any(_signed_in_url(u) for u in urls):
                    signed_in_since = signed_in_since or time.time()
                    # Give the portal a few seconds to set its cookies before closing.
                    if time.time() - signed_in_since > 5:
                        break
                else:
                    signed_in_since = None
                await asyncio.sleep(1)
        finally:
            await _close_chrome(proc, port)

    if signed_in_since is None:
        raise ToolError(
            TIMEOUT,
            "the login window closed or timed out before the portal loaded; run `taxdome login` again",
        )
    return {"ok": True, "signed_in": True, "message": "Signed in. The login window has been closed."}


async def _cdp_browser_close(port: int) -> None:
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", timeout=10000)
        cdp = await browser.new_browser_cdp_session()
        try:
            await cdp.send("Browser.close")
        except Exception:  # noqa: BLE001  (connection drops as Chrome exits)
            pass


async def _close_chrome(proc: subprocess.Popen, port: int) -> None:
    """Quit Chrome cleanly so it writes its cookies to disk.

    Chrome only flushes cookies every ~30 s; a plain kill loses a fresh sign-in. The DevTools
    `Browser.close` command runs Chrome's normal shutdown, which flushes them. This attaches
    only after sign-in is finished. SIGTERM, then SIGKILL, are fallbacks."""
    if proc.poll() is not None:
        return
    try:
        await _cdp_browser_close(port)
        for _ in range(40):
            if proc.poll() is not None:
                return
            await asyncio.sleep(0.5)
    except Exception:  # noqa: BLE001
        pass
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
