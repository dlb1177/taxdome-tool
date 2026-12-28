"""Client intake: `create-account` (write, firm only) and `portal-access` (write; turning Login
on emails the client a portal invite).

The JSON calls the checks use, as the web app makes them (December 2026):
  GET /api/v1/clients/index_reduced?q[search_text]=...                      accounts by name
  GET /api/v1/firm/contacts?q[search_text]=<email>&includes[]=email&includes[]=clients
                                                                             contacts by email
  GET /api/v3/firm/tags?per=1000                                             the firm's tags
  GET /api/v1/firm/client_custom_fields                                      field definitions

The writes, recorded on a throwaway account (ZT1) on Dec 7, 2026:
  POST /api/v1/firm/contacts   {"contact": {first_name, last_name, contact_name, custom_email_fields:
                                [{id: <the "Email" contact field>, kind: "email", value}], client_ids: [], ...}}
  POST /api/v1/clients         {"client": {account_name, account_type, tag_ids, directory_template_id,
                                custom_fields, family_members_attributes: [{contact_id}], users_attributes,
                                contacts_invitation: {send_invite}, client_assignments_attributes, ...}}
      The New account dialog. It sent the linked contact's email in users_attributes with
      send_invite true, which turns Login on and emails an invite; the tool sends no users and
      send_invite false, so Login stays off. It uses the firm's default folder template and
      default assignees, as the dialog does.
  POST /api/v1/client_users/batch_update   {"client_id", "client_users": [...]}
      The account's portal-access toggles. Login on: {"user_attributes": {"email"}}. Login off:
      {"id", "_destroy": true} (TaxDome leaves an empty placeholder login when the last one goes).
      Notify: the login as TaxDome sent it, with notifications_enabled changed. The tool sends
      every other login back unchanged with it, so none can be dropped.
  Not used: PATCH /api/v1/clients/<id> with users_attributes (the contact form's save). It
      turns Login back on for every email it lists.

A new contact's phone (US numbers only) and address are sent as the New contact form sends them
(recorded Dec 17, 2026; see contact_writes.py). An existing contact is linked unchanged.

Sensitive values (SSN, date of birth, bank...) are never taken, stored or printed: a --contact
key naming one is refused.
"""

from __future__ import annotations

import re

from . import sensitive
from .accounts import (
    contacts_with_access,
    field_definitions,
    load_account,
    parse_field_args,
    plan_field_changes,
)
from .browser import Session
from .errors import AMBIGUOUS, BAD_ARGS, NOT_FOUND, ToolError
from .portal import api, api_pages, api_write, get_client, search_clients

ACCOUNT_TYPES = ("individual", "company", "other")
CONTACT_KEYS = {
    "first": "first_name", "first name": "first_name", "firstname": "first_name",
    "middle": "middle_name", "middle name": "middle_name",
    "last": "last_name", "last name": "last_name", "lastname": "last_name",
    "email": "email", "e-mail": "email",
    "phone": "phone", "mobile": "phone",
    "street": "street_address", "street address": "street_address", "address": "street_address",
    "city": "city",
    "state": "province", "province": "province",
    "zip": "zip", "zip code": "zip", "postal code": "zip",
}
ADDRESS_KEYS = ("street_address", "city", "province", "zip")
_PHONE_JUNK_RE = re.compile(r"[\s().\-+]")
_EMAIL_RE = re.compile(r"^[^@\s;,]+@[^@\s;,]+\.[^@\s;,]+$")
BATCH_INCLUDES = ["is_email_bounced", "is_two_factor_auth_enabled", "policy"]


# ── pure helpers (unit-tested) ───────────────────────────────────────────────


def norm(text: str | None) -> str:
    return re.sub(r"\s+", " ", (text or "").strip()).casefold()


def parse_contact_arg(item: str) -> dict:
    """"First=Alex;Last=Sample;Email=alex@example.com;Phone=555-0100" -> the contact's fields.
    Keys are case-insensitive. A key naming a sensitive value is refused, and so is anything
    the tool doesn't know."""
    out: dict[str, str] = {}
    for part in (item or "").split(";"):
        if not part.strip():
            continue
        if "=" not in part:
            raise ToolError(BAD_ARGS, f'--contact parts are "Key=Value" separated by ";", got {part.strip()!r}')
        key, value = (x.strip() for x in part.split("=", 1))
        if sensitive.is_sensitive(key):
            raise ToolError(BAD_ARGS, "--contact can't carry sensitive values (SSN, date of birth, bank, ...); "
                                      "add those in TaxDome")
        field = CONTACT_KEYS.get(norm(key))
        if field is None:
            raise ToolError(BAD_ARGS, f"--contact key '{key}' isn't one the tool takes; use First, Middle, Last, Email, Phone, "
                                      "Street, City, State, Zip")
        if value:
            out[field] = value
    if not (out.get("first_name") or out.get("last_name")):
        raise ToolError(BAD_ARGS, f"--contact needs at least First or Last: {item!r}")
    if "email" in out:
        if not _EMAIL_RE.match(out["email"]):
            raise ToolError(BAD_ARGS, f"--contact email '{out['email']}' doesn't look like an email address")
        out["email"] = out["email"].lower()
    if "phone" in out:
        out["phone"] = parse_phone(out["phone"])
    return out


def parse_phone(text: str) -> str:
    """A US phone number as TaxDome stores it: "16125550142". Others are refused (only US numbers
    have been recorded)."""
    digits = _PHONE_JUNK_RE.sub("", text or "")
    if digits.isdigit() and len(digits) == 10:
        digits = "1" + digits
    if not (digits.isdigit() and len(digits) == 11 and digits.startswith("1")):
        raise ToolError(BAD_ARGS, f"phone '{text}' isn't a 10-digit US number; add other numbers in TaxDome")
    return digits


def phone_view(digits: str | None) -> str | None:
    """"16125550142" -> "+1 612-555-0142", as TaxDome shows it."""
    d = re.sub(r"\D", "", digits or "")
    if len(d) == 11 and d.startswith("1"):
        return f"+1 {d[1:4]}-{d[4:7]}-{d[7:]}"
    return digits or None


def phone_option(digits: str) -> dict:
    """One entry of phone_number_options, as the New contact form sends a US number."""
    return {"primary": True, "phone_number": {"value": digits, "country_attributes": {"iso_code": "US", "phone_code": "1"}}}


def contact_emails(c: dict) -> list[str]:
    found = [c.get("email"), *(c.get("emails") or []), *[f.get("value") for f in c.get("custom_email_fields") or []]]
    return [e.strip().lower() for e in found if e and e.strip()]


def exact_email_matches(contacts: list[dict], email: str) -> list[dict]:
    """TaxDome's contact search matches parts of names and emails; keep exact email matches."""
    email = email.strip().lower()
    return [c for c in contacts if not c.get("deleted_at") and email in contact_emails(c)]


def same_name_accounts(clients: list[dict], name: str) -> list[dict]:
    return [c for c in clients if norm(c.get("account_name") or c.get("name") or c.get("full_name")) == norm(name)]


def resolve_tags(all_tags: list[dict], names: list[str] | None) -> list[dict]:
    """[{id, name}] for each requested tag, matched by exact name (case-insensitive)."""
    by_name = {norm(t.get("name")): t for t in all_tags}
    out, missing = [], []
    for n in names or []:
        t = by_name.get(norm(n))
        if t is None:
            missing.append(n)
        elif t["id"] not in {x["id"] for x in out}:
            out.append({"id": t["id"], "name": t.get("name")})
    if missing:
        raise ToolError(BAD_ARGS, f"no tag named {missing}; tags: {sorted(t.get('name') for t in all_tags)}")
    return out


def on_off(value: str | bool | None, what: str) -> bool | None:
    if value is None or isinstance(value, bool):
        return value
    v = norm(value)
    if v in ("on", "true", "yes", "1"):
        return True
    if v in ("off", "false", "no", "0"):
        return False
    raise ToolError(BAD_ARGS, f"--{what} must be on or off, got {value!r}")


def plan_access(contacts: list[dict], email: str, login: bool | None, notify: bool | None) -> dict:
    """Current and resulting Login/Notify for the account's contact with this email."""
    hits = [c for c in contacts if (c.get("email") or "").lower() == email.strip().lower()]
    if not hits:
        raise ToolError(NOT_FOUND, f"no contact with email '{email}' on this account",
                        contacts=[c.get("email") for c in contacts if c.get("email")])
    c = hits[0]
    if login is None and notify is None:
        raise ToolError(BAD_ARGS, "give --login on|off and/or --notify on|off")
    after_login = c["login"] if login is None else login
    after_notify = c["notify"] if notify is None else notify
    if notify and not after_login:
        raise ToolError(BAD_ARGS, "Notify needs Login on; a contact without a portal login gets no notifications")
    return {
        "name": c.get("name"),
        "email": c.get("email"),
        "before": {"login": c["login"], "notify": c["notify"]},
        "after": {"login": after_login, "notify": after_notify if after_login else False},
        "sends_invite": after_login and not c["login"],
    }


def contact_name(c: dict) -> str:
    """TaxDome's "Last, First" display name."""
    first = " ".join(x for x in (c.get("first_name"), c.get("middle_name")) if x)
    last = c.get("last_name") or ""
    return f"{last}, {first}" if last and first else (last or first)


def contact_body(c: dict, email_field_id: int) -> dict:
    body = {
        "custom_email_fields": [{"id": email_field_id, "kind": "email", "value": c["email"]}] if c.get("email") else [],
        "first_name": c.get("first_name"),
        "contact_name": contact_name(c),
        "last_name": c.get("last_name"),
        "custom_fields": [],
        "client_ids": [],
        "phone_number_options": [phone_option(c["phone"])] if c.get("phone") else [],
    }
    if c.get("middle_name"):
        body["middle_name"] = c["middle_name"]
    for k in ADDRESS_KEYS:
        if c.get(k):
            body[k] = c[k]
    return {"contact": body}


def account_body(name: str, account_type: str, tag_ids: list[int], folder_template_id: int | None,
                 names_from: dict, contact_ids: list[int], assignments: list[dict], custom_fields: list[dict]) -> dict:
    """The New account dialog's request, with Login off: no users and no invite."""
    return {"client": {
        "account_type": account_type,
        "tag_ids": tag_ids,
        "directory_template_id": folder_template_id,
        "account_name": name,
        "contacts_invitation": {"send_invite": False},
        "first_name": names_from.get("first_name"),
        "middle_name": names_from.get("middle_name"),
        "last_name": names_from.get("last_name"),
        "family_members_attributes": [{"contact_id": cid, "mailbox_synced_email_field_ids": []} for cid in contact_ids],
        "client_assignments_attributes": [{"actor_id": a.get("actor_id"), "actor_type": a.get("actor_type")}
                                          for a in assignments],
        "custom_fields": custom_fields,
        "contacts": [],
        "users_attributes": [],
        "address": {"country": None},
    }}


def _real_logins(client_users: list[dict]) -> list[dict]:
    return [cu for cu in client_users or [] if (cu.get("user") or {}).get("email")]


def access_batch(client_users: list[dict], email: str, login: bool, notify: bool | None) -> list[dict]:
    """client_users for batch_update: every real login as TaxDome sent it, with this email's
    login added, removed, or its Notify changed. Placeholder logins (no email) are left out."""
    email = email.strip().lower()
    out, found = [], False
    for cu in _real_logins(client_users):
        if cu["user"]["email"].lower() != email:
            out.append(cu)
            continue
        found = True
        if not login:
            out.append({"id": cu["id"], "_destroy": True})
        elif notify is not None:
            out.append({**cu, "notifications_enabled": notify})
        else:
            out.append(cu)
    if login and not found:
        out.append({"user_attributes": {"email": email}})
    return out


# ── TaxDome calls ────────────────────────────────────────────────────────────


async def _contacts_by_email(s: Session, email: str) -> list[dict]:
    found = await api_pages(s, "/api/v1/firm/contacts", "contacts",
                            {"q[search_text]": email, "includes[]": ["email", "clients"]})
    return exact_email_matches(found, email)


async def _all_tags(s: Session) -> list[dict]:
    body = await api(s, "/api/v3/firm/tags", {"per": 1000})
    return body.get("tags") or []


def _first_list(body: dict) -> list[dict]:
    return next((v for k, v in (body or {}).items() if k != "meta" and isinstance(v, list)), [])


async def _email_field_id(s: Session) -> int:
    fields = _first_list(await api(s, "/api/v1/firm/contact_custom_fields"))
    hit = next((f for f in fields if f.get("kind") == "email"), None)
    if hit is None:
        raise ToolError("taxdome_error", "TaxDome lists no Email field for contacts")
    return hit["id"]


async def _default_folder_template(s: Session) -> int | None:
    items = _first_list(await api(s, "/api/v1/firm/directory_templates"))
    hit = next((t for t in items if t.get("is_default")), None)
    return hit.get("id") if hit else None


async def _default_assignments(s: Session) -> list[dict]:
    return (await api(s, "/api/v1/firm/default_assignments")).get("default_assignments") or []


async def create_account(s: Session, name: str, account_type: str, contact_args: list[str] | None,
                         tag_names: list[str] | None, field_args: list[str] | None, dry_run: bool = False) -> dict:
    name = re.sub(r"\s+", " ", (name or "").strip())
    if not name:
        raise ToolError(BAD_ARGS, "give the account's --name")
    account_type = norm(account_type)
    if account_type not in ACCOUNT_TYPES:
        raise ToolError(BAD_ARGS, f"--type must be one of {list(ACCOUNT_TYPES)}, got {account_type!r}")
    contacts = [parse_contact_arg(c) for c in contact_args or []]
    emails = [c["email"] for c in contacts if c.get("email")]
    if len(emails) != len(set(emails)):
        raise ToolError(BAD_ARGS, "two --contact entries share an email")

    same = same_name_accounts(await search_clients(s, name), name)
    if same:
        raise ToolError(AMBIGUOUS, f"an account named '{name}' already exists", candidates=same)

    planned_contacts = []
    for c in contacts:
        hits = await _contacts_by_email(s, c["email"]) if c.get("email") else []
        if len(hits) > 1:
            raise ToolError(AMBIGUOUS, f"{len(hits)} contacts have the email {c['email']}; merge them in TaxDome first",
                            candidates=[{"id": h.get("id"), "name": h.get("contact_name") or h.get("full_name")} for h in hits])
        given = " ".join(x for x in (c.get("first_name"), c.get("middle_name"), c.get("last_name")) if x)
        if hits:
            h = hits[0]
            planned_contacts.append({
                "action": "link existing contact",
                "contact_id": h.get("id"),
                "first_name": h.get("first_name"),
                "middle_name": h.get("middle_name"),
                "last_name": h.get("last_name"),
                "name": h.get("contact_name") or h.get("full_name"),
                "email": c["email"],
                "already_on_accounts": [a.get("code") for a in h.get("clients") or []],
                "given_name": given,
                "note": "the existing contact is linked as it is; its name, phone and other details are not changed",
            })
        else:
            planned_contacts.append({"action": "create new contact", "name": given, "email": c.get("email"),
                                     "first_name": c.get("first_name"), "middle_name": c.get("middle_name"),
                                     "last_name": c.get("last_name")})
        if hits:
            if c.get("phone") or any(c.get(k) for k in ADDRESS_KEYS):
                planned_contacts[-1]["not_changed"] = "phone and address given are not applied to an existing contact; use contact-update"
        else:
            if c.get("phone"):
                planned_contacts[-1]["phone"] = phone_view(c["phone"])
                planned_contacts[-1]["_phone"] = c["phone"]
            for k in ADDRESS_KEYS:
                if c.get(k):
                    planned_contacts[-1][k] = c[k]

    tags = resolve_tags(await _all_tags(s), tag_names)
    fields, field_plan, kinds = [], [], {}
    if field_args:
        defs = await field_definitions(s)
        kinds = {d.get("id"): d.get("kind") for d in defs}
        field_plan = [p for p in plan_field_changes(defs, [], parse_field_args(field_args)) if p["after"] is not None]
        fields = [{"name": p["name"], "type": p["type"], "value": p["after"]} for p in field_plan]

    would = {
        "name": name,
        "type": account_type,
        "tags": [t["name"] for t in tags],
        "custom_fields": fields,
        "contacts": [{k: v for k, v in c.items() if not k.startswith("_")} for c in planned_contacts],
        "portal": "Login and Notify stay off for every contact; turning them on is portal-access",
    }
    if dry_run:
        linked = sum(1 for c in planned_contacts if c["action"] == "link existing contact")
        return {"ok": True, "dry_run": True, "would_create": would,
                "message": f"dry run: nothing created. {linked} existing contact(s) would be linked, "
                           f"{len(planned_contacts) - linked} new contact(s) created"}
    folder_template = await _default_folder_template(s)
    assignments = await _default_assignments(s)
    email_field = await _email_field_id(s) if any(c["action"] == "create new contact" and c.get("email")
                                                   for c in planned_contacts) else None
    created = []
    for c in planned_contacts:
        if c["action"] != "create new contact":
            continue
        answer = await api_write(s, "POST", "/api/v1/firm/contacts",
                                 contact_body({**c, "phone": c.get("_phone")}, email_field))
        made = answer.get("contact") or {}
        c["contact_id"] = made.get("id")
        created.append({"contact_id": made.get("id"), "name": made.get("full_name") or c["name"], "email": c.get("email")})
    contact_ids = [c["contact_id"] for c in planned_contacts]
    body = account_body(name, account_type, [t["id"] for t in tags], folder_template,
                        planned_contacts[0] if planned_contacts else {}, contact_ids, assignments,
                        [{"id": p["id"], "kind": kinds[p["id"]], "value": p["after"]} for p in field_plan])
    try:
        answer = await api_write(s, "POST", "/api/v1/clients", body)
    except ToolError as e:
        if created:
            e.message += (f" (the new contact(s) {[c['name'] for c in created]} were already made; running "
                          "create-account again links them instead of making them twice)")
            e.details["contacts_created"] = created
        raise
    new = answer.get("client") or {}
    full = await load_account(s, new["id"])
    access = contacts_with_access(full)
    linked = {(fm.get("contact") or {}).get("id") or fm.get("contact_id") for fm in full.get("family_members") or []}
    held = {v.get("id"): v.get("value") for v in full.get("custom_fields") or []}
    problems = []
    if norm(full.get("account_name")) != norm(name):
        problems.append(f"name is '{full.get('account_name')}'")
    if full.get("account_type") != account_type:
        problems.append(f"type is '{full.get('account_type')}'")
    if sorted(t.get("name") for t in full.get("tags") or []) != sorted(t["name"] for t in tags):
        problems.append(f"tags are {[t.get('name') for t in full.get('tags') or []]}")
    for p in field_plan:
        if str(held.get(p["id"])) != str(p["after"]):
            problems.append(f"{p['name']} is '{held.get(p['id'])}'")
    if set(contact_ids) - linked:
        problems.append("not every contact is linked")
    if any(c["login"] for c in access):
        problems.append("a portal Login is on; turn it off with portal-access")
    from .accounts import account

    result = {
        "ok": True,
        "created": True,
        "client": new.get("code"),
        "client_id": new.get("id"),
        "contacts_linked": [c for c in planned_contacts if c["action"] == "link existing contact"],
        "contacts_created": created,
        "account": await account(s, new.get("code")),
        "verified": not problems,
    }
    if problems:
        result["problems"] = problems
    return result


async def portal_access(s: Session, client_ref: str, email: str, login: str | None, notify: str | None,
                        dry_run: bool = False) -> dict:
    if not email or not _EMAIL_RE.match(email.strip()):
        raise ToolError(BAD_ARGS, "give the contact's --contact email")
    client = await get_client(s, client_ref)
    full = await load_account(s, client["id"])
    plan = plan_access(contacts_with_access(full), email, on_off(login, "login"), on_off(notify, "notify"))
    result = {"ok": True, "client": client["code"], "client_name": client["name"], "contact": plan,
              "sends_email": bool(plan["sends_invite"]), "recipients": [plan["email"]] if plan["sends_invite"] else []}
    if dry_run:
        msg = "dry run: nothing changed"
        if plan["sends_invite"]:
            msg += f". Turning Login on emails {plan['email']} a portal invite"
        return {**result, "dry_run": True, "message": msg}
    if plan["before"] == plan["after"]:
        return {**result, "changed": False, "verified": True, "message": "already set that way; nothing was sent"}

    others_before = {(c.get("email") or "").lower(): (c["login"], c["notify"]) for c in contacts_with_access(full)
                     if (c.get("email") or "").lower() != email.strip().lower()}
    want_login, want_notify = plan["after"]["login"], plan["after"]["notify"]
    users = full.get("client_users") or []
    if want_login != plan["before"]["login"]:
        # Login first; a new login starts with Notify off.
        await api_write(s, "POST", "/api/v1/client_users/batch_update",
                        {"client_id": client["id"], "client_users": access_batch(users, email, want_login, None)},
                        {"includes[]": BATCH_INCLUDES})
        full = await load_account(s, client["id"])
        users = full.get("client_users") or []
    now = next((c for c in contacts_with_access(full) if (c.get("email") or "").lower() == email.strip().lower()), None)
    if want_login and now and now["notify"] != want_notify:
        await api_write(s, "POST", "/api/v1/client_users/batch_update",
                        {"client_id": client["id"], "client_users": access_batch(users, email, True, want_notify)})
        full = await load_account(s, client["id"])
        now = next((c for c in contacts_with_access(full) if (c.get("email") or "").lower() == email.strip().lower()), None)
    held = {"login": bool(now and now["login"]), "notify": bool(now and now["notify"])}
    others_after = {(c.get("email") or "").lower(): (c["login"], c["notify"]) for c in contacts_with_access(full)
                    if (c.get("email") or "").lower() != email.strip().lower()}
    moved = sorted(e for e in set(others_before) | set(others_after) if others_before.get(e) != others_after.get(e))
    result["contact"] = {**plan, "after": held}
    result.update({"changed": True, "verified": held == plan["after"] and not moved})
    if moved:
        result["other_logins_changed"] = moved
    if plan["sends_invite"]:
        result["message"] = f"Login turned on: TaxDome emails {plan['email']} a portal invite"
    return result
