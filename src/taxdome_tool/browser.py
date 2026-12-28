"""The tool's own headless Chrome, on its own persistent profile. One at a time (file lock).

Traps worth knowing:
- networkidle never fires on TaxDome: wait on domcontentloaded plus real selectors.
- A documents page that looks empty may not have hydrated yet: callers retry once.
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
import time
from urllib.parse import urlparse

from . import config
from .errors import BUSY, SIGNED_OUT, TIMEOUT, ToolError

log = logging.getLogger("taxdome_tool")

LOGIN_MARKERS = ("/login", "/sign_in", "/signin", "/users/sign", "accounts.google.com", "/auth/")


def is_login_url(url: str) -> bool:
    u = (url or "").lower()
    if "accounts.google.com" in u:
        return True
    path = urlparse(u).path
    return any(m in path for m in LOGIN_MARKERS)


def chrome_user_agent() -> str:
    """The UA the installed Chrome sends in a normal window (major version only, like Chrome)."""
    import re
    import subprocess

    try:
        out = subprocess.run([config.CHROME_PATH, "--version"], capture_output=True, text=True, timeout=10).stdout
        major = re.search(r"(\d+)\.", out).group(1)
    except Exception:  # noqa: BLE001
        major = "158"
    return (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
    )


@contextlib.contextmanager
def profile_lock(wait_seconds: float = config.LOCK_WAIT_SECONDS):
    config.ensure_dirs()
    fh = open(config.LOCK_FILE, "a+")
    deadline = time.time() + wait_seconds
    while True:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.time() > deadline:
                fh.close()
                raise ToolError(BUSY, "another taxdome command is using the browser; try again shortly")
            time.sleep(1)
    try:
        yield
    finally:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()


class Session:
    """Async context manager: `async with Session() as s: page = s.page`."""

    def __init__(self, headless: bool | None = None, downloads: bool = True, har_path=None, har_url_filter=None):
        self.headless = config.HEADLESS if headless is None else headless
        self.downloads = downloads
        self.har_path = har_path  # record: write every matching request to this HAR file
        self.har_url_filter = har_url_filter
        self._lock = None
        self._pw = None
        self.context = None
        self.page = None

    async def __aenter__(self):
        from playwright.async_api import async_playwright

        config.require_portal()
        self._lock = profile_lock()
        self._lock.__enter__()
        try:
            self._pw = await async_playwright().start()
            extra = {}
            if self.har_path:
                extra = {
                    "record_har_path": str(self.har_path),
                    "record_har_content": "embed",
                    "record_har_mode": "full",
                    "record_har_url_filter": self.har_url_filter,
                }
            if self.har_path and not self.headless:
                extra["no_viewport"] = True  # a window a person uses: let it size itself
            else:
                extra["viewport"] = {"width": 1440, "height": 2400}
            try:
                self.context = await self._pw.chromium.launch_persistent_context(
                    str(config.PROFILE_DIR),
                    executable_path=config.CHROME_PATH,
                    headless=self.headless,
                    accept_downloads=self.downloads,
                    # Same UA as the visible login window, so the session isn't tied to a
                    # different browser signature.
                    user_agent=chrome_user_agent(),
                    args=[
                        "--no-first-run",
                        "--no-default-browser-check",
                        f"--profile-directory={config.chrome_profile_name()}",
                    ],
                    **{k: v for k, v in extra.items() if v is not None},
                )
            except Exception as e:  # noqa: BLE001
                msg = str(e)
                if "ProcessSingleton" in msg or "profile" in msg.lower() and "in use" in msg.lower():
                    raise ToolError(
                        BUSY,
                        "the tool's Chrome profile is open in another window (a `login` window?). Close it and retry.",
                    ) from None
                raise
            self.context.set_default_timeout(config.NAV_TIMEOUT_MS)
            self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()
            return self
        except BaseException:
            await self._close()
            raise

    async def __aexit__(self, *exc):
        await self._close()

    async def _close(self):
        try:
            if self.context is not None:
                await self.context.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            if self._pw is not None:
                await self._pw.stop()
        except Exception:  # noqa: BLE001
            pass
        if self._lock is not None:
            self._lock.__exit__(None, None, None)
            self._lock = None

    # ── navigation ─────────────────────────────────────────────────────────

    async def goto(self, url: str) -> None:
        """Navigate and fail fast with signed_out if TaxDome bounces to its login page."""
        try:
            await self.page.goto(url, wait_until="domcontentloaded", timeout=config.NAV_TIMEOUT_MS)
        except Exception as e:  # noqa: BLE001
            if is_login_url(self.page.url):
                raise ToolError(SIGNED_OUT, "TaxDome session has expired; run `taxdome login`") from None
            raise ToolError(TIMEOUT, f"could not load {url}: {str(e).splitlines()[0]}") from None
        # The SPA can redirect to /login a moment after the shell loads.
        await self.page.wait_for_timeout(800)
        self.check_signed_in()

    def check_signed_in(self) -> None:
        if is_login_url(self.page.url):
            raise ToolError(SIGNED_OUT, "TaxDome session has expired; run `taxdome login`")

    async def wait_for_any(self, selectors: list[str], timeout_ms: int) -> str | None:
        """Wait until one of the selectors is present, watching for a login redirect meanwhile."""
        deadline = time.time() + timeout_ms / 1000
        while time.time() < deadline:
            self.check_signed_in()
            for sel in selectors:
                try:
                    if await self.page.locator(sel).count() > 0:
                        return sel
                except Exception:  # noqa: BLE001  (page navigating)
                    pass
            await self.page.wait_for_timeout(250)
        self.check_signed_in()
        return None

    async def save_debug(self, tag: str) -> str | None:
        """Screenshot + HTML for selector repair. Kept under HOME/debug, cleaned with scratch."""
        try:
            config.ensure_dirs()
            stem = config.DEBUG_DIR / f"{time.strftime('%Y%m%d-%H%M%S')}-{tag}"
            await self.page.screenshot(path=f"{stem}.png", full_page=True)
            (stem.with_suffix(".html")).write_text(await self.page.content())
            return str(stem) + ".png"
        except Exception:  # noqa: BLE001
            return None
