"""Command line. Every command prints exactly one JSON object on stdout.
Exit 0 on success, 1 on a known failure ({"ok": false, "error": ...}), 2 on an unexpected one."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time

from . import config, manifest
from .errors import BAD_ARGS, ToolError

log = logging.getLogger("taxdome_tool")


def _setup_logging() -> None:
    config.ensure_dirs()
    handler = logging.FileHandler(config.LOG_DIR / "taxdome-tool.log")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)


def _auto_cleanup() -> None:
    try:
        manifest.cleanup(config.SCRATCH_MAX_AGE_HOURS)
        manifest.cleanup(config.SCRATCH_MAX_AGE_HOURS, root=config.DEBUG_DIR, jobs_only=False)
    except Exception:  # noqa: BLE001
        log.exception("auto cleanup failed")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="taxdome", description="Scripted access to the firm's TaxDome portal.")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="is the tool's browser profile signed in to TaxDome?")
    lg = sub.add_parser("login", help="open a visible Chrome window and wait for you to sign in")
    lg.add_argument("--wait", type=int, default=config.LOGIN_WAIT_SECONDS, help="seconds to wait (default 600)")

    lk = sub.add_parser("lookup", help="find clients by name or code")
    lk.add_argument("query", nargs="+")

    tr = sub.add_parser("tree", help="folder tree with document counts")
    tr.add_argument("client")
    tr.add_argument("--documents", action="store_true", help="also list each document (name, size)")

    dl = sub.add_parser("download", help="download a folder (default: whole client), unzip, return a manifest")
    dl.add_argument("client")
    dl.add_argument("--folder", help='nested folder path, e.g. "Private/3. Tax/2025"')

    up = sub.add_parser("upload", help="upload files into a nested folder; Notify client stays off")
    up.add_argument("client")
    up.add_argument("--folder", required=True, help='e.g. "Private/3. Tax/2025/1. PBC"')
    up.add_argument("--notify", action="store_true", help="turn ON Notify client (off by default)")
    up.add_argument("--dry-run", action="store_true", help="go through the dialog, then cancel instead of uploading")
    up.add_argument("files", nargs="+")

    ct = sub.add_parser("contacts", help="find contacts by name, company or email, with their accounts")
    ct.add_argument("query", nargs="*")
    ct.add_argument("--client", help="only contacts linked to this client (code or name)")

    pr = sub.add_parser("proposals", help="list a client's proposals (newest first)")
    pr.add_argument("client")

    pp = sub.add_parser("proposal-pdf", help="download TaxDome's PDF of one proposal to scratch")
    pp.add_argument("client")
    pp.add_argument("id", help="proposal id from `taxdome proposals`")

    ac = sub.add_parser("account", help="an account's type, tags, contacts with portal access, and custom fields")
    ac.add_argument("client")

    sf = sub.add_parser("set-fields", help="set account custom fields (firm only; the client never sees them)")
    sf.add_argument("client")
    sf.add_argument("--field", action="append", default=[], help='"Name=Value"; "Name=" clears it. Repeat for more')
    sf.add_argument("--dry-run", action="store_true", help="show before and after, change nothing")

    sub.add_parser("templates", help="the firm's proposal templates")

    ps = sub.add_parser("proposal-show", help="one proposal in full: signers, intro as the client reads it, invoices")
    ps.add_argument("client")
    ps.add_argument("id", help="proposal id from `taxdome proposals`")

    pd = sub.add_parser("proposal-draft", help="save a draft proposal from a template (never sends it)")
    pd.add_argument("client")
    pd.add_argument("--template", required=True, help="template name or id from `taxdome templates`")
    pd.add_argument("--line", action="append", default=[], help='"Service=Rate" sets that invoice line\'s rate. Repeat for more')
    pd.add_argument("--allow-zero", action="store_true", help="allow a $0.00 invoice line")
    pd.add_argument("--dry-run", action="store_true", help="show the lines and totals, create nothing")
    pd.add_argument("--intro-file", help="plain-text file whose text replaces the template's intro")
    pd.add_argument("--no-invoices", action="store_true", help="leave out the package invoices (fee already paid)")

    pz = sub.add_parser("proposal-send", help="send a draft proposal to its signers (emails the client)")
    pz.add_argument("client")
    pz.add_argument("id", help="proposal id from `taxdome proposals`")
    pz.add_argument("--dry-run", action="store_true", help="show who gets what, send nothing")

    px = sub.add_parser("proposal-delete", help="delete a draft proposal (any other state is refused)")
    px.add_argument("client")
    px.add_argument("id", help="proposal id from `taxdome proposals`")
    px.add_argument("--dry-run", action="store_true", help="check it could be deleted, delete nothing")

    ca = sub.add_parser("create-account", help="create an account and link or create its contacts (firm only)")
    ca.add_argument("--name", required=True, help='account name, e.g. "Sample, Alex"')
    ca.add_argument("--type", required=True, help="individual, company or other")
    ca.add_argument("--contact", action="append", default=[],
                    help='"First=Alex;Last=Sample;Email=...;Phone=..."; repeat for more')
    ca.add_argument("--tag", action="append", default=[], help="tag name; repeat for more")
    ca.add_argument("--field", action="append", default=[], help='custom field "Name=Value"; repeat for more')
    ca.add_argument("--dry-run", action="store_true", help="check everything and show the plan, create nothing")

    pa = sub.add_parser("portal-access", help="turn a contact's portal Login / Notify on or off (Login on emails an invite)")
    pa.add_argument("client")
    pa.add_argument("--contact", required=True, help="the contact's email")
    pa.add_argument("--login", choices=["on", "off"])
    pa.add_argument("--notify", choices=["on", "off"])
    pa.add_argument("--dry-run", action="store_true", help="show current and resulting settings, change nothing")

    def contact_fields(sp, email_flag="--email"):
        sp.add_argument("--first")
        sp.add_argument("--middle")
        sp.add_argument("--last")
        sp.add_argument(email_flag, dest="email")
        sp.add_argument("--phone", help="US number, e.g. 612-555-0142")
        sp.add_argument("--street")
        sp.add_argument("--city")
        sp.add_argument("--state")
        sp.add_argument("--zip")

    cc = sub.add_parser("contact-create", help="create a contact, optionally linked to accounts (emails no one)")
    contact_fields(cc)
    cc.add_argument("--link", action="append", default=[], help="client code to link it to; repeat for more")
    cc.add_argument("--dry-run", action="store_true", help="check and show the contact, create nothing")

    cu = sub.add_parser("contact-update", help="change a contact's name, email, phone or address")
    cu.add_argument("contact", help="the contact's current email")
    contact_fields(cu, email_flag="--new-email")
    cu.add_argument("--dry-run", action="store_true", help="show before and after, change nothing")

    for name, what in (("contact-link", "link an existing contact to an account (Login stays off)"),
                       ("contact-unlink", "unlink a contact from an account (the contact itself stays)")):
        sp = sub.add_parser(name, help=what)
        sp.add_argument("client")
        sp.add_argument("--contact", required=True, help="the contact's email")
        sp.add_argument("--dry-run", action="store_true", help="check it, change nothing")

    cx = sub.add_parser("contact-delete", help="delete a contact linked to no account (can't be undone)")
    cx.add_argument("contact", help="the contact's email")
    cx.add_argument("--dry-run", action="store_true", help="check it, delete nothing")

    rl = sub.add_parser("requests", help="a client's client requests: id, name, state, progress, reminders")
    rl.add_argument("client")

    rw = sub.add_parser("request-show", help="one client request: its items, answers so far, and its markdown")
    rw.add_argument("client")
    rw.add_argument("id", help="request id from `taxdome requests`")

    rq = sub.add_parser("request-send", help="send a custom client request built from markdown (emails the client)")
    rq.add_argument("client")
    rq.add_argument("file", help="the request as markdown (see README)")
    rq.add_argument("--require-login", action="store_true", help="turn Require login on (off by default)")
    rq.add_argument("--reminders", help='"DAYS,COUNT" or "off" (default: every 2 days, 3 times)')
    rq.add_argument("--allow-duplicate", action="store_true", help="send even if a request with this name exists")
    rq.add_argument("--dry-run", action="store_true", help="show what would be sent and to whom; send nothing")

    re_ = sub.add_parser("request-edit", help="change a sent client request to match markdown (from request-show)")
    re_.add_argument("client")
    re_.add_argument("id", help="request id from `taxdome requests`")
    re_.add_argument("file", help="the whole request as markdown, as request-show gives it, changed")
    re_.add_argument("--require-login", choices=["on", "off"], help="change Require login (kept as is by default)")
    re_.add_argument("--reminders", help='"DAYS,COUNT" or "off" (kept as they are by default)')
    re_.add_argument("--drop-answered", action="store_true", help="allow removing items the client has answered")
    re_.add_argument("--dry-run", action="store_true", help="list the changes; save nothing")

    rd = sub.add_parser("request-delete", help="delete a client request (refused if it holds uploads, unless --force)")
    rd.add_argument("client")
    rd.add_argument("id", help="request id from `taxdome requests`")
    rd.add_argument("--force", action="store_true", help="delete it even though the client uploaded files to it")
    rd.add_argument("--dry-run", action="store_true", help="show it, delete nothing")

    DOC = "the document's id, or its full path as `tree --documents` shows it"

    def doc_parser(name, what, doc_help=DOC):
        sp = sub.add_parser(name, help=what)
        sp.add_argument("client")
        sp.add_argument("doc", help=doc_help)
        return sp

    def dry(sp, what="change nothing"):
        sp.add_argument("--dry-run", action="store_true", help=f"show what would happen; {what}")

    dn = doc_parser("doc-rename", "rename a document (the extension is kept; notes, tags and invoices stay)")
    dn.add_argument("name")
    dry(dn)
    dm = doc_parser("doc-move", "move a document to another folder (says if that shows or hides it from the client)")
    dm.add_argument("--to", required=True, help='full folder path, e.g. "Private/3. Tax/2025"')
    dry(dm, "move nothing")
    dt = doc_parser("doc-trash", "move a document to the client's trash (doc-restore puts it back)")
    dry(dt, "delete nothing")
    sub.add_parser("trash", help="a client's trashed documents: id, name, where each restores to").add_argument("client")
    dr = doc_parser("doc-restore", "put a trashed document back where it was", "the id from `taxdome trash`")
    dry(dr, "restore nothing")
    df = doc_parser("doc-delete-forever", "destroy a trashed document (can't be undone)", "the id from `taxdome trash`")
    dry(df, "delete nothing")
    dy = doc_parser("doc-notify", "email the client a link to a document they can see (emails the client)")
    dy.add_argument("--message", help="note in the email, 550 characters at most")
    dry(dy, "email no one")
    doc_parser("doc-signature", "a document's signature request: who has signed, who hasn't")
    dv = doc_parser("doc-signature-void", "void a waiting signature request (can't be reopened)")
    dv.add_argument("--reason", required=True, help="kept on the firm's record")
    dv.add_argument("--notify-client", action="store_true", help="email the signers who haven't signed (off by default)")
    dry(dv, "void nothing")

    fc = sub.add_parser("folder-create", help="create a folder (it takes its top folder's privacy)")
    fc.add_argument("client")
    fc.add_argument("path", help='full path of the new folder, e.g. "Private/3. Tax/2026/4. Notes"')
    dry(fc, "create nothing")
    fn = sub.add_parser("folder-rename", help="rename a folder (not a top-level one)")
    fn.add_argument("client")
    fn.add_argument("folder", help="the folder's full path")
    fn.add_argument("name")
    dry(fn)
    fm = sub.add_parser("folder-move", help="move a folder and everything in it into another folder")
    fm.add_argument("client")
    fm.add_argument("folder", help="the folder's full path")
    fm.add_argument("--to", required=True, help="full path of the folder to move it into")
    dry(fm, "move nothing")

    og = sub.add_parser("organizers", help="a client's organizers: id, name, status, progress, dates")
    og.add_argument("client")
    og.add_argument("--archived", action="store_true", help="list archived ones instead")
    os_ = sub.add_parser("organizer-show", help="an organizer's questions and answers in order, with file names")
    os_.add_argument("client")
    os_.add_argument("id", help="organizer id from `taxdome organizers`")
    os_.add_argument("--unanswered", action="store_true", help="also list questions with no answer")
    for name, what in (("organizer-review", "mark organizer answers reviewed (firm only)"),
                       ("organizer-unreview", "clear the reviewed mark on organizer answers (firm only)")):
        sp = sub.add_parser(name, help=what)
        sp.add_argument("client")
        sp.add_argument("id", help="organizer id")
        sp.add_argument("--section", help="only this section's answers")
        sp.add_argument("--question", type=int, action="append", help="a question id; repeat for more")
        dry(sp)
    for name, what in (("organizer-archive", "archive an organizer (organizer-restore brings it back)"),
                       ("organizer-restore", "bring an archived organizer back")):
        sp = sub.add_parser(name, help=what)
        sp.add_argument("client")
        sp.add_argument("id", help="organizer id")
        dry(sp)

    sub.add_parser("checklists", help="a client's document checklists").add_argument("client")
    ck = sub.add_parser("checklist-show", help="a checklist's items: type, description, received, missing reason")
    ck.add_argument("client")
    ck.add_argument("id", help="checklist id from `taxdome checklists`")
    cu_ = sub.add_parser("checklist-item-update", help="change a checklist item's description, type or roll-over")
    cu_.add_argument("client")
    cu_.add_argument("id", help="checklist id")
    cu_.add_argument("item", help="the item's uuid, or its exact description")
    cu_.add_argument("--description")
    cu_.add_argument("--type", help='document type, e.g. "W-2" or "1099-INT"')
    cu_.add_argument("--rollover", choices=["on", "off"])
    cu_.add_argument("--postpone", help=argparse.SUPPRESS)
    dry(cu_)
    ca_ = sub.add_parser("checklist-item-add", help="add an item to a checklist")
    ca_.add_argument("client")
    ca_.add_argument("id", help="checklist id")
    ca_.add_argument("--type", required=True, help='document type, e.g. "W-2"')
    ca_.add_argument("--description", default="")
    ca_.add_argument("--rollover", choices=["on", "off"], default="on")
    dry(ca_, "add nothing")
    cd_ = sub.add_parser("checklist-item-delete", help="remove an item from a checklist (an uploaded file is kept)")
    cd_.add_argument("client")
    cd_.add_argument("id", help="checklist id")
    cd_.add_argument("item", help="the item's uuid, or its exact description")
    dry(cd_, "delete nothing")

    sub.add_parser("returns", help="a client's tax return deliveries: id, PDF, state, invoice, signature").add_argument("client")
    rs_ = sub.add_parser("return-show", help="one delivery: PDF and folder, intro, message, invoice, signature, reminders")
    rs_.add_argument("client")
    rs_.add_argument("id", help="delivery id from `taxdome returns`")
    rd_ = sub.add_parser("return-draft", help="start a draft delivery on an uploaded return PDF (emails no one)")
    rd_.add_argument("client")
    rd_.add_argument("doc", help=DOC)
    rd_.add_argument("--intro-title")
    rd_.add_argument("--intro", help="intro text; a blank line starts a new paragraph")
    dry(rd_, "create nothing")
    ri_ = sub.add_parser("return-intro", help="set a draft delivery's intro (title and text)")
    ri_.add_argument("client")
    ri_.add_argument("id", help="delivery id")
    ri_.add_argument("--title", required=True)
    ri_.add_argument("--text", required=True, help="a blank line starts a new paragraph")
    dry(ri_)
    rsn = sub.add_parser("return-send", help="send a draft delivery to the client: EMAILS THE CLIENT")
    rsn.add_argument("client")
    rsn.add_argument("id", help="delivery id")
    rsn.add_argument("--message", default="", help="message for the client, up to 300 characters")
    rsn.add_argument("--reminders", choices=["on", "off"], default="on")
    rsn.add_argument("--every", type=int, default=3, help="days between reminders (default 3)")
    rsn.add_argument("--count", type=int, default=3, help="how many reminders (default 3)")
    dry(rsn, "send nothing")
    rl_ = sub.add_parser("return-lock", help="lock a delivery's PDF behind an unpaid invoice")
    rl_.add_argument("client")
    rl_.add_argument("id", help="delivery id")
    rl_.add_argument("--invoice", required=True, help="the unpaid invoice's number or id")
    dry(rl_)
    ru_ = sub.add_parser("return-unlock", help="unlink the invoice a delivery's PDF is locked behind")
    ru_.add_argument("client")
    ru_.add_argument("id", help="delivery id")
    dry(ru_)
    rx_ = sub.add_parser("return-delete", help="delete a delivery for good (its PDF goes to the trash)")
    rx_.add_argument("client")
    rx_.add_argument("id", help="delivery id")
    dry(rx_, "delete nothing")

    rc = sub.add_parser("record", help="record the web app's requests to a HAR in debug/ (building and repairs)")
    rc.add_argument("--start", default="/app", help="page the visible window opens on (default /app)")
    rc.add_argument("--visit", action="append", help="load this page headless and record it; repeat for more. "
                                                     "No window opens and nothing is clicked")
    rc.add_argument("--wait", type=int, default=900, help="seconds the window stays open at most (default 900)")

    cl = sub.add_parser("cleanup", help="delete scratch downloads")
    cl.add_argument("--older-than", default=None, help="e.g. 24h, 30m, 2d (default: delete everything)")
    return p


async def _dispatch(args) -> dict:
    cmd = args.command
    if cmd == "login":
        from .login import run_login

        return await run_login(args.wait)
    if cmd == "cleanup":
        hours = manifest.parse_age(args.older_than) if args.older_than else None
        res = manifest.cleanup(hours)
        dbg = manifest.cleanup(hours, root=config.DEBUG_DIR, jobs_only=False)
        res = {k: v for k, v in res.items() if k != "removed_dirs"}
        left = sum(1 for _ in config.SCRATCH_DIR.iterdir()) if config.SCRATCH_DIR.exists() else 0
        return {"ok": True, **res, "debug_removed": dbg["removed"], "scratch_dir": str(config.SCRATCH_DIR), "remaining": left}

    if cmd == "record":
        from .record import run_record

        return await run_record(args.start, args.visit, args.wait)

    from .browser import Session

    if cmd.startswith("contact-"):
        from . import contact_writes as cw

        async with Session(downloads=False) as s:
            if cmd == "contact-create":
                return await cw.contact_create(s, cw.changes_from_args(args), args.link, dry_run=args.dry_run)
            if cmd == "contact-update":
                return await cw.contact_update(s, args.contact, cw.changes_from_args(args), dry_run=args.dry_run)
            if cmd == "contact-delete":
                return await cw.contact_delete(s, args.contact, dry_run=args.dry_run)
            return await cw.contact_link(s, args.contact, args.client, unlink=cmd == "contact-unlink",
                                         dry_run=args.dry_run)
    if cmd in ("requests", "request-show", "request-send", "request-edit", "request-delete"):
        from . import client_requests as cr

        async with Session(downloads=False) as s:
            if cmd == "request-delete":
                return await cr.request_delete(s, args.client, args.id, force=args.force, dry_run=args.dry_run)
            if cmd == "requests":
                return await cr.requests(s, args.client)
            if cmd == "request-show":
                return await cr.request_show(s, args.client, args.id)
            if cmd == "request-edit":
                return await cr.request_edit(s, args.client, args.id, args.file, require_login=args.require_login,
                                             reminders=args.reminders, drop_answered=args.drop_answered,
                                             dry_run=args.dry_run)
            return await cr.request_send(s, args.client, args.file, require_login=args.require_login,
                                         reminders=args.reminders, allow_duplicate=args.allow_duplicate,
                                         dry_run=args.dry_run)
    if cmd.startswith(("doc-", "folder-")) or cmd == "trash":
        from . import documents as dc

        async with Session(downloads=False) as s:
            if cmd == "trash":
                return await dc.trash(s, args.client)
            if cmd == "doc-signature":
                return await dc.doc_signature(s, args.client, args.doc)
            if cmd == "doc-rename":
                return await dc.doc_rename(s, args.client, args.doc, args.name, dry_run=args.dry_run)
            if cmd == "doc-move":
                return await dc.doc_move(s, args.client, args.doc, args.to, dry_run=args.dry_run)
            if cmd == "doc-trash":
                return await dc.doc_trash(s, args.client, args.doc, dry_run=args.dry_run)
            if cmd == "doc-restore":
                return await dc.doc_restore(s, args.client, args.doc, dry_run=args.dry_run)
            if cmd == "doc-delete-forever":
                return await dc.doc_delete_forever(s, args.client, args.doc, dry_run=args.dry_run)
            if cmd == "doc-notify":
                return await dc.doc_notify(s, args.client, args.doc, args.message, dry_run=args.dry_run)
            if cmd == "doc-signature-void":
                return await dc.doc_signature_void(s, args.client, args.doc, args.reason,
                                                   notify_client=args.notify_client, dry_run=args.dry_run)
            if cmd == "folder-create":
                return await dc.folder_create(s, args.client, args.path, dry_run=args.dry_run)
            if cmd == "folder-rename":
                return await dc.folder_rename(s, args.client, args.folder, args.name, dry_run=args.dry_run)
            return await dc.folder_move(s, args.client, args.folder, args.to, dry_run=args.dry_run)
    if cmd.startswith(("organizer", "checklist")):
        from . import organizers as og

        async with Session(downloads=False) as s:
            if cmd == "organizers":
                return await og.organizers(s, args.client, archived=args.archived)
            if cmd == "organizer-show":
                return await og.organizer_show(s, args.client, args.id, unanswered=args.unanswered)
            if cmd in ("organizer-review", "organizer-unreview"):
                return await og.organizer_review(s, args.client, args.id, section=args.section,
                                                 question_ids=args.question, unreview=cmd == "organizer-unreview",
                                                 dry_run=args.dry_run)
            if cmd in ("organizer-archive", "organizer-restore"):
                return await og.organizer_archive(s, args.client, args.id, restore=cmd == "organizer-restore",
                                                  dry_run=args.dry_run)
            if cmd == "checklists":
                return await og.checklists(s, args.client)
            if cmd == "checklist-show":
                return await og.checklist_show(s, args.client, args.id)
            onoff = {"on": True, "off": False, None: None}
            if cmd == "checklist-item-update":
                return await og.checklist_item_update(s, args.client, args.id, args.item, description=args.description,
                                                      document_type=args.type, rollover=onoff[args.rollover],
                                                      postpone=args.postpone, dry_run=args.dry_run)
            if cmd == "checklist-item-add":
                return await og.checklist_item_add(s, args.client, args.id, args.type, args.description,
                                                   rollover=onoff[args.rollover], dry_run=args.dry_run)
            return await og.checklist_item_delete(s, args.client, args.id, args.item, dry_run=args.dry_run)
    if cmd == "returns" or cmd.startswith("return-"):
        from . import returns as rt

        async with Session(downloads=False) as s:
            if cmd == "returns":
                return await rt.returns(s, args.client)
            if cmd == "return-show":
                return await rt.return_show(s, args.client, args.id)
            if cmd == "return-draft":
                return await rt.return_draft(s, args.client, args.doc, intro_title=args.intro_title,
                                             intro_text=args.intro, dry_run=args.dry_run)
            if cmd == "return-intro":
                return await rt.return_intro(s, args.client, args.id, args.title, args.text, dry_run=args.dry_run)
            if cmd == "return-send":
                return await rt.return_send(s, args.client, args.id, message=args.message,
                                            reminders=args.reminders == "on", every_days=args.every,
                                            count=args.count, dry_run=args.dry_run)
            if cmd == "return-lock":
                return await rt.return_lock(s, args.client, args.id, args.invoice, dry_run=args.dry_run)
            if cmd == "return-unlock":
                return await rt.return_unlock(s, args.client, args.id, dry_run=args.dry_run)
            return await rt.return_delete(s, args.client, args.id, dry_run=args.dry_run)
    if cmd == "status":
        from .portal import status

        async with Session(downloads=False) as s:
            return await status(s)
    if cmd == "lookup":
        from .portal import lookup

        async with Session(downloads=False) as s:
            return await lookup(s, " ".join(args.query))
    if cmd == "tree":
        from .portal import tree

        async with Session(downloads=False) as s:
            return await tree(s, args.client, include_documents=args.documents)
    if cmd == "download":
        from .portal import download

        async with Session() as s:
            return await download(s, args.client, args.folder)
    if cmd == "upload":
        from .upload import upload

        async with Session(downloads=False) as s:
            return await upload(s, args.client, args.folder, args.files, notify=args.notify, dry_run=args.dry_run)
    if cmd == "contacts":
        from .records import contacts

        async with Session(downloads=False) as s:
            return await contacts(s, " ".join(args.query), args.client)
    if cmd == "proposals":
        from .records import proposals

        async with Session(downloads=False) as s:
            return await proposals(s, args.client)
    if cmd == "proposal-pdf":
        from .records import proposal_pdf

        async with Session(downloads=False) as s:
            return await proposal_pdf(s, args.client, args.id)
    if cmd == "account":
        from .accounts import account

        async with Session(downloads=False) as s:
            return await account(s, args.client)
    if cmd == "set-fields":
        from .accounts import set_fields

        async with Session(downloads=False) as s:
            return await set_fields(s, args.client, args.field, dry_run=args.dry_run)
    if cmd == "templates":
        from .proposals import templates

        async with Session(downloads=False) as s:
            return await templates(s)
    if cmd == "proposal-show":
        from .proposals import proposal_show

        async with Session(downloads=False) as s:
            return await proposal_show(s, args.client, args.id)
    if cmd == "proposal-draft":
        from .proposals import proposal_draft

        async with Session(downloads=False) as s:
            intro = None
            if args.intro_file:
                from pathlib import Path
                intro = Path(args.intro_file).read_text(encoding="utf-8")
            return await proposal_draft(s, args.client, args.template, args.line,
                                        dry_run=args.dry_run, allow_zero=args.allow_zero,
                                        intro_text=intro, no_invoices=args.no_invoices)
    if cmd == "proposal-send":
        from .proposals import proposal_send

        async with Session(downloads=False) as s:
            return await proposal_send(s, args.client, args.id, dry_run=args.dry_run)
    if cmd == "proposal-delete":
        from .proposals import proposal_delete

        async with Session(downloads=False) as s:
            return await proposal_delete(s, args.client, args.id, dry_run=args.dry_run)
    if cmd == "create-account":
        from .intake import create_account

        async with Session(downloads=False) as s:
            return await create_account(s, args.name, args.type, args.contact, args.tag, args.field, dry_run=args.dry_run)
    if cmd == "portal-access":
        from .intake import portal_access

        async with Session(downloads=False) as s:
            return await portal_access(s, args.client, args.contact, args.login, args.notify, dry_run=args.dry_run)
    raise ToolError(BAD_ARGS, f"unknown command {cmd}")


def main(argv: list[str] | None = None) -> int:
    _setup_logging()
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        if e.code == 0:  # --help
            return 0
        print(json.dumps({"ok": False, "error": BAD_ARGS, "message": "invalid arguments; see --help"}))
        return 1
    if args.command != "cleanup":
        _auto_cleanup()
    t0 = time.time()
    try:
        result = asyncio.run(_dispatch(args))
        code = 0 if result.get("ok", True) else 1
    except ToolError as e:
        result, code = e.to_dict(), 1
    except KeyboardInterrupt:
        result, code = {"ok": False, "error": "interrupted", "message": "interrupted"}, 1
    except Exception as e:  # noqa: BLE001
        log.exception("unexpected failure in %s", args.command)
        first = (str(e).strip().splitlines() or [type(e).__name__])[0][:300]
        result, code = {"ok": False, "error": "internal", "message": f"{type(e).__name__}: {first}"}, 2
    log.info("%s -> %s in %.1fs (%s)", args.command, "ok" if code == 0 else result.get("error"), time.time() - t0,
             _log_summary(result))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return code


def _log_summary(result: dict) -> str:
    """Counts and file names only. Never contents."""
    bits = []
    for k in ("client", "folder", "file_count", "total_bytes", "count", "name", "size", "outcome", "request_id", "changed"):
        if k in result:
            bits.append(f"{k}={result[k]}")
    if "files" in result:
        bits.append("names=" + ";".join(f.get("name") or f.get("file") or "" for f in result["files"][:50]))
    return " ".join(bits)


if __name__ == "__main__":
    sys.exit(main())
