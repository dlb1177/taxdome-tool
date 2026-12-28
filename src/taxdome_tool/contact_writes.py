"""Contacts: `contact-create`, `contact-update`, `contact-link`, `contact-unlink` and
`contact-delete`. Writes, firm only: none of them emails anyone, and none turns a portal login on.

The JSON calls, recorded on TC1 on Dec 17, 2026 with a test contact (the account's Contacts card:
Create, Edit contact, Unlink, Link; and Delete on the Contacts list):
  POST  /api/v1/firm/contacts   {"contact": {first_name, last_name, contact_name, custom_email_fields:
            [{id: <the "Email" contact field>, kind: "email", value}], phone_number_options:
            [{primary: true, phone_number: {value: "16125550142", country_attributes: {iso_code: "US",
            phone_code: "1"}}}], street_address, city, province, zip, custom_fields: [], client_ids: []}}
  GET   /api/v1/firm/contacts/<id>?includes[]=family_members&includes[]=tags&includes[]=phone_number_options
  PATCH /api/v1/firm/contacts/<id>?includes[]=family_members&includes[]=tags
            {"contact": <the contact as the GET returned it, with the changes, plus tag_ids and client_ids>}
            Edit contact's Save. The tool sends the same minus the SSN column, which it never reads
            (an attribute left out of a PATCH stays as it is).
  PATCH /api/v1/clients/<id>    {"client": {"family_members": [{contact_id, mailbox_synced_email_field_ids}, ...],
            "users_attributes": [{email, client_user: {notifications_enabled}}, ...]}}
            The account's Link and Unlink, and the link after Create: the whole list of linked
            contacts, and every portal login exactly as it is. A contact left out is unlinked.
            (The page also re-sends its logins unchanged to client_users/batch_update; the tool
            skips that no-op.)
  POST  /api/v1/firm/contacts/batch_destroy  {"contact_ids": [id]}   -> 202 and an async operation

Never in any input or output: SSN, date of birth, bank or account numbers (sensitive.py).
"""

from __future__ import annotations

import asyncio
import re

from . import sensitive
from .accounts import contacts_with_access, load_account
from .browser import Session
from .errors import AMBIGUOUS, BAD_ARGS, NOT_FOUND, REFUSED, ToolError
from .intake import (
    ADDRESS_KEYS,
    _contacts_by_email,
    _EMAIL_RE,
    _email_field_id,
    _real_logins,
    contact_body,
    contact_name,
    parse_phone,
    phone_option,
    phone_view,
)
from .portal import api, api_write, get_client

CONTACT_INCLUDES = ["family_members", "tags", "phone_number_options"]
PATCH_INCLUDES = ["family_members", "tags"]
DELETE_WAIT_SECONDS = 30
SEARCH_LAG_SECONDS = 5
# The fields contact-create and contact-update take, as TaxDome names them.
FIELDS = ("first_name", "middle_name", "last_name", "email", "phone", *ADDRESS_KEYS)
LABELS = {"first_name": "first name", "middle_name": "middle name", "last_name": "last name", "email": "email",
          "phone": "phone", "street_address": "street", "city": "city", "province": "state", "zip": "zip"}
NO_EMAIL_NOTE = "This emails no one and leaves portal Login off; turning Login on is portal-access."


# ── pure helpers (unit-tested) ───────────────────────────────────────────────


def primary_phone(c: dict) -> str | None:
    opts = c.get("phone_number_options") or []
    hit = next((o for o in opts if o.get("primary")), opts[0] if opts else None)
    return ((hit or {}).get("phone_number") or {}).get("value")


def contact_view(c: dict) -> dict:
    """What the tool shows of a contact: a fixed list of fields, so nothing sensitive can slip out."""
    accounts = []
    for fm in c.get("family_members") or []:
        cl = fm.get("client") or {}
        accounts.append({"code": cl.get("code"), "name": cl.get("account_name") or cl.get("full_name")})
    return {
        "id": c.get("id"),
        "name": c.get("contact_name"),
        "first_name": c.get("first_name"),
        "middle_name": c.get("middle_name"),
        "last_name": c.get("last_name"),
        "email": c.get("email"),
        "phone": phone_view(primary_phone(c)),
        "street": c.get("street_address"),
        "city": c.get("city"),
        "state": c.get("province"),
        "zip": c.get("zip"),
        "accounts": accounts,
    }


def current_values(c: dict) -> dict:
    """{field: value} for the fields the tool can change, phone as TaxDome stores it."""
    out = {k: c.get(k) for k in FIELDS if k not in ("phone",)}
    out["phone"] = primary_phone(c)
    return out


def clean(value: str | None) -> str | None:
    if value is None:
        return None
    return re.sub(r"\s+", " ", value).strip()


def plan_update(c: dict, changes: dict[str, str | None]) -> list[dict]:
    """Check requested changes ({field: new value, "" clears}) against the contact and return
    [{field, before, after}] for those that differ. Refuses what the tool can't do safely."""
    changes = {k: clean(v) for k, v in changes.items() if v is not None}
    if not changes:
        raise ToolError(BAD_ARGS, "give at least one field to change (--first, --last, --email, --phone, --street, ...)")
    now = current_values(c)
    plan = []
    for field, new in changes.items():
        if field not in FIELDS:
            raise ToolError(BAD_ARGS, f"'{field}' isn't a field contact-update changes")
        if field == "email":
            if not new:
                raise ToolError(REFUSED, "removing a contact's email hasn't been recorded; do it in TaxDome")
            if not _EMAIL_RE.match(new):
                raise ToolError(BAD_ARGS, f"'{new}' doesn't look like an email address")
            new = new.lower()
        if field == "phone":
            if not new:
                raise ToolError(REFUSED, "removing a phone number hasn't been recorded; do it in TaxDome")
            new = parse_phone(new)
        before = now.get(field)
        if (before or "") == (new or "") or (field == "email" and (before or "").lower() == new):
            continue
        plan.append({"field": field, "before": before, "after": new or None})
    after = {**now, **{p["field"]: p["after"] for p in plan}}
    if not (after.get("first_name") or after.get("last_name")):
        raise ToolError(BAD_ARGS, "a contact needs a first or last name")
    return plan


def update_body(c: dict, plan: list[dict]) -> dict:
    """Edit contact's Save: the contact as TaxDome sent it, changed, without any sensitive key."""
    body = {k: v for k, v in c.items() if not sensitive.is_sensitive(k)}
    old_auto = contact_name(c)
    for p in plan:
        f, new = p["field"], p["after"]
        if f == "email":
            old = (c.get("email") or "").lower()
            fields = [dict(x) for x in c.get("custom_email_fields") or []]
            hit = next((x for x in fields if (x.get("value") or "").lower() == old), None)
            if hit is None:
                raise ToolError(REFUSED, "couldn't find which email field holds the contact's email; change it in TaxDome")
            hit["value"] = new
            body["custom_email_fields"] = fields
            body["email"] = new
            body["emails"] = [new if (e or "").lower() == old else e for e in c.get("emails") or []]
        elif f == "phone":
            opts = [dict(o) for o in c.get("phone_number_options") or []]
            hit = next((o for o in opts if o.get("primary")), opts[0] if opts else None)
            if hit is None:
                opts = [phone_option(new)]
            else:
                hit["phone_number"] = {**(hit.get("phone_number") or {}), "value": new,
                                       "country_attributes": {"iso_code": "US", "phone_code": "1"}}
            body["phone_number_options"] = opts
        else:
            body[f] = new
    names = {k: body.get(k) for k in ("first_name", "middle_name", "last_name")}
    if c.get("contact_name") == old_auto:  # the display name follows the parts, as the form does
        body["contact_name"] = contact_name(names)
    body["tag_ids"] = [t.get("id") for t in c.get("tags") or []]
    body["client_ids"] = [fm.get("client_id") for fm in c.get("family_members") or [] if fm.get("client_id")]
    return {"contact": body}


def links_body(account: dict, add: int | None = None, remove: int | None = None) -> dict:
    """The account's Link / Unlink save: every linked contact (oldest link first), one added or
    left out, and every portal login exactly as it is now."""
    fms = sorted(account.get("family_members") or [], key=lambda fm: fm.get("id") or 0)
    family = [{"contact_id": fm.get("contact_id") or (fm.get("contact") or {}).get("id"),
               "mailbox_synced_email_field_ids": list(fm.get("mailbox_synced_email_field_ids") or [])}
              for fm in fms]
    family = [f for f in family if f["contact_id"] != remove]
    if add is not None and add not in {f["contact_id"] for f in family}:
        family.append({"contact_id": add, "mailbox_synced_email_field_ids": []})
    users = [{"email": cu["user"]["email"], "client_user": {"notifications_enabled": bool(cu.get("notifications_enabled"))}}
             for cu in _real_logins(account.get("client_users"))]
    return {"client": {"family_members": family, "users_attributes": users}}


def linked_ids(account: dict) -> list[int]:
    return [fm.get("contact_id") or (fm.get("contact") or {}).get("id") for fm in account.get("family_members") or []]


def logins(account: dict) -> dict[str, bool]:
    """{login email: notify} for the account's real portal logins."""
    return {cu["user"]["email"].lower(): bool(cu.get("notifications_enabled")) for cu in _real_logins(account.get("client_users"))}


def contact_emails_of(c: dict) -> set[str]:
    found = [c.get("email"), *(c.get("emails") or []), *[f.get("value") for f in c.get("custom_email_fields") or []]]
    return {e.strip().lower() for e in found if e}


# ── TaxDome calls ────────────────────────────────────────────────────────────


async def load_contact(s: Session, contact_id: int) -> dict:
    body = await api(s, f"/api/v1/firm/contacts/{contact_id}", {"includes[]": CONTACT_INCLUDES})
    return body.get("contact") or body


async def _emails_now(s: Session, email: str) -> list[dict]:
    """Contacts with exactly this email. TaxDome's contact search lags a few seconds behind a
    new contact, so a miss is checked once more before it counts."""
    hits = await _contacts_by_email(s, email)
    if not hits:
        await asyncio.sleep(SEARCH_LAG_SECONDS)
        hits = await _contacts_by_email(s, email)
    return hits


async def find_contact(s: Session, email: str) -> dict:
    """The one contact with exactly this email, in full."""
    email = (email or "").strip().lower()
    if not _EMAIL_RE.match(email):
        raise ToolError(BAD_ARGS, f"give the contact's email, got {email!r}")
    hits = await _emails_now(s, email)
    if not hits:
        raise ToolError(NOT_FOUND, f"no contact has the email {email}")
    if len(hits) > 1:
        raise ToolError(AMBIGUOUS, f"{len(hits)} contacts have the email {email}; merge them in TaxDome first",
                        candidates=[{"id": h.get("id"), "name": h.get("contact_name")} for h in hits])
    return await load_contact(s, hits[0]["id"])


async def _check_contact_fields(s: Session, c: dict) -> None:
    """The contact form echoes every contact custom field. If one with a sensitive name holds a
    value, refuse rather than send it back."""
    body = await api(s, "/api/v1/firm/contact_custom_fields")
    defs = next((v for k, v in body.items() if k != "meta" and isinstance(v, list)), [])
    risky = {d.get("id") for d in defs if sensitive.is_sensitive(d.get("name"))}
    if any(v.get("id") in risky and v.get("value") not in (None, "") for v in c.get("custom_fields") or []):
        raise ToolError(REFUSED, "this contact has a sensitive custom field filled in, which the tool won't send "
                                 "back; change the contact in TaxDome")


async def _link(s: Session, client: dict, contact_id: int, unlink: bool = False) -> dict:
    """PATCH the account's contact list; return {verified, problems, account} read back."""
    before = await load_account(s, client["id"])
    body = links_body(before, remove=contact_id) if unlink else links_body(before, add=contact_id)
    await api_write(s, "PATCH", f"/api/v1/clients/{client['id']}", body)
    after = await load_account(s, client["id"])
    problems = []
    now_linked = contact_id in linked_ids(after)
    if now_linked == unlink:
        problems.append(f"the contact is {'still' if unlink else 'not'} linked to {client['code']}")
    if logins(before) != logins(after):
        problems.append("portal logins on the account changed; check it in TaxDome")
    return {"verified": not problems, "problems": problems, "account": after}


# ── commands ─────────────────────────────────────────────────────────────────


async def contact_create(s: Session, fields: dict[str, str | None], link: list[str] | None = None,
                         dry_run: bool = False) -> dict:
    c = {k: clean(v) for k, v in fields.items() if k in FIELDS and clean(v)}
    if not (c.get("first_name") or c.get("last_name")):
        raise ToolError(BAD_ARGS, "give at least --first or --last")
    if c.get("email"):
        if not _EMAIL_RE.match(c["email"]):
            raise ToolError(BAD_ARGS, f"'{c['email']}' doesn't look like an email address")
        c["email"] = c["email"].lower()
        hits = await _emails_now(s, c["email"])
        if hits:
            raise ToolError(REFUSED, f"a contact with the email {c['email']} already exists; use contact-link to link "
                                     "it to an account (or contact-update to change it)",
                            existing=[{"id": h.get("id"), "name": h.get("contact_name"),
                                       "accounts": [a.get("code") for a in h.get("clients") or []]} for h in hits])
    if c.get("phone"):
        c["phone"] = parse_phone(c["phone"])
    clients = []
    for ref in link or []:
        cl = await get_client(s, ref)
        if cl["id"] not in {x["id"] for x in clients}:
            clients.append(cl)
    name = contact_name(c)
    would = {"name": name, **{LABELS[k]: (phone_view(v) if k == "phone" else v) for k, v in c.items()},
             "link_to": [cl["code"] for cl in clients]}
    if not c.get("email"):
        would["note"] = "no email: TaxDome can't invite or notify this contact until one is added"
    if dry_run:
        return {"ok": True, "dry_run": True, "would_create": would, "sends_email": False,
                "message": "dry run: nothing created. " + NO_EMAIL_NOTE}

    email_field = await _email_field_id(s) if c.get("email") else None
    answer = await api_write(s, "POST", "/api/v1/firm/contacts", contact_body(c, email_field))
    cid = (answer.get("contact") or {}).get("id")
    if not cid:
        raise ToolError("taxdome_error", "TaxDome didn't return the new contact's id; check Contacts in TaxDome")
    problems = []
    for cl in clients:
        try:
            r = await _link(s, cl, cid)
            problems += r["problems"]
        except ToolError as e:
            problems.append(f"linking to {cl['code']} failed: {e.message}")
    back = await load_contact(s, cid)
    held = current_values(back)
    for k, v in c.items():
        if (held.get(k) or "").lower() != (v or "").lower():
            problems.append(f"{LABELS[k]} is '{held.get(k)}'")
    got = {fm.get("client_id") for fm in back.get("family_members") or []}
    for cl in clients:
        if cl["id"] not in got and not any(cl["code"] in p for p in problems):
            problems.append(f"not linked to {cl['code']}")
    result = {"ok": True, "created": True, "contact": contact_view(back), "sends_email": False,
              "verified": not problems, "message": "contact created. " + NO_EMAIL_NOTE}
    if problems:
        result["problems"] = problems
    return result


async def contact_update(s: Session, email: str, changes: dict[str, str | None], dry_run: bool = False) -> dict:
    c = await find_contact(s, email)
    plan = plan_update(c, changes)
    shown = [{"field": LABELS[p["field"]],
              "before": phone_view(p["before"]) if p["field"] == "phone" else p["before"],
              "after": phone_view(p["after"]) if p["field"] == "phone" else p["after"]} for p in plan]
    result = {"ok": True, "contact": contact_view(c), "sends_email": False}
    email_change = next((p for p in plan if p["field"] == "email"), None)
    if email_change:
        # The portal sign-in is a separate record; changing only the contact's email would leave
        # them apart, so the tool won't do it for a contact who signs in.
        old = (c.get("email") or "").lower()
        for fm in c.get("family_members") or []:
            acct = await load_account(s, fm.get("client_id"))
            if old in logins(acct):
                code = (fm.get("client") or {}).get("code") or fm.get("client_id")
                raise ToolError(REFUSED, f"{old} is a portal login on {code}; changing it changes how they sign in, "
                                         "so do it in TaxDome")
    if dry_run:
        return {**result, "dry_run": True, "changes": shown,
                "message": "dry run: nothing changed" if plan else "dry run: the contact already holds those values"}
    if not plan:
        return {**result, "changed": False, "verified": True, "changes": [],
                "message": "the contact already holds those values; nothing was sent"}
    await _check_contact_fields(s, c)
    await api_write(s, "PATCH", f"/api/v1/firm/contacts/{c['id']}", update_body(c, plan),
                    {"includes[]": PATCH_INCLUDES})
    back = await load_contact(s, c["id"])
    held, before = current_values(back), current_values(c)
    rows, verified = [], True
    for p in plan:
        ok = (held.get(p["field"]) or "").lower() == (p["after"] or "").lower()
        verified = verified and ok
        rows.append({"field": LABELS[p["field"]], "before": phone_view(p["before"]) if p["field"] == "phone" else p["before"],
                     "requested": phone_view(p["after"]) if p["field"] == "phone" else p["after"],
                     "after": phone_view(held.get(p["field"])) if p["field"] == "phone" else held.get(p["field"]),
                     "verified": ok})
    planned = {p["field"] for p in plan}
    moved = [LABELS[k] for k in FIELDS if k not in planned and (before.get(k) or "") != (held.get(k) or "")]
    if sorted(fm.get("client_id") for fm in back.get("family_members") or []) != \
            sorted(fm.get("client_id") for fm in c.get("family_members") or []):
        moved.append("linked accounts")
    result.update({"changed": True, "contact": contact_view(back), "changes": rows, "verified": verified and not moved})
    if moved:
        result["other_fields_changed"] = moved
    return result


async def contact_link(s: Session, email: str, client_ref: str, unlink: bool = False, dry_run: bool = False) -> dict:
    c = await find_contact(s, email)
    client = await get_client(s, client_ref)
    account = await load_account(s, client["id"])
    linked = c["id"] in linked_ids(account)
    verb = "unlink" if unlink else "link"
    result = {"ok": True, "contact": {"id": c["id"], "name": c.get("contact_name"), "email": c.get("email")},
              "client": client["code"], "client_name": client["name"], "sends_email": False}
    if linked != unlink:
        return {**result, "changed": False, "verified": True,
                "message": f"already {'not ' if unlink else ''}linked to {client['code']}; nothing was sent"}
    if unlink:
        # What Unlink does to a contact's own portal login hasn't been recorded, so the tool only
        # unlinks contacts without one.
        mine = contact_emails_of(c) & set(logins(account))
        if mine:
            raise ToolError(REFUSED, f"{', '.join(sorted(mine))} has portal Login on {client['code']}; turn it off with "
                                     "portal-access first, then unlink")
    others = [x["name"] for x in contacts_with_access(account) if x.get("name")]
    if dry_run:
        msg = f"dry run: nothing changed. Would {verb} {c.get('contact_name')} {'from' if unlink else 'to'} {client['code']}"
        msg += ("; its details and other accounts stay as they are" if unlink else
                "; portal Login stays off (turning it on is portal-access)")
        return {**result, "dry_run": True, "other_contacts_on_account": others, "message": msg}
    r = await _link(s, client, c["id"], unlink=unlink)
    result.update({"changed": True, "verified": r["verified"],
                   "contacts_on_account": [x["name"] for x in contacts_with_access(r["account"]) if x.get("name")]})
    if r["problems"]:
        result["problems"] = r["problems"]
    return result


async def contact_delete(s: Session, email: str, dry_run: bool = False) -> dict:
    c = await find_contact(s, email)
    accounts = [(fm.get("client") or {}).get("code") or fm.get("client_id") for fm in c.get("family_members") or []]
    result = {"ok": True, "contact": contact_view(c), "sends_email": False}
    if accounts:
        raise ToolError(REFUSED, f"the contact is linked to {', '.join(map(str, accounts))}; unlink it first "
                                 "(contact-unlink), then delete")
    if dry_run:
        return {**result, "dry_run": True,
                "message": "dry run: nothing deleted. Deleting a contact can't be undone in TaxDome"}
    await api_write(s, "POST", "/api/v1/firm/contacts/batch_destroy", {"contact_ids": [c["id"]]})
    gone = False
    for _ in range(DELETE_WAIT_SECONDS):
        try:
            back = await load_contact(s, c["id"])
            gone = bool(back.get("deleted_at"))
        except ToolError as e:
            if e.code != NOT_FOUND:
                raise
            gone = True
        if gone:
            break
        await asyncio.sleep(1)
    result.update({"deleted": gone, "verified": gone})
    if not gone:
        result["message"] = f"TaxDome accepted the delete but the contact was still there after {DELETE_WAIT_SECONDS} s; check Contacts"
    return result


def changes_from_args(args) -> dict[str, str | None]:
    """The CLI's --first/--last/... values as {field: value}; "" clears, None leaves alone."""
    return {"first_name": args.first, "middle_name": args.middle, "last_name": args.last, "email": args.email,
            "phone": args.phone, "street_address": args.street, "city": args.city, "province": args.state,
            "zip": args.zip}

