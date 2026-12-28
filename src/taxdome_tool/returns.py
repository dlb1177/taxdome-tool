"""Tax return delivery: list and read deliveries, start a draft on an uploaded return (with its
intro), send it to the client, lock its PDF behind an unpaid invoice or unlock it, and delete it.

The JSON calls, recorded Dec 17, 2026 on TC2 and TC1 with a blank test PDF (Docs row menu
"Prepare tax return delivery", the delivery editor, the Tax return delivery tab's row menu):
  GET    /api/v1/firm/tax_returns?client_id=<cid>&includes[]=...         the client's deliveries
  GET    /api/v1/clients/<cid>/tax_returns/<id>?includes[]=intro,document,...   one delivery
  POST   /api/v1/clients/<cid>/tax_returns  {"tax_return": {"document_id"}}  -> 201, state "created".
         TaxDome's AI starts reading the PDF at once (delivery_preparation_ai_action), as in the UI.
  PUT    /api/v1/firm/tax_returns/<id>/intro  {"intro": {"title", "body"}}  -> 204 (the editor autosaves)
  DELETE /api/v1/clients/<cid>/tax_returns/<id>  -> 204. The delivery and its intro, summary and
         signature request are gone; the PDF goes to the trash with its restore path.
  GET    /api/v1/clients/<cid>/documents/<doc>?includes[]=unpaid_bills   the bills Link invoice offers
Read from the web app's code (SendTaxReturnToClientSidebar, LinkInvoiceToDocument), not yet sent live:
  PATCH  /api/v1/clients/<cid>/tax_returns/<id>  Send to client:
         {"tax_return": {"preparation_state": "sent_to_client", "request_approval_message",
          "reminder_attributes": {"_destroy", "repeat_count", "repeat_delay_days"},
          "reminder_enabled", "reminder_repeat_delay_days", "reminder_repeat_count"   (trd_delivery_templates on)
          [, "signature_request": {"state_event": "request"}]   only when a drafted request waits}}
  PATCH  /api/v1/clients/<cid>/tax_returns/<id>/manage_document_lock  {"tax_return": {"invoice_id", "lock"}}
         Link invoice (lock: true) and unlink (lock: false, the linked bill's id). Only unpaid bills link.
The firm has no delivery or intro templates, so applying one isn't built.
"""

from __future__ import annotations

import html as html_lib

from .browser import Session
from .documents import _tree, doc_view, find_doc, load_doc, notify_emails, signature_view
from .errors import BAD_ARGS, NOT_FOUND, REFUSED, ToolError
from .portal import api, api_pages, api_write, get_client
from .proposals import html_to_text
from .sensitive import scrub_text

LIST_INCLUDES = ["document", "signature_request", "bills", "approval", "reminder", "delivery_preparation_ai_action"]
SHOW_INCLUDES = [*LIST_INCLUDES, "intro", "summary"]
MESSAGE_MAX = 300  # the send form's limit
AI_BUSY = ("pending", "in_progress")
STATES = {"created": "draft", "sent_to_client": "sent", "approved": "approved", "rejected": "changes requested"}
GONE = ("The delivery, its intro, summary and signature request are deleted for good; "
        "the PDF goes to the trash, where doc-restore brings it back without the delivery.")
UNLOCK_NOTE = ("Unlocked, the client can view, download and sign the return whether or not the invoice is paid. "
               "Locking it again doesn't take back a copy they already downloaded.")


# ── pure helpers (unit-tested) ───────────────────────────────────────────────


def text_to_html(text: str) -> str:
    """Plain text to the editor's HTML: a paragraph per blank-line block, line breaks kept."""
    paras = [p.strip() for p in (text or "").replace("\r\n", "\n").split("\n\n") if p.strip()]
    return "".join("<p>" + "<br>".join(html_lib.escape(ln) for ln in p.split("\n")) + "</p>" for p in paras)


def bill_view(b: dict) -> dict:
    return {"id": b.get("id"), "invoice_number": b.get("invoice_number"), "amount": b.get("amount"),
            "status": b.get("status"), "paid": bool(b.get("is_paid"))}


def signature_status(sr: dict | None) -> str | None:
    if not sr:
        return None
    if sr.get("voided_at"):
        return "voided"
    return sr.get("signature_status") or sr.get("state")


def return_row(t: dict) -> dict:
    trd = t.get("tax_return_document") or {}
    doc = t.get("document") or {}
    ai = t.get("delivery_preparation_ai_action") or {}
    approval = t.get("approval") or {}
    reminder = t.get("reminder") or {}
    return {
        "id": t.get("id"),
        "document": doc.get("name"),
        "document_id": trd.get("document_id") or doc.get("id"),
        "state": STATES.get(t.get("preparation_state"), t.get("preparation_state")),
        "created_at": t.get("created_at"),
        "sent_to_client_at": t.get("sent_to_client_at"),
        "approved_at": t.get("approved_at"),
        "tax_due": t.get("total_tax_return_amount"),
        "refund": t.get("total_tax_return_refund_amount"),
        "invoices": [bill_view(b) for b in trd.get("bills") or []],
        "invoice_position": t.get("invoice_position"),
        "signature": signature_status(trd.get("signature_request")),
        "approval": approval.get("status") if approval.get("enabled") else None,
        "reminders": ({"every_days": reminder.get("repeat_delay_days"), "count": reminder.get("repeat_count")}
                      if reminder else None),
        "ai_reading": ai.get("status") if ai.get("status") in AI_BUSY else None,
    }


def return_view(t: dict) -> dict:
    out = return_row(t)
    intro = t.get("intro") or {}
    out["intro"] = ({"title": intro.get("title"), "text": scrub_text(html_to_text(intro.get("body")))}
                    if intro else None)
    out["message_for_client"] = scrub_text(t.get("request_approval_message") or "") or None
    sr = (t.get("tax_return_document") or {}).get("signature_request")
    if sr:
        out["signature_kba_required"] = bool(sr.get("kba_required"))
    return out


def send_body(message: str, reminders: bool, every_days: int, count: int, request_signature: bool) -> dict:
    tr = {
        "preparation_state": "sent_to_client",
        "request_approval_message": message,
        "reminder_attributes": {"_destroy": not reminders, **({"repeat_count": count, "repeat_delay_days": every_days}
                                                              if reminders else {})},
        "reminder_enabled": reminders,
        "reminder_repeat_delay_days": every_days if reminders else None,
        "reminder_repeat_count": count if reminders else None,
    }
    if request_signature:
        tr["signature_request"] = {"state_event": "request"}
    return {"tax_return": tr}


def lock_body(bill_id: int, lock: bool) -> dict:
    return {"tax_return": {"invoice_id": int(bill_id), "lock": lock}}


def pick_bill(bills: list[dict], ref) -> dict:
    """An unpaid bill by id or invoice number."""
    ref = str(ref).strip().lstrip("#")
    hits = [b for b in bills if str(b.get("id")) == ref or str(b.get("invoice_number")) == ref]
    if not hits:
        offered = ", ".join(f"#{b.get('invoice_number')} ({b.get('amount')})" for b in bills) or "none"
        raise ToolError(NOT_FOUND, f"no unpaid invoice '{ref}' for this client; unpaid ones: {offered}")
    return hits[0]


# ── TaxDome reads ────────────────────────────────────────────────────────────


def _check_id(return_id) -> int:
    try:
        return int(str(return_id).strip())
    except ValueError:
        raise ToolError(BAD_ARGS, f"'{return_id}' isn't a delivery id; `returns` lists them") from None


async def load_return(s: Session, client: dict, return_id) -> dict:
    rid = _check_id(return_id)
    body = await api(s, f"/api/v1/clients/{client['id']}/tax_returns/{rid}", {"includes[]": SHOW_INCLUDES})
    t = body.get("tax_return") or body
    if t.get("client_id") not in (None, client["id"]):
        raise ToolError(NOT_FOUND, f"delivery {rid} isn't {client['code']}'s")
    return t


async def unpaid_bills(s: Session, cid: int, doc_id: int) -> list[dict]:
    body = await api(s, f"/api/v1/clients/{cid}/documents/{int(doc_id)}", {"includes[]": ["unpaid_bills"]})
    return list((body.get("document") or body).get("unpaid_bills") or [])


async def _doc_return(s: Session, cid: int, doc_id: int) -> dict | None:
    body = await api(s, f"/api/v1/clients/{cid}/documents/{int(doc_id)}", {"includes[]": ["tax_return"]})
    return (body.get("document") or body).get("tax_return")


def _base(client: dict, **kw) -> dict:
    return {"ok": True, "client": client["code"], "client_name": client["name"], "sends_email": False, **kw}


# ── commands ─────────────────────────────────────────────────────────────────


async def returns(s: Session, client_ref: str) -> dict:
    client = await get_client(s, client_ref)
    rows = await api_pages(s, "/api/v1/firm/tax_returns", "tax_returns",
                           {"client_id": client["id"], "includes[]": LIST_INCLUDES, "q[s][]": "created_at desc"})
    rows = [r for r in rows if r.get("client_id") in (None, client["id"])]
    return _base(client, count=len(rows), returns=[return_row(r) for r in rows])


async def return_show(s: Session, client_ref: str, return_id) -> dict:
    client = await get_client(s, client_ref)
    t = await load_return(s, client, return_id)
    tree, folders = await _tree(s, client)
    view = return_view(t)
    doc_id = view["document_id"]
    if doc_id:
        view["document"] = doc_view(await load_doc(s, client["id"], doc_id), folders)
    return _base(client, tax_return=view)


async def return_draft(s: Session, client_ref: str, doc_ref: str, intro_title: str | None = None,
                       intro_text: str | None = None, dry_run: bool = False) -> dict:
    """Start a delivery on an uploaded PDF, as "Prepare tax return delivery" does, and set its intro."""
    client = await get_client(s, client_ref)
    tree, folders = await _tree(s, client)
    d = await find_doc(s, client, doc_ref, tree)
    if d.get("deleted_at"):
        raise ToolError(REFUSED, "that document is in the trash")
    if not str(d.get("name", "")).lower().endswith(".pdf"):
        raise ToolError(REFUSED, f"{d.get('name')} isn't a PDF; a delivery is built on the return's PDF")
    existing = await _doc_return(s, client["id"], d["id"])
    if existing:
        raise ToolError(REFUSED, f"{d.get('name')} already has delivery {existing.get('id')}", tax_return_id=existing.get("id"))
    intro = None
    if intro_title is not None or intro_text is not None:
        intro = {"title": (intro_title or "").strip(), "body": text_to_html(intro_text or "")}
    result = _base(client, document=doc_view(d, folders),
                   intro={"title": intro["title"], "text": intro_text} if intro else None,
                   note="TaxDome's AI starts reading the PDF when the draft is made, as it does in the UI. "
                        "Nothing reaches the client until return-send.")
    if dry_run:
        return {**result, "dry_run": True, "message": "dry run: nothing created"}
    body = await api_write(s, "POST", f"/api/v1/clients/{client['id']}/tax_returns", {"tax_return": {"document_id": d["id"]}})
    rid = (body.get("tax_return") or body).get("id")
    if intro:
        await api_write(s, "PUT", f"/api/v1/firm/tax_returns/{rid}/intro", {"intro": intro})
    after = await load_return(s, client, rid)
    got = after.get("intro") or {}
    ok = (after.get("preparation_state") == "created"
          and (after.get("tax_return_document") or {}).get("document_id") == d["id"]
          and (not intro or (got.get("title") == intro["title"] and got.get("body") == intro["body"])))
    return {**result, "created": True, "tax_return_id": rid, "tax_return": return_view(after), "verified": ok}


async def return_intro(s: Session, client_ref: str, return_id, title: str, text: str, dry_run: bool = False) -> dict:
    client = await get_client(s, client_ref)
    t = await load_return(s, client, return_id)
    if t.get("preparation_state") != "created":
        raise ToolError(REFUSED, f"delivery {t.get('id')} was already sent; change a sent intro in TaxDome")
    intro = {"title": (title or "").strip(), "body": text_to_html(text or "")}
    old = t.get("intro") or {}
    result = _base(client, tax_return_id=t.get("id"),
                   before={"title": old.get("title"), "text": html_to_text(old.get("body"))} if old else None,
                   after={"title": intro["title"], "text": text})
    if dry_run:
        return {**result, "dry_run": True, "message": "dry run: nothing changed"}
    await api_write(s, "PUT", f"/api/v1/firm/tax_returns/{t['id']}/intro", {"intro": intro})
    got = (await load_return(s, client, t["id"])).get("intro") or {}
    return {**result, "changed": True, "verified": got.get("title") == intro["title"] and got.get("body") == intro["body"]}


async def return_send(s: Session, client_ref: str, return_id, message: str | None = None, reminders: bool = True,
                      every_days: int = 3, count: int = 3, dry_run: bool = False) -> dict:
    """Send a draft delivery as the Send to client sidebar does. EMAILS THE CLIENT."""
    client = await get_client(s, client_ref)
    t = await load_return(s, client, return_id)
    rid = t["id"]
    if t.get("preparation_state") != "created":
        raise ToolError(REFUSED, f"delivery {rid} is '{STATES.get(t.get('preparation_state'), t.get('preparation_state'))}', "
                                 "not a draft; only drafts are sent", state=t.get("preparation_state"))
    ai = (t.get("delivery_preparation_ai_action") or {}).get("status")
    if ai in AI_BUSY:
        raise ToolError(REFUSED, "TaxDome's AI is still reading the return (about 2 minutes); try again shortly")
    trd = t.get("tax_return_document") or {}
    tree, folders = await _tree(s, client)
    raw_doc = await load_doc(s, client["id"], trd.get("document_id"))
    doc = doc_view(raw_doc, folders)
    if not doc["client_can_see"]:
        raise ToolError(REFUSED, f"the return's PDF is in a folder the client can't see ({doc['folder']}); "
                                 "TaxDome won't send it from there. Move it first (doc-move)")
    bills = trd.get("bills") or []
    if bills and not t.get("invoice_position"):
        raise ToolError(REFUSED, "an invoice is linked but its placement isn't chosen; pick it in TaxDome's Invoice step")
    message = (message or "").strip()
    if len(message) > MESSAGE_MAX:
        raise ToolError(BAD_ARGS, f"the message is {len(message)} characters; TaxDome takes {MESSAGE_MAX}")
    if reminders and (every_days < 1 or count < 1):
        raise ToolError(BAD_ARGS, "reminders need every-days and count of 1 or more")
    sr = trd.get("signature_request")
    request_signature = signature_status(sr) == "created"
    recipients = await notify_emails(s, client["id"])
    view = return_view(t)
    intro = view.get("intro") or {}
    goes_out = {
        "tax_return_id": rid,
        "document": doc["name"],
        "folder": doc["folder"],
        "to": recipients,
        "message_for_client": message or None,
        "intro_title": intro.get("title"),
        "intro_text": intro.get("text"),
        "reminders": {"every_days": every_days, "count": count} if reminders else None,
        "invoices": [bill_view(b) for b in bills],
        "locked_until_paid": bool(bills) and any(not b.get("is_paid") for b in bills),
        "signature_request": ({"signers": (signature_view(raw_doc.get("signature_request") or sr) or {}).get("pending"),
                               "kba_required": bool(sr.get("kba_required"))} if request_signature else None),
        "approval": view.get("approval"),
    }
    signers = (goes_out["signature_request"] or {}).get("signers") or []
    result = _base(client, sends_email=bool(recipients or signers), recipients=sorted({*recipients, *signers}))
    if dry_run:
        emails = (f"emails {', '.join(recipients)}" if recipients
                  else "emails no one (no portal user has notifications on)")
        return {**result, "dry_run": True, "would_send": goes_out,
                "message": f"dry run: nothing sent. Sending puts the return in {client['code']}'s portal and {emails}"
                           + ("; it also sends the signature request to its signers" if request_signature else "")}
    await api_write(s, "PATCH", f"/api/v1/clients/{client['id']}/tax_returns/{rid}",
                    send_body(message, reminders, every_days, count, request_signature))
    after = await load_return(s, client, rid)
    return {**result, "sent": True, "tax_return_id": rid, "sent_to": recipients,
            "state": STATES.get(after.get("preparation_state"), after.get("preparation_state")),
            "sent_to_client_at": after.get("sent_to_client_at"),
            "verified": after.get("preparation_state") == "sent_to_client" and bool(after.get("sent_to_client_at"))}


async def return_lock(s: Session, client_ref: str, return_id, invoice, dry_run: bool = False) -> dict:
    """Lock the return's PDF behind an unpaid invoice (Link invoice)."""
    client = await get_client(s, client_ref)
    t = await load_return(s, client, return_id)
    trd = t.get("tax_return_document") or {}
    linked = trd.get("bills") or []
    if linked:
        raise ToolError(REFUSED, f"delivery {t['id']} is already locked behind invoice "
                                 f"#{linked[0].get('invoice_number')}; unlock it first", invoices=[bill_view(b) for b in linked])
    bill = pick_bill(await unpaid_bills(s, client["id"], trd.get("document_id")), invoice)
    result = _base(client, tax_return_id=t["id"], invoice=bill_view(bill),
                   note="The client can't open, download or sign the return until this invoice is paid.",
                   tested_live=False)
    if dry_run:
        return {**result, "dry_run": True, "message": "dry run: nothing changed"}
    await api_write(s, "PATCH", f"/api/v1/clients/{client['id']}/tax_returns/{t['id']}/manage_document_lock",
                    lock_body(bill["id"], True))
    after = await load_return(s, client, t["id"])
    now = [b.get("id") for b in (after.get("tax_return_document") or {}).get("bills") or []]
    return {**result, "locked": True, "verified": bill["id"] in now}


async def return_unlock(s: Session, client_ref: str, return_id, dry_run: bool = False) -> dict:
    """Unlink the invoice the return's PDF is locked behind."""
    client = await get_client(s, client_ref)
    t = await load_return(s, client, return_id)
    linked = (t.get("tax_return_document") or {}).get("bills") or []
    if not linked:
        return _base(client, tax_return_id=t["id"], changed=False, message="nothing locks this delivery")
    result = _base(client, tax_return_id=t["id"], invoice=bill_view(linked[0]), note=UNLOCK_NOTE, tested_live=False)
    if dry_run:
        return {**result, "dry_run": True, "message": "dry run: nothing changed"}
    await api_write(s, "PATCH", f"/api/v1/clients/{client['id']}/tax_returns/{t['id']}/manage_document_lock",
                    lock_body(linked[0]["id"], False))
    after = await load_return(s, client, t["id"])
    now = [b.get("id") for b in (after.get("tax_return_document") or {}).get("bills") or []]
    return {**result, "unlocked": True, "verified": linked[0]["id"] not in now}


async def return_delete(s: Session, client_ref: str, return_id, dry_run: bool = False) -> dict:
    client = await get_client(s, client_ref)
    t = await load_return(s, client, return_id)
    view = return_row(t)
    warn = None
    if t.get("preparation_state") != "created":
        warn = f"This delivery was sent to the client ({view['state']}); deleting it takes it out of their portal."
    result = _base(client, tax_return=view, consequence=GONE, warning=warn)
    if dry_run:
        return {**result, "dry_run": True, "message": "dry run: nothing deleted"}
    await api_write(s, "DELETE", f"/api/v1/clients/{client['id']}/tax_returns/{t['id']}")
    left = await api(s, "/api/v1/firm/tax_returns", {"client_id": client["id"], "per": 100})
    gone = all(r.get("id") != t["id"] for r in left.get("tax_returns") or [])
    doc = await load_doc(s, client["id"], view["document_id"]) if view["document_id"] else {}
    return {**result, "deleted": True, "document_in_trash": bool(doc.get("deleted_at")),
            "restore_path": doc.get("restore_path"), "verified": gone}
