"""Proposal templates and proposals beyond the read-only list in records.py.

The JSON calls, as the web app makes them (recorded on TC1, December 2026):
  GET    /api/v1/firm/proposal_templates?includes[]=package_templates_count&includes[]=has_deposits
  GET    /api/v1/firm/proposal_templates/<id>?includes[]=...    one template in full
  GET    /api/v1/firm/proposals/<id>?includes[]=...             one proposal in full
  POST   /api/v1/firm/proposals/batch_create  {"proposal": {..., "save_as_draft": true}}
         "New proposal" -> Template -> Save draft. Answers 202 with an async_operation; TaxDome
         makes the proposal in the background, and the web app then simply reloads the
         client's proposal list, so the tool does the same until the new id shows up.
  DELETE /api/v1/firm/proposals/<id>                            the row menu's Delete
  POST   /api/v1/firm/proposals/<id>/send_draft                 the draft's Send (no body; 204).
         Emails the signers with the draft's own email text and reminders; the state goes
         from draft to created. TaxDome keeps no separate send time.

TaxDome stores the intro with its [ACCOUNT_CUSTOM_FIELD:Name] shortcodes and fills them when
the proposal is shown, so proposal-show fills them from the account to show what the client
will read.
"""

from __future__ import annotations

import asyncio
import html as html_lib
import re
import time
from decimal import Decimal

from . import parsing, sensitive
from .browser import Session
from .errors import AMBIGUOUS, BAD_ARGS, NOT_FOUND, REFUSED, TIMEOUT, ToolError
from .portal import api, api_pages, api_write, get_client

TEMPLATE_LIST_INCLUDES = ["package_templates_count", "has_deposits"]
TEMPLATE_INCLUDES = [
    "assignee", "description", "note", "quickbooks_class", "quickbooks_location",
    "recurring_invoice_template_line_items", "bill_template_services", "package_templates",
    "package_template_invoice_templates", "package_template_recurring_invoice_templates",
    "package_template_services", "quickbooks_tax_code", "payment_method_types",
    "deposit_required", "deposit_type", "deposit_value",
]
PROPOSAL_INCLUDES = [
    "name_with_shortcodes", "packages", "reminder", "assignee", "stage_client_ids", "proposal_bills",
    "proposal_recurring_invoices", "note", "description", "proposal_services", "quickbooks_class",
    "package_invoices", "package_recurring_invoices", "package_services", "bill_services",
    "recurring_invoice_line_items", "quickbooks_tax_code", "payment_method_types", "terms_required",
    "terms_title", "terms_body", "introduction_required", "introduction_title", "introduction_body",
    "custom_email_message_required", "custom_email_message", "line_items_hidden_columns", "tax",
]
DRAFT_WAIT_SECONDS = 45

_FIELD_CODE_RE = re.compile(r"\[ACCOUNT_CUSTOM_FIELD:([^\]]+)\]")
# Anything still in square brackets after filling in: a shortcode TaxDome or the tool didn't
# fill, or a placeholder someone left in the template ("[embed video here]").
_LEFTOVER_RE = re.compile(r"\[[^\[\]\n]{1,80}\]")


# ── pure helpers (unit-tested) ───────────────────────────────────────────────


def fill_field_codes(text: str | None, fields: dict[str, str | None]) -> str:
    """Replace [ACCOUNT_CUSTOM_FIELD:Name] with the account's value. A blank or unknown field
    is left as it is, so unresolved_shortcodes reports it."""
    def sub(m):
        value = fields.get(m.group(1).strip())
        return str(value) if value not in (None, "") else m.group(0)
    return _FIELD_CODE_RE.sub(sub, text or "")


def html_to_text(html: str | None) -> str:
    """The plain text a reader sees: paragraphs and list items on their own lines."""
    t = html or ""
    t = re.sub(r"(?i)<br\s*/?>", "\n", t)
    t = re.sub(r"(?i)<li[^>]*>", "\n- ", t)
    t = re.sub(r"(?i)</(p|div|h\d|li|ol|ul|tr)>", "\n", t)
    t = re.sub(r"<[^>]+>", "", t)
    t = html_lib.unescape(t).replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in t.splitlines()]
    out, blank = [], False
    for ln in lines:
        if not ln:
            if out and not blank:
                out.append("")
            blank = True
            continue
        out.append(ln)
        blank = False
    return "\n".join(out).strip()


def unresolved_shortcodes(*texts: str | None) -> list[str]:
    seen: list[str] = []
    for t in texts:
        for m in _LEFTOVER_RE.findall(t or ""):
            if m not in seen:
                seen.append(m)
    return seen


def money(x) -> Decimal:
    return Decimal(str(x if x not in (None, "") else 0)).quantize(Decimal("0.01"))


def zero_lines(invoices: list[dict]) -> list[str]:
    """'invoice N: service' for every line item that would be $0.00."""
    out = []
    for i, inv in enumerate(invoices, 1):
        for li in inv.get("lines") or inv.get("line_items") or []:
            if money(li.get("amount")) == 0:
                out.append(f"invoice {i}: {li.get('service')}")
    return out


def parse_line_args(items: list[str] | None) -> dict[str, Decimal]:
    """["Tax Return Deposit=400.00"] -> {"Tax Return Deposit": Decimal("400.00")}.
    Splits on the last '=' so a service name may contain one; $ and commas are allowed."""
    out: dict[str, Decimal] = {}
    for item in items or []:
        if "=" not in item:
            raise ToolError(BAD_ARGS, f'--line needs "Service=Rate", got {item!r}')
        name, rate = item.rsplit("=", 1)
        try:
            value = money(rate.replace("$", "").replace(",", "").strip())
        except Exception:  # noqa: BLE001
            raise ToolError(BAD_ARGS, f"--line {item!r}: '{rate}' is not an amount") from None
        if value < 0:
            raise ToolError(BAD_ARGS, f"--line {item!r}: a rate can't be negative")
        out[name.strip()] = value
    return out


def match_line(lines: list[dict], service: str, title_key: str = "title") -> dict:
    """The one line whose service name is exactly `service`. None or several is bad_args."""
    hits = [li for li in lines if (li.get(title_key) or "") == service]
    if len(hits) != 1:
        names = sorted({li.get(title_key) or "" for li in lines})
        how = "no line" if not hits else f"{len(hits)} lines"
        raise ToolError(BAD_ARGS, f"{how} named '{service}' on the invoice; lines: {names}")
    return hits[0]


def _num(x) -> float:
    d = money(x)
    return int(d) if d == d.to_integral_value() else float(d)


def line_view(li: dict) -> dict:
    """One invoice line as the client sees it. Works on TaxDome's bill_services and on the
    bill_services_attributes the tool is about to send."""
    rate, qty = money(li.get("rate")), Decimal(str(li.get("qty") if li.get("qty") not in (None, "") else 1))
    return {
        "service": li.get("title") or ((li.get("service") or {}).get("title")),
        "description": li.get("description"),
        "rate": _num(rate),
        "qty": _num(qty),
        "amount": _num(rate * qty),
    }


def invoice_view(inv: dict, package: str | None = None) -> dict:
    """A one-time invoice: when it issues and its lines. `inv` is TaxDome's invoice (or the
    invoice_attributes the tool sends)."""
    lines = [line_view(li) for li in sorted(inv.get("bill_services") or inv.get("bill_services_attributes") or [],
                                            key=lambda li: li.get("order") or 0)]
    total = sum((money(li["amount"]) for li in lines), Decimal("0")) + money(inv.get("tax"))
    return {
        "package": package,
        "kind": "one-time",
        "issues": "on acceptance" if not inv.get("scheduled_at") else inv.get("scheduled_at"),
        "description": inv.get("description"),
        "lines": lines,
        "total": _num(total),
    }


_SCHEDULE_KEYS = ("interval", "interval_count", "interval_type", "period", "frequency", "repeat_interval",
                  "start_date", "starts_at", "start_at", "next_issue_at", "end_date", "ends_at", "issue_day")


def recurring_view(entry: dict, package: str | None = None) -> dict:
    """A recurring invoice. None were recorded yet, so this reads the likely keys and shows the
    schedule fields TaxDome sends as they are."""
    ri = entry.get("recurring_invoice") or entry.get("invoice") or entry
    raw = ri.get("recurring_invoice_line_items") or ri.get("line_items") or ri.get("bill_services") or []
    lines = [line_view(li) for li in raw]
    schedule = {k: ri.get(k) for k in _SCHEDULE_KEYS if ri.get(k) not in (None, "")}
    return {
        "package": package,
        "kind": "recurring",
        "issues": schedule or "recurring",
        "description": ri.get("description"),
        "lines": lines,
        "total": _num(sum((money(li["amount"]) for li in lines), Decimal("0"))),
    }


def deposit_view(pkg: dict) -> dict:
    required = bool(pkg.get("deposit_required"))
    kind = "percent" if pkg.get("deposit_type") == "percent" else "fixed"
    return {"required": required, "type": kind, "value": _num(pkg.get("deposit_value"))}


def charged_at_signing(deposit: dict, invoices: list[dict], payment_info_required: bool,
                       deposit_amount=None) -> tuple[float, str]:
    """What the client's card is charged when they sign, and why.

    A required deposit is what's charged (TaxDome's own deposit_amount when it sends one).
    Otherwise, with payment details required, every one-time invoice that issues on acceptance
    is paid from the card they just entered. Without payment details, nothing is charged."""
    on_accept = sum((money(i["total"]) for i in invoices if i["kind"] == "one-time"
                     and i["issues"] == "on acceptance"), Decimal("0"))
    if deposit["required"]:
        if deposit_amount not in (None, ""):
            return _num(deposit_amount), "the package deposit (TaxDome's figure)"
        if deposit["type"] == "percent":
            amt = (on_accept * money(deposit["value"]) / 100).quantize(Decimal("0.01"))
            return _num(amt), f"the package deposit: {deposit['value']}% of invoices issued on acceptance"
        return _num(deposit["value"]), "the package deposit (fixed amount)"
    if not payment_info_required:
        return 0, "payment details aren't required, so nothing is charged automatically at signing"
    return _num(on_accept), "invoices issued on acceptance, paid from the payment details given at signing"


def _hide_sensitive_codes(text: str | None) -> str:
    return _FIELD_CODE_RE.sub(lambda m: "[sensitive field left out]" if sensitive.is_sensitive(m.group(1)) else m.group(0),
                              text or "")


def missing_fields(codes: list[str]) -> list[str]:
    """Custom field names behind unresolved [ACCOUNT_CUSTOM_FIELD:Name] shortcodes."""
    return [m.group(1).strip() for c in codes for m in [_FIELD_CODE_RE.fullmatch(c)] if m]


def proposal_view(p: dict, fields: dict[str, str | None]) -> dict:
    """proposal-show's answer from TaxDome's proposal detail and the account's custom fields."""
    fill = lambda x: fill_field_codes(_hide_sensitive_codes(x), fields)  # noqa: E731
    name = fill(p.get("name_with_shortcodes") or p.get("name"))
    intro_title = fill(p.get("introduction_title"))
    intro_html = fill(p.get("introduction_body"))
    packages = sorted(p.get("packages") or [], key=lambda k: k.get("position") or 0)
    top_invoices = [invoice_view(b.get("invoice") or b.get("bill") or b) for b in p.get("proposal_bills") or []]
    top_recurring = [recurring_view(r) for r in p.get("proposal_recurring_invoices") or []]
    invoices = top_invoices + top_recurring
    deposits, charged = [], []
    payment_top = bool(p.get("require_payment_info"))
    for k in packages:
        title = k.get("title")
        mine = [invoice_view(pi.get("invoice") or pi, title) for pi in k.get("package_invoices") or []]
        mine += [recurring_view(r, title) for r in k.get("package_recurring_invoices") or []]
        invoices += mine
        dep = deposit_view(k)
        deposits.append({"package": title, **dep})
        pay = bool(k.get("require_payment_info")) if "require_payment_info" in k else payment_top
        amount, basis = charged_at_signing(dep, top_invoices + mine, pay, k.get("deposit_amount"))
        charged.append({"package": title, "amount": amount, "basis": basis, "selected": bool(k.get("selected"))})
    if not packages:
        amount, basis = charged_at_signing({"required": False, "type": "fixed", "value": 0}, invoices, payment_top)
        charged.append({"package": None, "amount": amount, "basis": basis, "selected": False})

    texts = [name, intro_title, intro_html]
    for inv in invoices:
        texts.append(inv.get("description"))
        texts += [x for li in inv["lines"] for x in (li.get("service"), li.get("description"))]
    for inv in invoices:
        inv["description"] = fill(inv.get("description"))
        for li in inv["lines"]:
            li["service"], li["description"] = fill(li.get("service")), fill(li.get("description"))
    unresolved = unresolved_shortcodes(*[fill(x) for x in texts])

    view = {
        "id": p.get("id"),
        "state": p.get("state"),
        "name": name,
        "signature_rule": "all signers" if p.get("signature_requirements") == "all" else "any one signer",
        "signers": [{"email": x.get("email"), "signed": bool(x.get("signed") or x.get("signed_at")),
                     "signed_at": x.get("signed_at")} for x in p.get("signatures") or []],
        "created_at": p.get("created_at"),
        "updated_at": p.get("updated_at"),
        "expires_at": p.get("expires_at"),
        "intro": {"title": intro_title, "text": html_to_text(intro_html)} if p.get("introduction_required", True) else None,
        "invoices": invoices,
        "zero_lines": zero_lines(invoices),
        "unresolved_shortcodes": unresolved,
    }
    if len(charged) == 1:
        view["deposit"] = {k: v for k, v in deposits[0].items() if k != "package"} if deposits else None
        view["charged_at_signing"] = charged[0]["amount"]
        view["charged_at_signing_basis"] = charged[0]["basis"]
    else:
        view["deposit"] = deposits
        view["charged_at_signing"] = None
        view["charged_at_signing_by_package"] = charged
    if unresolved:
        view["missing_fields"] = missing_fields(unresolved)
    return view


# ── a custom intro from plain text (pure, unit-tested) ──────────────────────

_P = '<p><span style="font-family: Poppins;">{}</span></p>'
_BLANK = "<p><br></p>"
_HEADER_RE = re.compile(r"^[A-Z][^:\n]{0,40}:$")


def intro_text_to_html(text: str) -> str:
    """Plain text -> intro HTML in the Tax Only template's own styling. A short line ending in
    ':' is a heading, '- ' lines are bullets, a blank line is a blank line, and the bookkeeping
    disclaimer keeps the template's yellow highlight. Text is escaped, so nothing in it is markup."""
    out: list[str] = []
    bullets: list[str] = []

    def flush():
        if bullets:
            out.append("<ol>" + "".join(f'<li data-list="bullet"><span class="ql-ui"></span>'
                                        f'<span style="font-family: Poppins;">{b}</span></li>' for b in bullets) + "</ol>")
            bullets.clear()

    for raw in (text or "").strip().splitlines():
        line = raw.strip()
        esc = html_lib.escape(line, quote=False)
        if line.startswith("- "):
            bullets.append(html_lib.escape(line[2:].strip(), quote=False))
            continue
        flush()
        if not line:
            if out and out[-1] != _BLANK:
                out.append(_BLANK)
        elif line == "Summary of Services:":
            out.append(f'<p class="ql-align-justify"><strong style="font-family: Poppins; font-size: 16pt;">{esc}</strong></p>')
            out.append(_BLANK)
        elif _HEADER_RE.match(line):
            out.append(f'<p class="ql-align-justify"><span style="font-family: Poppins; font-size: 16pt;">{esc}</span></p>')
        elif line.lower().startswith("please note that any bookkeeping"):
            out.append(f'<p><strong style="background-color: rgb(255, 255, 0);"><em>{esc}</em></strong></p>')
        else:
            out.append(_P.format(esc))
    flush()
    return "".join(out)


# ── building a draft from a template (pure, unit-tested) ─────────────────────

_LINE_KEYS = ("order", "qty", "rate", "rate_type", "service_date", "service_id", "taxable", "title", "description",
              "firm_member_id", "firm_member_type")


def _unsupported(tpl: dict) -> list[str]:
    """Template parts whose create request hasn't been recorded. The tool refuses rather than
    guess their shape."""
    why = []
    pkgs = tpl.get("package_templates") or []
    if not pkgs:
        why.append("it has no packages")
    if tpl.get("proposal_template_services") or tpl.get("proposal_template_recurring_invoice_templates"):
        why.append("it has services or recurring invoices outside a package")
    for k in pkgs:
        if k.get("package_template_recurring_invoice_templates") or k.get("package_template_services"):
            why.append(f"package '{k.get('title')}' has services or recurring invoices")
        if k.get("added_tags") or k.get("removed_tags"):
            why.append(f"package '{k.get('title')}' changes account tags")
        for it in k.get("package_template_invoice_templates") or []:
            inv = it.get("invoice_template") or {}
            if inv.get("quickbooks_class") or inv.get("quickbooks_location") or inv.get("quickbooks_tax_code"):
                why.append(f"package '{k.get('title')}' has a QuickBooks class, location or tax code")
    return why


def _invoice_attributes(inv: dict) -> dict:
    lines = []
    for li in sorted(inv.get("bill_template_services") or [], key=lambda x: x.get("order") or 0):
        line = {k: li.get(k) for k in _LINE_KEYS}
        line["qty"], line["rate"] = _num(li.get("qty") or 1), _num(li.get("rate"))
        lines.append(line)
    return {
        "base_amount": 0,  # set by _retotal
        "bill_services_attributes": lines,
        "note": inv.get("note") or "",
        "description": inv.get("description"),
        "scheduled_at": inv.get("scheduled_at"),
        "tax": _num(inv.get("tax")),
        "creator_id": inv.get("creator_id"),
        "creator_type": inv.get("creator_type"),
        "quickbooks_class_attributes": None,
        "quickbooks_location_attributes": None,
        "quickbooks_tax_code_attributes": None,
        "line_items_hidden_columns": list(inv.get("line_items_hidden_columns") or []),
    }


def _retotal(inv: dict) -> None:
    inv["base_amount"] = _num(sum((money(li["rate"]) * Decimal(str(li["qty"])) for li in inv["bill_services_attributes"]),
                                  Decimal("0")))


def draft_body(tpl: dict, client_id: int, overrides: dict[str, Decimal] | None = None,
               intro_html: str | None = None, no_invoices: bool = False) -> dict:
    """The batch_create body the web app sends for "New proposal" -> this template -> Save draft
    (recorded on TC1, Dec 7 2026), with each --line override's rate set.

    The web app leaves out the template's invoices that sit outside its packages, sends the
    packages' own invoices, and saves as a draft; so does this. intro_html replaces the
    template's intro body; no_invoices drops the packages' invoices (for a fee already paid)."""
    why = _unsupported(tpl)
    if why:
        raise ToolError(BAD_ARGS, f"template '{tpl.get('name')}' can't be drafted by the tool yet: " + "; ".join(why)
                        + ". Record it with `taxdome record` first, or draft this one in TaxDome.")
    assignee = tpl.get("assignee") or {}
    packages = []
    for k in sorted(tpl.get("package_templates") or [], key=lambda x: x.get("position") or 0):
        packages.append({
            "position": k.get("position") or 0,
            "title": k.get("title"),
            "description": k.get("description") or "",
            "marketable_services": list(k.get("marketable_services") or []),
            "require_payment_info": bool(k.get("require_payment_info")),
            "label_title": k.get("label_title") or "",
            "label_enabled": bool(k.get("label_enabled")),
            "update_account_tags": bool(k.get("update_account_tags")),
            "clear_account_tags": bool(k.get("clear_account_tags")),
            "added_tags_attributes": [],
            "removed_tags_attributes": [],
            "package_invoices": [
                {"position": it.get("position") or 0, "invoice_attributes": _invoice_attributes(it.get("invoice_template") or {})}
                for it in sorted(k.get("package_template_invoice_templates") or [], key=lambda x: x.get("position") or 0)
            ],
            "package_recurring_invoices": [],
            "package_services_attributes": [],
            "line_items_hidden_columns": [],
            "deposit_required": bool(k.get("deposit_required")),
            "deposit_type": k.get("deposit_type") or "amount",
            "deposit_value": _num(k.get("deposit_value")),
        })
    if no_invoices:
        if overrides:
            raise ToolError(BAD_ARGS, "--line can't be used with --no-invoices")
        for k in packages:
            k["package_invoices"] = []
            k["require_payment_info"] = False
            k["deposit_required"] = False
    all_lines = [li for k in packages for pi in k["package_invoices"] for li in pi["invoice_attributes"]["bill_services_attributes"]]
    for service, rate in (overrides or {}).items():
        match_line(all_lines, service)["rate"] = _num(rate)
    for k in packages:
        for pi in k["package_invoices"]:
            _retotal(pi["invoice_attributes"])
    return {"proposal": {
        "name": tpl.get("proposal_name") or tpl.get("name"),
        "service_presentation_type": tpl.get("service_presentation_type"),
        "package_terms_unique": bool(tpl.get("package_terms_unique")),
        "terms_required": bool(tpl.get("terms_required")),
        "terms_title": tpl.get("terms_title"),
        "terms_body": tpl.get("terms_body"),
        "introduction_required": bool(tpl.get("introduction_required")),
        "introduction_title": tpl.get("introduction_title"),
        "introduction_body": intro_html if intro_html is not None else tpl.get("introduction_body"),
        "custom_email_message_required": bool(tpl.get("custom_email_message_required")),
        "custom_email_message": tpl.get("custom_email_message"),
        "reminder": ({"repeat_count": tpl.get("reminder_repeat_count"), "repeat_delay_days": tpl.get("reminder_repeat_delay_days")}
                     if tpl.get("reminder_required") else None),
        "expiration_days": tpl.get("expiration_days"),
        "client_ids": [client_id],
        "assignee_id": assignee.get("actor_id") or assignee.get("id"),
        "assignee_type": assignee.get("actor_type"),
        "stage_client_ids": [],
        "invoices_required": bool(tpl.get("invoices_required")) and not no_invoices,
        "payment_method_types": list(tpl.get("payment_method_types") or []),
        "line_items_hidden_columns": list(tpl.get("line_items_hidden_columns") or []),
        "pipeline_job_links_trigger_kind": None,
        "signature_requirements": tpl.get("signature_requirements"),
        "packages": packages,
        "save_as_draft": True,
        "creation_source": "save_draft",
        "use_client_rates": False,
        "proposal_bills": [],
        "proposal_recurring_invoices": [],
        "proposal_services_attributes": [],
        "require_payment_info": False,
    }}


def body_as_proposal(body: dict) -> dict:
    """The batch_create body in the shape of TaxDome's proposal detail, so proposal_view can show
    a dry run exactly as it will show the saved draft."""
    p = body["proposal"]
    return {
        "id": None, "state": "not created (dry run)", "name": p["name"], "signature_requirements": p["signature_requirements"],
        "signatures": [], "introduction_required": p["introduction_required"],
        "introduction_title": p["introduction_title"], "introduction_body": p["introduction_body"],
        "require_payment_info": p["require_payment_info"],
        "packages": [{**k, "package_invoices": [{"invoice": pi["invoice_attributes"]} for pi in k["package_invoices"]]}
                     for k in p["packages"]],
    }


_PRICE_RE = re.compile(r"(?i)\bprice\b")


def price_lines(intro_text: str | None) -> list[str]:
    """The intro's lines that state a price ("Your price: $600"), as the client reads them."""
    return [ln.lstrip("- ").strip() for ln in (intro_text or "").splitlines() if _PRICE_RE.search(ln) and "$" in ln]


def send_problems(view: dict, email_unresolved: list[str]) -> list[str]:
    """Why a proposal must not go out: a $0 line, an unfilled shortcode, or nothing charged at
    signing. Empty when it may."""
    out = [f"a $0.00 line: {z}" for z in view.get("zero_lines") or []]
    for code in [*(view.get("unresolved_shortcodes") or []), *email_unresolved]:
        out.append(f"unfilled shortcode {code}")
    charged = view.get("charged_at_signing")
    if charged is None:
        amounts = [c["amount"] for c in view.get("charged_at_signing_by_package") or []]
        if not amounts or any(money(a) == 0 for a in amounts):
            out.append("a package charges $0.00 at signing")
    elif money(charged) == 0:
        out.append("nothing is charged at signing ($0.00)")
    return out


def resolve_template(items: list[dict], ref: str) -> dict:
    ref = (ref or "").strip()
    if ref.isdigit():
        hits = [t for t in items if str(t.get("id")) == ref]
    else:
        norm = lambda x: re.sub(r"\s+", " ", (x or "").strip()).casefold()  # noqa: E731
        hits = [t for t in items if norm(t.get("name")) == norm(ref)]
    names = [t.get("name") for t in items]
    if not hits:
        raise ToolError(BAD_ARGS, f"no proposal template '{ref}'; templates: {names}", templates=names)
    if len(hits) > 1:
        raise ToolError(AMBIGUOUS, f"{len(hits)} templates named '{ref}'; use its id", templates=[template_summary(t) for t in hits])
    return hits[0]


def template_summary(t: dict) -> dict:
    packages = int(t.get("package_templates_count") or 0)
    return {
        "id": t.get("id"),
        "name": t.get("name"),
        "proposal_name": t.get("proposal_name"),
        "has_deposit": bool(t.get("has_deposits")),
        "has_packages": packages > 0,
        "packages": packages,
    }


async def list_templates(s: Session) -> list[dict]:
    return await api_pages(
        s,
        "/api/v1/firm/proposal_templates",
        "proposal_templates",
        {"q[s][]": "name asc", "includes[]": TEMPLATE_LIST_INCLUDES},
    )


async def templates(s: Session) -> dict:
    items = [template_summary(t) for t in await list_templates(s)]
    return {"ok": True, "count": len(items), "templates": items}


# ── TaxDome calls ────────────────────────────────────────────────────────────


def _check_id(proposal_id) -> int:
    if not str(proposal_id).isdigit():
        raise ToolError(BAD_ARGS, f"proposal id must be a number (from `taxdome proposals`), got {proposal_id!r}")
    return int(proposal_id)


async def load_proposal(s: Session, client: dict, proposal_id) -> dict:
    """The proposal in full, refused (not_found) when it belongs to another client."""
    pid = _check_id(proposal_id)
    body = await api(s, f"/api/v1/firm/proposals/{pid}", {"includes[]": PROPOSAL_INCLUDES})
    p = body.get("proposal") or body
    if p.get("client_id") != client["id"]:
        raise ToolError(NOT_FOUND, f"proposal {pid} does not belong to {client['code']}", client=client["code"])
    return p


async def _client_proposals(s: Session, client_id: int) -> list[dict]:
    return await api_pages(s, "/api/v1/firm/proposals", "proposals",
                           {"q[client_id_eq]": client_id, "q[s][]": "created_at desc"})


async def _account_context(s: Session, client_id: int) -> tuple[dict, dict]:
    """The account's non-sensitive custom fields by name, and its contacts' names by email."""
    from .accounts import contacts_with_access, custom_field_rows, field_definitions, load_account

    full = await load_account(s, client_id)
    rows, _ = custom_field_rows(await field_definitions(s), full.get("custom_fields"))
    names = {(c.get("email") or "").lower(): c.get("name") for c in contacts_with_access(full) if c.get("email")}
    return {r["name"]: r["value"] for r in rows}, names


async def _show(s: Session, client: dict, proposal_id, fields: dict | None = None) -> dict:
    from .accounts import field_values_by_name

    p = await load_proposal(s, client, proposal_id)
    if fields is None:
        fields = await field_values_by_name(s, client["id"])
    return proposal_view(p, fields)


async def proposal_show(s: Session, client_ref: str, proposal_id) -> dict:
    client = await get_client(s, client_ref)
    view = await _show(s, client, proposal_id)
    # TaxDome doesn't keep which template a proposal came from; name the one whose proposal
    # name matches, when exactly one does.
    hits = [t for t in await list_templates(s) if (t.get("proposal_name") or t.get("name")) == view["name"]]
    view["template"] = ({"id": hits[0].get("id"), "name": hits[0].get("name"), "matched_by": "proposal name"}
                        if len(hits) == 1 else None)
    if len(hits) > 1:
        view["template_candidates"] = [t.get("name") for t in hits]  # same proposal name; TaxDome doesn't say which
    return {"ok": True, "client": client["code"], "client_name": client["name"], "proposal": view}


async def proposal_draft(s: Session, client_ref: str, template_ref: str, line_args: list[str] | None,
                         dry_run: bool = False, allow_zero: bool = False, intro_text: str | None = None,
                         no_invoices: bool = False) -> dict:
    from .accounts import field_values_by_name

    overrides = parse_line_args(line_args)
    client = await get_client(s, client_ref)
    tpl_row = resolve_template(await list_templates(s), template_ref)
    tpl_body = await api(s, f"/api/v1/firm/proposal_templates/{tpl_row['id']}", {"includes[]": TEMPLATE_INCLUDES})
    tpl = tpl_body.get("proposal_template") or tpl_body
    body = draft_body(tpl, client["id"], overrides,
                      intro_html=intro_text_to_html(intro_text) if intro_text else None, no_invoices=no_invoices)
    fields = await field_values_by_name(s, client["id"])
    preview = proposal_view(body_as_proposal(body), fields)
    result = {
        "ok": True,
        "client": client["code"],
        "client_name": client["name"],
        "template": {"id": tpl.get("id"), "name": tpl.get("name")},
        "overrides": {k: _num(v) for k, v in overrides.items()},
        "intro_source": "custom text" if intro_text else "template",
        "invoices": "none (--no-invoices)" if no_invoices else "template's package invoices",
    }
    outside = tpl.get("proposal_template_bill_templates") or []
    if outside:
        result["note"] = (f"the template also has {len(outside)} invoice(s) outside its packages; TaxDome's New "
                          "proposal leaves those out, and so does the tool")
    zeros = preview["zero_lines"]
    if zeros and not allow_zero:
        raise ToolError(BAD_ARGS, "these invoice lines would be $0.00: " + "; ".join(zeros)
                        + '. Set each with --line "Service=Rate" (or --allow-zero if $0 is meant).',
                        zero_lines=zeros, lines=[li["service"] for inv in preview["invoices"] for li in inv["lines"]])
    if dry_run:
        preview.pop("id", None)
        return {**result, "dry_run": True, "would_create": preview,
                "message": "dry run: nothing created" + (
                    "; the draft would be refused for unfilled shortcodes" if preview["unresolved_shortcodes"] else "")}

    before = {p.get("id") for p in await _client_proposals(s, client["id"])}
    answer = await api_write(s, "POST", "/api/v1/firm/proposals/batch_create", body)
    op = (answer or {}).get("async_operation") or {}
    deadline, new = time.monotonic() + DRAFT_WAIT_SECONDS, []
    while time.monotonic() < deadline:
        await asyncio.sleep(1.5)
        new = [p for p in await _client_proposals(s, client["id"])
               if p.get("id") not in before and p.get("name") == body["proposal"]["name"]]
        if new:
            break
    if not new:
        raise ToolError(TIMEOUT, f"TaxDome accepted the draft but it hadn't appeared after {DRAFT_WAIT_SECONDS}s; "
                                 f"check `taxdome proposals {client['code']}` before trying again",
                        async_operation=op.get("id"), operation_errors=op.get("operation_errors"))
    pid = max(new, key=lambda p: p.get("created_at") or "").get("id")
    view = await _show(s, client, pid, fields)
    want = sorted((li["service"], li["amount"]) for inv in preview["invoices"] for li in inv["lines"])
    got = sorted((li["service"], li["amount"]) for inv in view["invoices"] for li in inv["lines"])
    view["template"] = result["template"]
    result.update({"created": True, "proposal_id": pid, "proposal": view,
                   "verified": view["state"] == "draft" and want == got})
    if view["unresolved_shortcodes"]:
        raise ToolError(BAD_ARGS, f"draft {pid} was saved, but these shortcodes are unfilled: "
                        + ", ".join(view["unresolved_shortcodes"])
                        + ". Fill the account's fields (set-fields), then delete this draft and draft again.",
                        proposal_id=pid, unresolved_shortcodes=view["unresolved_shortcodes"],
                        missing_fields=view.get("missing_fields", []), draft_left_in_place=True)
    return result


async def proposal_delete(s: Session, client_ref: str, proposal_id, dry_run: bool = False) -> dict:
    client = await get_client(s, client_ref)
    pid = _check_id(proposal_id)
    body = await api(s, f"/api/v1/firm/proposals/{pid}")
    p = body.get("proposal") or body
    if p.get("client_id") != client["id"]:
        raise ToolError(NOT_FOUND, f"proposal {pid} does not belong to {client['code']}", client=client["code"])
    summary = parsing.proposal_summary(p)
    summary.pop("client_id", None)
    result = {"ok": True, "client": client["code"], "client_name": client["name"], "proposal": summary}
    if p.get("state") != "draft":
        raise ToolError(REFUSED, f"proposal {pid} is '{p.get('state')}', not a draft; the tool deletes only drafts",
                        state=p.get("state"))
    if dry_run:
        return {**result, "dry_run": True, "message": f"dry run: draft {pid} would be deleted"}
    await api_write(s, "DELETE", f"/api/v1/firm/proposals/{pid}")
    left = {x.get("id") for x in await _client_proposals(s, client["id"])}
    return {**result, "deleted": True, "verified": pid not in left}


async def proposal_send(s: Session, client_ref: str, proposal_id, dry_run: bool = False) -> dict:
    """Send a draft as the draft's Send does. Refused unless it is this client's draft with no
    $0 line, no unfilled shortcode and something charged at signing."""
    client = await get_client(s, client_ref)
    p = await load_proposal(s, client, proposal_id)
    pid = p.get("id")
    if p.get("state") != "draft":
        raise ToolError(REFUSED, f"proposal {pid} is '{p.get('state')}', not a draft; only drafts are sent",
                        state=p.get("state"))
    fields, names = await _account_context(s, client["id"])
    view = proposal_view(p, fields)
    email_html = fill_field_codes(_hide_sensitive_codes(p.get("custom_email_message")), fields)
    email_unresolved = unresolved_shortcodes(email_html) if p.get("custom_email_message_required") else []
    reminder = p.get("reminder") or {}
    goes_out = {
        "proposal_id": pid,
        "name": view["name"],
        "to": [{"name": names.get((x["email"] or "").lower()), "email": x["email"]} for x in view["signers"]],
        "signature_rule": view["signature_rule"],
        "email_text": html_to_text(email_html) if p.get("custom_email_message_required") else None,
        "reminders": ({"count": reminder.get("repeat_count"), "every_days": reminder.get("repeat_delay_days")}
                      if reminder else None),
        "charged_at_signing": view["charged_at_signing"],
        "charged_at_signing_basis": view.get("charged_at_signing_basis"),
        "price_in_intro": price_lines((view.get("intro") or {}).get("text")),
        "invoices": [{"issues": i["issues"], "total": i["total"], "lines": [(li["service"], li["amount"]) for li in i["lines"]]}
                     for i in view["invoices"]],
    }
    result = {"ok": True, "client": client["code"], "client_name": client["name"], "sends_email": True,
              "recipients": [x["email"] for x in goes_out["to"]]}
    problems = send_problems(view, email_unresolved)
    if problems:
        raise ToolError(REFUSED, f"proposal {pid} can't be sent: " + "; ".join(problems), problems=problems,
                        missing_fields=missing_fields([*view["unresolved_shortcodes"], *email_unresolved]))
    if not goes_out["to"]:
        raise ToolError(REFUSED, f"proposal {pid} has no signers to send it to")
    if dry_run:
        return {**result, "dry_run": True, "would_send": goes_out,
                "message": f"dry run: nothing sent. Sending emails {len(goes_out['to'])} signer(s)"}

    await api_write(s, "POST", f"/api/v1/firm/proposals/{pid}/send_draft")
    after = await load_proposal(s, client, pid)
    return {**result, "sent": True, "proposal_id": pid, "state": after.get("state"),
            "sent_at": after.get("updated_at"),  # TaxDome keeps no separate send time
            "to": goes_out["to"], "charged_at_signing": goes_out["charged_at_signing"],
            "verified": after.get("state") not in (None, "draft")}
