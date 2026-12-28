"""Accounts: `account` (read) and `set-fields` (write, firm only; the client never sees it).

The JSON calls, as the web app's Info tab makes them (December 2026):
  GET /api/v3/firm/clients/<id>?identification=id&includes[]=client_users&includes[]=family_members&includes[]=tags
      the account: custom field values as custom_fields [{id: <field id>, value, kind}],
      linked contacts as family_members[].contact, portal logins as client_users[].user
  GET /api/v1/firm/client_custom_fields      the field definitions: id, name, kind, options

Portal access per contact: Login is on when a portal user with the contact's email exists
(client_users), and Notify is that user's notifications_enabled.

  PATCH /api/v1/clients/<id>   {"client": {"custom_fields": [{id, kind, value, actor_type, actor_id}, ...]}}
      saving the Info tab. TaxDome replaces the account's whole custom-field list: a field left
      out is cleared (checked on TC1, Dec 7 2026). So set-fields sends every current value back
      with only the requested ones changed, and checks afterwards that the others didn't move.

Sensitive fields (sensitive.py) are never returned, written, or named in an error.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

from . import sensitive
from .browser import Session
from .errors import BAD_ARGS, REFUSED, ToolError
from .portal import api, api_write, get_client

ACCOUNT_INCLUDES = ["client_users", "family_members", "tags"]
_KIND_NAMES = {"string": "text"}


# ── pure helpers (unit-tested) ───────────────────────────────────────────────


def field_type(kind: str | None) -> str:
    return _KIND_NAMES.get(kind or "", kind or "unknown")


def visible_definitions(defs: list[dict]) -> tuple[list[dict], int]:
    """The custom field definitions the tool may show, and how many sensitive ones were left out."""
    shown = [d for d in defs if not sensitive.is_sensitive(d.get("name"))]
    return shown, len(defs) - len(shown)


def custom_field_rows(defs: list[dict], values: list[dict]) -> tuple[list[dict], int]:
    """[{name, type, value, options}] in TaxDome's own order, sensitive fields left out."""
    by_id = {v.get("id"): v.get("value") for v in values or []}
    shown, hidden = visible_definitions(sorted(defs, key=lambda d: d.get("order") or 0))
    rows = [
        {
            "name": d.get("name"),
            "type": field_type(d.get("kind")),
            "value": by_id.get(d.get("id")),
            "options": list(d.get("options") or []),
        }
        for d in shown
    ]
    return rows, hidden


def contacts_with_access(client: dict) -> list[dict]:
    """Each linked contact's name and email, with portal Login and Notify. Nothing else."""
    logins = {}
    for cu in client.get("client_users") or []:
        email = ((cu.get("user") or {}).get("email") or "").lower()
        if email:
            logins[email] = cu
    out, seen = [], set()
    for fm in client.get("family_members") or []:
        c = fm.get("contact") or {}
        if c.get("deleted_at"):
            continue
        emails = [e for e in ([c.get("email")] + list(c.get("emails") or [])) if e]
        cu = next((logins[e.lower()] for e in emails if e.lower() in logins), None)
        email = c.get("email") or (emails[0] if emails else None)
        out.append({
            "name": c.get("full_name") or c.get("contact_name"),
            "email": email,
            "login": cu is not None,
            "notify": bool(cu and cu.get("notifications_enabled")),
        })
        seen.update(e.lower() for e in emails)
    for email, cu in logins.items():  # a portal login with no contact record
        if email not in seen:
            out.append({"name": None, "email": (cu.get("user") or {}).get("email"), "login": True,
                        "notify": bool(cu.get("notifications_enabled"))})
    return out


def _number(text: str) -> Decimal:
    return Decimal(text.replace("$", "").replace(",", "").strip())


def same_value(kind: str | None, a, b) -> bool:
    if (a in (None, "")) or (b in (None, "")):
        return (a in (None, "")) and (b in (None, ""))
    if kind == "number":
        try:
            return _number(str(a)) == _number(str(b))
        except InvalidOperation:
            return False
    return str(a) == str(b)


def plan_field_changes(defs: list[dict], values: list[dict], updates: dict[str, str]) -> list[dict]:
    """Check every requested change against TaxDome's field definitions and return
    [{id, name, type, before, after}]. Refuses (bad_args) unknown or sensitive fields, a
    dropdown value that isn't one of its options, and a number that doesn't parse.
    An empty value clears the field."""
    if not updates:
        raise ToolError(BAD_ARGS, 'give at least one --field "Name=Value"')
    shown, _ = visible_definitions(defs)
    by_name = {d.get("name"): d for d in shown}
    current = {v.get("id"): v.get("value") for v in values or []}
    plan, problems = [], []
    for name, raw in updates.items():
        if sensitive.is_sensitive(name):
            problems.append(f"'{name}' is a sensitive field; the tool never reads or writes those")
            continue
        d = by_name.get(name)
        if d is None:
            problems.append(f"no custom field named '{name}'")
            continue
        value = (raw or "").strip()
        kind = d.get("kind")
        if value and kind == "dropdown" and value not in (d.get("options") or []):
            problems.append(f"'{value}' is not an option of '{name}'; options: {d.get('options')}")
            continue
        if value and kind == "number":
            try:
                value = format(_number(value), "f")
            except InvalidOperation:
                problems.append(f"'{name}' is a number field and '{raw}' is not a number")
                continue
        plan.append({"id": d.get("id"), "name": name, "type": field_type(kind),
                     "before": current.get(d.get("id")), "after": value or None})
    if problems:
        raise ToolError(BAD_ARGS, "; ".join(problems), fields=[
            {"name": d.get("name"), "type": field_type(d.get("kind")), "options": list(d.get("options") or [])}
            for d in shown
        ])
    return plan


def parse_field_args(items: list[str] | None) -> dict[str, str]:
    """["Name=Value", "Other="] -> {"Name": "Value", "Other": ""}. Splits on the first '='."""
    out = {}
    for item in items or []:
        if "=" not in item:
            raise ToolError(BAD_ARGS, f'--field needs "Name=Value" (or "Name=" to clear), got {item!r}')
        name, value = item.split("=", 1)
        if not name.strip():
            raise ToolError(BAD_ARGS, f"--field {item!r} has no field name")
        out[name.strip()] = value
    return out


def _has_value(v: dict) -> bool:
    return v.get("value") not in (None, "", []) or v.get("actor_id") is not None


def custom_fields_body(defs: list[dict], values: list[dict], plan: list[dict]) -> list[dict]:
    """The full custom-field list to save: every current value as TaxDome sent it, with the
    planned changes applied. A cleared field is left out, which is how TaxDome clears it.

    Refused when the account holds a value in a sensitive field, because saving would mean
    sending that value back. Empty sensitive fields are left out (they stay empty)."""
    sens_ids = {d.get("id") for d in defs if sensitive.is_sensitive(d.get("name"))}
    if any(v.get("id") in sens_ids and _has_value(v) for v in values or []):
        raise ToolError(REFUSED, "this account has a value in a sensitive custom field. Saving custom fields "
                                 "sends every field back, so the tool won't do it. Change these fields in TaxDome.")
    kinds = {d.get("id"): d.get("kind") for d in defs}
    changes = {p["id"]: p for p in plan}
    out, done = [], set()
    for v in values or []:
        vid = v.get("id")
        if vid in sens_ids:
            continue
        if vid in changes:
            done.add(vid)
            after = changes[vid]["after"]
            if after is not None:
                out.append({**v, "kind": v.get("kind") or kinds.get(vid), "value": after})
            continue
        out.append(dict(v))
    for vid, p in changes.items():
        if vid not in done and p["after"] is not None:
            out.append({"id": vid, "kind": kinds.get(vid), "value": p["after"]})
    return out


# ── TaxDome calls ────────────────────────────────────────────────────────────


async def field_definitions(s: Session) -> list[dict]:
    body = await api(s, "/api/v1/firm/client_custom_fields")
    return body.get("client_custom_fields") or []


async def load_account(s: Session, client_id: int) -> dict:
    body = await api(s, f"/api/v3/firm/clients/{client_id}",
                     {"identification": "id", "includes[]": ACCOUNT_INCLUDES})
    return body.get("client") or body


async def account(s: Session, client_ref: str) -> dict:
    client = await get_client(s, client_ref)
    full = await load_account(s, client["id"])
    rows, hidden = custom_field_rows(await field_definitions(s), full.get("custom_fields"))
    result = {
        "ok": True,
        "client": client["code"],
        "client_name": full.get("account_name") or client["name"],
        "type": full.get("account_type"),
        "tags": [t.get("name") for t in full.get("tags") or []],
        "contacts": contacts_with_access(full),
        "custom_fields": rows,
    }
    if hidden:
        result["sensitive_fields_left_out"] = hidden
    return result


async def field_values_by_name(s: Session, client_id: int) -> dict[str, str | None]:
    """{field name: value} for the account's non-sensitive custom fields, for filling shortcodes."""
    full = await load_account(s, client_id)
    rows, _ = custom_field_rows(await field_definitions(s), full.get("custom_fields"))
    return {r["name"]: r["value"] for r in rows}


async def set_fields(s: Session, client_ref: str, field_args: list[str] | None, dry_run: bool = False) -> dict:
    updates = parse_field_args(field_args)
    client = await get_client(s, client_ref)
    defs = await field_definitions(s)
    full = await load_account(s, client["id"])
    values = full.get("custom_fields") or []
    plan = plan_field_changes(defs, values, updates)
    kinds = {d.get("id"): d.get("kind") for d in defs}
    for p in plan:
        p["changes"] = not same_value(kinds.get(p["id"]), p["before"], p["after"])
    result = {
        "ok": True,
        "client": client["code"],
        "client_name": full.get("account_name") or client["name"],
    }
    rows = [{"name": p["name"], "type": p["type"], "before": p["before"], "after": p["after"],
             "changes": p["changes"]} for p in plan]
    if dry_run:
        return {**result, "dry_run": True, "fields": rows,
                "message": "dry run: nothing changed" if any(p["changes"] for p in plan)
                else "dry run: every field already holds that value"}
    if not any(p["changes"] for p in plan):
        return {**result, "changed": False, "verified": True, "fields": rows,
                "message": "every field already holds that value; nothing was sent"}

    body = custom_fields_body(defs, values, plan)
    await api_write(s, "PATCH", f"/api/v1/clients/{client['id']}", {"client": {"custom_fields": body}})

    now_full = await load_account(s, client["id"])
    now = {v.get("id"): v.get("value") for v in now_full.get("custom_fields") or []}
    before = {v.get("id"): v.get("value") for v in values}
    out_rows, verified = [], True
    for p in plan:
        held = now.get(p["id"])
        ok = same_value(kinds.get(p["id"]), held, p["after"])
        verified = verified and ok
        out_rows.append({"name": p["name"], "type": p["type"], "before": p["before"], "requested": p["after"],
                         "after": held, "verified": ok})
    planned = {p["id"] for p in plan}
    shown, _ = visible_definitions(defs)
    moved = [d.get("name") for d in shown if d.get("id") not in planned
             and not same_value(d.get("kind"), before.get(d.get("id")), now.get(d.get("id")))]
    result.update({"changed": True, "verified": verified and not moved, "fields": out_rows})
    if moved:
        result["other_fields_changed"] = moved
        result["message"] = "TaxDome saved the change, but other fields also changed; check the account in TaxDome"
    return result
