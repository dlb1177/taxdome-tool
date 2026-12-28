"""Upload files into a nested TaxDome folder through the portal's own upload dialog.

An upload is a write the client may see. "Notify client" is forced off unless notify=True,
and the setting is read back before Upload is clicked. Each file goes through its own dialog
cycle (batches used to drop files). Success is confirmed by reading the target folder through
TaxDome's data, not by the dialog's text (long file names broke that check before).

Dialog structure (December 2026), all stable data-test names:
  input[name="upload-file"]                      hidden file input on the documents page
  [data-test="choose-directory-sidebar"]         step 1: pick a folder
    [data-test="BaseTable-Row-Section"]           one folder row; deeper rows sit further right
    [data-test="DirectoriesTable-FolderChevron-Icon"]  expands a folder in place
    [data-test="DirectoriesTable-FolderName-Button"]   selects it; shows "Selected" when chosen
    button "Next"
  [data-test="UploadSettingsSidebar-Container"]  step 2: settings
    input[name="notify-client"]                   toggle; absent for folders the client can't see
    button "Upload"
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

from . import config, parsing, portal
from .browser import Session
from .errors import BAD_ARGS, NOT_FOUND, SELECTOR_BROKEN, TIMEOUT, ToolError

log = logging.getLogger("taxdome_tool")

FILE_INPUT = 'input[name="upload-file"]'
DOC_ROW = '[data-test="BaseTable-Row-Section"]'
PICKER = '[data-test="choose-directory-sidebar"]'
ROW = '[data-test="BaseTable-Row-Section"]'
CHEVRON = '[data-test="DirectoriesTable-FolderChevron-Icon"]'
NAME_BTN = '[data-test="DirectoriesTable-FolderName-Button"]'
SETTINGS = '[data-test="UploadSettingsSidebar-Container"]'
NOTIFY = 'input[name="notify-client"]'

ROWS_JS = """(args) => {
  const box = document.querySelector(args.picker);
  if (!box) return null;
  return [...box.querySelectorAll(args.row)].map(r => {
    const b = r.querySelector(args.name);
    return {text: b ? b.innerText : '', left: b ? b.getBoundingClientRect().left : 0};
  });
}"""


async def _picker_rows(s: Session) -> list[dict]:
    raw = await s.page.evaluate(ROWS_JS, {"picker": PICKER, "row": ROW, "name": NAME_BTN})
    if raw is None:
        raise ToolError(SELECTOR_BROKEN, "the upload dialog's folder list disappeared")
    rows = []
    for r in raw:
        name, selected = parsing.dialog_row_name(r["text"])
        rows.append({"name": name, "left": r["left"], "selected": selected})
    return rows


def _row(s: Session, idx: int):
    return s.page.locator(PICKER).locator(ROW).nth(idx)


async def _wait_rows(s: Session, predicate, timeout_ms: int = 15000) -> list[dict]:
    deadline = time.time() + timeout_ms / 1000
    rows = await _picker_rows(s)
    while not predicate(rows):
        if time.time() > deadline:
            return rows
        await s.page.wait_for_timeout(250)
        rows = await _picker_rows(s)
    return rows


async def _pick_folder(s: Session, segments: list[str]) -> None:
    """Expand down the path one level at a time and select the last folder."""
    rows = await _wait_rows(s, lambda r: len(r) > 0)
    parent: int | None = None
    for depth, seg in enumerate(segments):
        idx = parsing.dialog_child_index(rows, parent, seg)
        if idx is None and parent is not None:
            # Parent not expanded yet (or another branch collapsed it). Expand and wait.
            await _row(s, parent).locator(CHEVRON).click()
            p = parent
            rows = await _wait_rows(s, lambda r: parsing.dialog_child_index(r, p, seg) is not None)
            idx = parsing.dialog_child_index(rows, parent, seg)
        if idx is None:
            await s.save_debug("upload-folder-missing")
            raise ToolError(
                SELECTOR_BROKEN,
                f"folder '{seg}' exists in TaxDome but did not appear in the upload dialog",
                path_so_far="/".join(segments[:depth]),
            )
        parent = idx

    await _row(s, parent).locator(NAME_BTN).click()
    target = parent
    rows = await _wait_rows(s, lambda r: target < len(r) and r[target]["selected"], 8000)
    selected = [i for i, r in enumerate(rows) if r["selected"]]
    if selected != [target]:
        await s.save_debug("upload-select")
        raise ToolError(
            SELECTOR_BROKEN,
            f"could not confirm that '{segments[-1]}' is the selected folder",
            selected=[rows[i]["name"] for i in selected],
        )


async def _set_notify(s: Session, notify: bool) -> str:
    """Returns 'off', 'on', or 'not_offered' (folders the client can't see have no toggle)."""
    box = s.page.locator(SETTINGS)
    toggle = box.locator(NOTIFY)
    if await toggle.count() == 0:
        if notify:
            raise ToolError(BAD_ARGS, "TaxDome offers no client notification for this folder (the client can't see it)")
        return "not_offered"
    if await toggle.is_checked() != notify:
        try:
            await toggle.set_checked(notify, force=True)
        except Exception:  # noqa: BLE001
            # The input is visually hidden; its label is the real click target.
            await box.get_by_text("Notify client", exact=True).click()
        await s.page.wait_for_timeout(300)
    if await toggle.is_checked() != notify:
        await s.save_debug("upload-notify")
        raise ToolError(SELECTOR_BROKEN, f"could not set 'Notify client' to {'on' if notify else 'off'}; nothing uploaded")
    return "on" if notify else "off"


async def _cancel_dialog(s: Session) -> None:
    for sel in ('[data-test="SidebarFooter-FooterCancel-Button"]', '[data-test="SidebarHeader-HeaderClose-Button"]'):
        try:
            btns = s.page.locator(sel)
            for i in range(await btns.count() - 1, -1, -1):
                if await btns.nth(i).is_visible():
                    await btns.nth(i).click(timeout=3000)
                    await s.page.wait_for_timeout(500)
        except Exception:  # noqa: BLE001
            pass
    await s.page.keyboard.press("Escape")


async def _docs_now(s: Session, client: dict, dir_id: int) -> list[dict]:
    return await portal._docs_in(s, client["id"], dir_id)


async def _one_file(s: Session, client: dict, target: dict, segments: list[str], path: Path,
                    notify: bool, dry_run: bool) -> dict:
    before = {d["id"] for d in await _docs_now(s, client, target["id"])}
    same_name_before = [d for d in await _docs_now(s, client, target["id"])
                        if parsing.normalize(d.get("name")) == parsing.normalize(path.name)]

    await s.goto(config.client_url(client["code"]))
    if await s.wait_for_any([DOC_ROW], config.ROWS_TIMEOUT_MS) is None:
        raise ToolError(TIMEOUT, "the documents page did not finish loading")
    if await s.wait_for_any([FILE_INPUT], 20000) is None:
        raise ToolError(SELECTOR_BROKEN, "the upload button's file input is missing from the documents page")
    await s.page.locator(FILE_INPUT).first.set_input_files(str(path))
    if await s.wait_for_any([PICKER], 90000) is None:
        await s.save_debug("upload-dialog")
        raise ToolError(TIMEOUT, "the upload dialog did not open within 90 s")

    await _pick_folder(s, segments)
    nxt = s.page.locator(PICKER).get_by_role("button", name="Next", exact=True)
    await nxt.click()
    if await s.wait_for_any([SETTINGS], 20000) is None:
        await s.save_debug("upload-settings")
        raise ToolError(SELECTOR_BROKEN, "the upload settings step did not appear after Next")
    notify_state = await _set_notify(s, notify)

    result = {"file": path.name, "size": path.stat().st_size, "notify_client": notify_state}
    if same_name_before:
        result["note"] = "a document with this name was already in the folder; TaxDome keeps both"
    if dry_run:
        await _cancel_dialog(s)
        return {**result, "uploaded": False, "dry_run": True}

    upload_btn = s.page.locator(SETTINGS).get_by_role("button", name="Upload", exact=True)
    await upload_btn.click()

    # Keep the page open until TaxDome lists the new document; closing it kills the upload.
    deadline = time.time() + config.UPLOAD_CONFIRM_TIMEOUT_MS / 1000
    want = parsing.normalize(path.name)
    while time.time() < deadline:
        await s.page.wait_for_timeout(2000)
        docs = await _docs_now(s, client, target["id"])
        new = [d for d in docs if d["id"] not in before]
        match = [d for d in new if parsing.normalize(d.get("name")) == want] or (new if len(new) == 1 else [])
        if match:
            d = match[0]
            size_ok = d.get("file_size") in (None, result["size"])
            out = {**result, "uploaded": True, "verified": size_ok, "taxdome_name": d.get("name"),
                   "document_id": d.get("id"), "taxdome_size": d.get("file_size"),
                   # TaxDome's own record: "quiet" = no client notification, "sent" = notified.
                   "taxdome_notification": d.get("notification_state")}
            if result.get("notify_client") == "off" and d.get("notification_state") not in (None, "quiet"):
                out["warning"] = f"notify was off but TaxDome reports notification_state={d.get('notification_state')!r}"
            return out
    await s.save_debug("upload-confirm")
    return {**result, "uploaded": False, "error": "not_confirmed",
            "message": "TaxDome did not list the file within 300 s; check the folder before retrying"}


async def upload(s: Session, client_ref: str, folder: str, files: list[str],
                 notify: bool = False, dry_run: bool = False) -> dict:
    paths = []
    for f in files:
        p = Path(f).expanduser().resolve()
        if not p.is_file():
            raise ToolError(BAD_ARGS, f"not a file: {f}")
        paths.append(p)
    if not paths:
        raise ToolError(BAD_ARGS, "no files given")
    if not parsing.split_folder_path(folder):
        raise ToolError(BAD_ARGS, "--folder is required, e.g. \"Private/3. Tax/2025/1. PBC\"")

    client = await portal.get_client(s, client_ref)
    nodes = await portal.load_tree(s, client, include_documents=False)
    try:
        target = parsing.resolve_path(nodes, folder)
    except KeyError as e:
        raise ToolError(NOT_FOUND, str(e).strip("'\""), client=client["code"]) from None
    segments = target["path"].split("/")  # TaxDome's exact names, for the dialog
    client_can_see = next(n for n in nodes if n["name"] == segments[0]).get("client_access") != "forbidden"
    recipients = []
    if notify and client_can_see:  # Notify client emails the contacts who have Login and Notify on
        from .accounts import contacts_with_access, load_account

        recipients = [c["email"] for c in contacts_with_access(await load_account(s, client["id"]))
                      if c["login"] and c["notify"] and c.get("email")]

    results = []
    for p in paths:
        try:
            results.append(await _one_file(s, client, target, segments, p, notify, dry_run))
        except ToolError as e:
            results.append({"file": p.name, "uploaded": False, "error": e.code, "message": e.message})
            try:
                await _cancel_dialog(s)
            except Exception:  # noqa: BLE001
                pass
    ok = all(r.get("uploaded") and r.get("verified", True) for r in results) if not dry_run else all(
        "error" not in r for r in results)
    out = {
        "ok": ok,
        "client": client["code"],
        "client_name": client["name"],
        "folder": target["path"],
        "client_can_see_folder": client_can_see,
        "notify_client": notify,
        "sends_email": bool(recipients),
        "recipients": recipients,
        "dry_run": dry_run,
        "count": sum(1 for r in results if r.get("uploaded")),
        "files": results,
    }
    if not ok:
        out["error"] = "upload_incomplete" if not dry_run else "dry_run_failed"
    return out
