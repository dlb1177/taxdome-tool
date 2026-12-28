"""Paths, URLs and timeouts. Everything the tool writes lives under HOME, outside the repo."""

from __future__ import annotations

import os
from pathlib import Path

from .errors import NOT_CONFIGURED, ToolError

HOME = Path(
    os.environ.get(
        "TAXDOME_TOOL_HOME",
        Path.home() / "Library" / "Application Support" / "taxdome-tool",
    )
)

PORTAL_FILE = HOME / "portal_url"          # one line: the firm's TaxDome portal address
INSTRUCTIONS_FILE = HOME / "instructions.md"  # optional: firm-specific notes added to the MCP instructions


def _portal_url() -> str:
    """The firm's portal: TAXDOME_BASE, else the first line of PORTAL_FILE, else "" (not set)."""
    url = os.environ.get("TAXDOME_BASE", "")
    if not url.strip():
        try:
            url = (PORTAL_FILE.read_text().strip().splitlines() or [""])[0]
        except OSError:
            url = ""
    return url.strip().rstrip("/")


BASE_URL = _portal_url()


def require_portal() -> None:
    """Stop before opening a browser when the portal address is missing or isn't https."""
    if not BASE_URL.startswith("https://"):
        raise ToolError(
            NOT_CONFIGURED,
            f"Set your firm's TaxDome portal address: put it (https://...) in {PORTAL_FILE} or in TAXDOME_BASE.",
        )


PROFILE_DIR = HOME / "profile"      # the tool's own Chrome profile (TaxDome sign-in lives here)
# Downloads; auto-cleaned after SCRATCH_MAX_AGE_HOURS. TAXDOME_SCRATCH moves them to a plain
# folder (e.g. ~/taxdome-downloads) that a linked chat can be given access to. Cleanup only
# ever removes the job folders the tool made there, so the folder may hold other files.
SCRATCH_DIR = (
    Path(os.environ["TAXDOME_SCRATCH"]).expanduser()
    if os.environ.get("TAXDOME_SCRATCH")
    else HOME / "scratch"
)
LOG_DIR = HOME / "logs"             # file names and counts only, never contents
DEBUG_DIR = HOME / "debug"          # screenshots/HTML saved when a selector breaks
LOCK_FILE = HOME / "browser.lock"   # one browser at a time per profile

CHROME_PATH = os.environ.get(
    "TAXDOME_CHROME", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
)

SCRATCH_MAX_AGE_HOURS = float(os.environ.get("TAXDOME_SCRATCH_MAX_AGE_HOURS", "24"))

# Timeouts (milliseconds unless noted)
NAV_TIMEOUT_MS = int(os.environ.get("TAXDOME_NAV_TIMEOUT_MS", "30000"))
ROWS_TIMEOUT_MS = int(os.environ.get("TAXDOME_ROWS_TIMEOUT_MS", "20000"))
EXPAND_TIMEOUT_MS = 12000
DOWNLOAD_TIMEOUT_MS = int(os.environ.get("TAXDOME_DOWNLOAD_TIMEOUT_MS", str(600_000)))
UPLOAD_CONFIRM_TIMEOUT_MS = 300_000
LOCK_WAIT_SECONDS = 90
LOGIN_WAIT_SECONDS = int(os.environ.get("TAXDOME_LOGIN_WAIT_SECONDS", "600"))

HEADLESS = os.environ.get("TAXDOME_HEADED", "") == ""


def chrome_profile_name() -> str:
    """The Chrome profile inside PROFILE_DIR that holds the sign-in.

    Signing in to a Google Workspace account in the login window can make Chrome move the
    session into a new managed profile ("Profile 1"). Follow whatever Chrome last used."""
    import json

    override = os.environ.get("TAXDOME_CHROME_PROFILE")
    if override:
        return override
    try:
        state = json.loads((PROFILE_DIR / "Local State").read_text())
        name = state.get("profile", {}).get("last_used")
        if name and (PROFILE_DIR / name).is_dir():
            return name
    except (OSError, ValueError):
        pass
    return "Default"


def client_url(code: str, tab: str = "documents") -> str:
    return f"{BASE_URL}/app/clients/{code}/{tab}"


def ensure_dirs() -> None:
    made_scratch = not SCRATCH_DIR.exists()
    for d in (HOME, PROFILE_DIR, SCRATCH_DIR, LOG_DIR, DEBUG_DIR):
        d.mkdir(parents=True, exist_ok=True)
    # Private to this user. A TAXDOME_SCRATCH folder is only tightened when the tool creates
    # it, so a folder that already existed keeps the permissions it had.
    for d in (HOME, SCRATCH_DIR) if made_scratch else (HOME,):
        try:
            os.chmod(d, 0o700)
        except OSError:
            pass
