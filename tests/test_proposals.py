"""proposal-show, proposal-draft and proposal-delete logic on TaxDome-shaped data.
No browser, no network. The template and proposal below are made up in the shape TaxDome
sends; they are not copied from any client."""

import asyncio
from decimal import Decimal

import pytest

from taxdome_tool import proposals as pr
from taxdome_tool.errors import ToolError

INTRO = ("<p>Prepared for: [ACCOUNT_CUSTOM_FIELD:Taxpayer Name (Legal Name)]</p>"
         "<p>Package: [ACCOUNT_CUSTOM_FIELD:Pricing Package]</p>"
         "<p>Your price: $[ACCOUNT_CUSTOM_FIELD:Tax Return Revenue]</p>")
FIELDS = {"Taxpayer Name (Legal Name)": "Doe, Jane", "Pricing Package": "Family ($500)", "Tax Return Revenue": "500"}


def line(title, rate, order=1, qty=1.0):
    return {"service_id": 1, "qty": qty, "rate": rate, "rate_type": "item", "title": title, "taxable": False,
            "order": order, "description": title, "service_date": None, "firm_member_id": None,
            "firm_member_type": None}


def template(lines=None, **extra):
    return {
        "id": 7, "name": "Individual & Family Proposal", "proposal_name": "Tax Return Proposal",
        "service_presentation_type": "unpackaged", "package_terms_unique": False,
        "signature_requirements": "one", "terms_required": True, "terms_title": "Engagement letter",
        "terms_body": "<p>terms</p>", "introduction_required": True, "introduction_title": "Proposal Overview",
        "introduction_body": INTRO, "custom_email_message_required": True, "custom_email_message": "<p>Hello</p>",
        "invoices_required": True, "require_payment_info": True, "payment_method_types": ["credit_card", "ach"],
        "line_items_hidden_columns": [], "expiration_days": None, "reminder_required": True,
        "reminder_repeat_count": 3, "reminder_repeat_delay_days": 3,
        "assignee": {"id": 5, "actor_id": 5, "actor_type": "Owner"},
        "package_templates": [{
            "position": 0, "title": "Tax Only", "description": "", "marketable_services": [],
            "require_payment_info": True, "label_title": "", "label_enabled": False,
            "update_account_tags": False, "clear_account_tags": False, "deposit_required": False,
            "deposit_type": "amount", "deposit_value": 0.0, "added_tags": [], "removed_tags": [],
            "package_template_recurring_invoice_templates": [], "package_template_services": [],
            "package_template_invoice_templates": [{"position": 0, "invoice_template": {
                "description": "50% deposit", "note": "", "scheduled_at": None, "tax": 0.0,
                "creator_id": 5, "creator_type": "Owner", "line_items_hidden_columns": [],
                "bill_template_services": lines if lines is not None else [line("Tax Return Deposit", 0.0)],
            }}],
        }],
        "proposal_template_bill_templates": [{"bill_template": {"base_amount": 500.0}}],
        "proposal_template_services": [], "proposal_template_recurring_invoice_templates": [],
        **extra,
    }


def preview(body, fields=FIELDS):
    return pr.proposal_view(pr.body_as_proposal(body), fields)


# ── draft body ───────────────────────────────────────────────────────────────


def test_draft_body_is_the_web_apps_save_draft_request():
    p = pr.draft_body(template(), 42, {"Tax Return Deposit": Decimal("400.00")})["proposal"]
    assert p["save_as_draft"] is True and p["creation_source"] == "save_draft"
    assert p["client_ids"] == [42] and p["assignee_id"] == 5 and p["assignee_type"] == "Owner"
    assert p["name"] == "Tax Return Proposal" and p["introduction_body"] == INTRO
    assert p["reminder"] == {"repeat_count": 3, "repeat_delay_days": 3}
    assert p["proposal_bills"] == []  # invoices outside the packages are left out, as the web app does
    inv = p["packages"][0]["package_invoices"][0]["invoice_attributes"]
    assert inv["bill_services_attributes"][0]["rate"] == 400.0 and inv["base_amount"] == 400.0
    assert inv["bill_services_attributes"][0]["title"] == "Tax Return Deposit"


def test_override_must_name_exactly_one_line():
    with pytest.raises(ToolError) as e:
        pr.draft_body(template(), 42, {"Nope": Decimal("1")})
    assert e.value.code == "bad_args" and "Tax Return Deposit" in e.value.message
    twice = template([line("Prep", 0.0, 1), line("Prep", 0.0, 2)])
    with pytest.raises(ToolError):
        pr.draft_body(twice, 42, {"Prep": Decimal("1")})


def test_unrecorded_template_shapes_are_refused():
    with pytest.raises(ToolError) as e:
        pr.draft_body(template(package_templates=[]), 42)
    assert "no packages" in e.value.message


def test_zero_line_guard():
    assert preview(pr.draft_body(template(), 42))["zero_lines"] == ["invoice 1: Tax Return Deposit"]
    assert preview(pr.draft_body(template(), 42, {"Tax Return Deposit": Decimal("400.0")}))["zero_lines"] == []


def test_resolve_template():
    items = [{"id": 7, "name": "Individual & Family Proposal"}, {"id": 8, "name": "Tax Only"}]
    assert pr.resolve_template(items, "7")["id"] == 7
    assert pr.resolve_template(items, " individual  & family proposal ")["id"] == 7
    with pytest.raises(ToolError) as e:
        pr.resolve_template(items, "Nope")
    assert e.value.code == "bad_args" and "Tax Only" in e.value.message
    with pytest.raises(ToolError) as e:
        pr.resolve_template(items + [{"id": 9, "name": "Tax Only"}], "Tax Only")
    assert e.value.code == "ambiguous"


# ── proposal view ────────────────────────────────────────────────────────────


def proposal(state="draft", deposit=None, scheduled_at=None, pay=True, rate=400.0, intro=INTRO):
    pkg = {"title": "Tax Only", "position": 0, "selected": False, "require_payment_info": pay,
           "deposit_required": False, "deposit_type": "amount", "deposit_value": 0.0, "deposit_amount": None,
           "package_invoices": [{"invoice": {"scheduled_at": scheduled_at, "tax": 0.0, "description": "50% deposit",
                                             "bill_services": [{**line("Tax Return Deposit", rate), "qty": 1.0}]}}]}
    if deposit:
        pkg.update(deposit)
    return {"id": 11, "state": state, "client_id": 42, "name": "Tax Return Proposal",
            "name_with_shortcodes": "Tax Return Proposal", "signature_requirements": "one",
            "signatures": [{"email": "a@example.com", "signed": False, "signed_at": None},
                           {"email": "b@example.com", "signed": False, "signed_at": None}],
            "introduction_required": True, "introduction_title": "Proposal Overview", "introduction_body": intro,
            "require_payment_info": True, "packages": [pkg], "proposal_bills": [], "proposal_recurring_invoices": []}


def test_view_fills_the_intro_and_reports_the_charge_at_signing():
    v = pr.proposal_view(proposal(), FIELDS)
    assert "Your price: $500" in v["intro"]["text"] and "Package: Family ($500)" in v["intro"]["text"]
    assert v["unresolved_shortcodes"] == [] and v["signature_rule"] == "any one signer"
    assert [s["email"] for s in v["signers"]] == ["a@example.com", "b@example.com"]
    inv = v["invoices"][0]
    assert inv["issues"] == "on acceptance" and inv["total"] == 400.0 and inv["kind"] == "one-time"
    assert inv["lines"] == [{"service": "Tax Return Deposit", "description": "Tax Return Deposit",
                             "rate": 400.0, "qty": 1, "amount": 400.0}]
    assert v["charged_at_signing"] == 400.0
    assert v["deposit"] == {"required": False, "type": "fixed", "value": 0}


def test_blank_field_is_an_unresolved_shortcode_naming_the_field():
    v = pr.proposal_view(proposal(), {**FIELDS, "Tax Return Revenue": None})
    assert v["unresolved_shortcodes"] == ["[ACCOUNT_CUSTOM_FIELD:Tax Return Revenue]"]
    assert v["missing_fields"] == ["Tax Return Revenue"]


def test_leftover_placeholder_is_reported():
    v = pr.proposal_view(proposal(intro=INTRO + "<p>[embed video here]</p>"), FIELDS)
    assert v["unresolved_shortcodes"] == ["[embed video here]"]


def test_sensitive_shortcode_is_never_filled_or_named():
    v = pr.proposal_view(proposal(intro="<p>[ACCOUNT_CUSTOM_FIELD:Spouse SSN]</p>"), {"Spouse SSN": "123-45-6789"})
    assert "123-45-6789" not in v["intro"]["text"] and "SSN" not in str(v)


def test_charge_at_signing_cases():
    assert pr.proposal_view(proposal(scheduled_at="2027-04-15"), FIELDS)["charged_at_signing"] == 0
    assert pr.proposal_view(proposal(pay=False), FIELDS)["charged_at_signing"] == 0
    fixed = {"deposit_required": True, "deposit_type": "amount", "deposit_value": 200.0}
    assert pr.proposal_view(proposal(deposit=fixed), FIELDS)["charged_at_signing"] == 200
    pct = {"deposit_required": True, "deposit_type": "percent", "deposit_value": 50.0}
    v = pr.proposal_view(proposal(deposit=pct), FIELDS)
    assert v["charged_at_signing"] == 200.0 and v["deposit"]["type"] == "percent"
    theirs = {**pct, "deposit_amount": 300.0}
    assert pr.proposal_view(proposal(deposit=theirs), FIELDS)["charged_at_signing"] == 300


# ── commands, with TaxDome faked ─────────────────────────────────────────────


class Fake:
    def __init__(self, monkeypatch, detail=None):
        self.writes, self.listed = [], [[], [{"id": 11, "name": "Tax Return Proposal", "created_at": "x"}]]
        self.detail = detail or proposal()
        for name in ("get_client", "api", "api_write", "list_templates", "_client_proposals"):
            monkeypatch.setattr(pr, name, getattr(self, name))
        from taxdome_tool import accounts
        monkeypatch.setattr(accounts, "field_values_by_name", self.fields)
        monkeypatch.setattr(pr.asyncio, "sleep", self.no_sleep)

    async def no_sleep(self, _):
        return None

    async def get_client(self, s, ref):
        return {"code": "TC1", "name": "Test Account", "id": 42}

    async def fields(self, s, client_id):
        return FIELDS

    async def list_templates(self, s):
        return [{"id": 7, "name": "Individual & Family Proposal", "proposal_name": "Tax Return Proposal"}]

    async def api(self, s, path, params=None):
        if "proposal_templates/7" in path:
            return {"proposal_template": template()}
        return {"proposal": self.detail}

    async def api_write(self, s, method, path, body=None):
        self.writes.append((method, path))
        if path.endswith("/send_draft"):
            self.detail = {**self.detail, "state": "created", "updated_at": "2026-12-07T15:27:05-05:00"}
        return {"async_operation": {"id": 1}} if method == "POST" else {}

    async def _client_proposals(self, s, client_id):
        return self.listed.pop(0) if len(self.listed) > 1 else self.listed[0]


def run(coro):
    return asyncio.run(coro)


def test_draft_refuses_a_zero_line_before_writing(monkeypatch):
    f = Fake(monkeypatch)
    with pytest.raises(ToolError) as e:
        run(pr.proposal_draft(None, "TC1", "Individual & Family Proposal", []))
    assert e.value.code == "bad_args" and "Tax Return Deposit" in e.value.message and f.writes == []


def test_draft_dry_run_creates_nothing(monkeypatch):
    f = Fake(monkeypatch)
    r = run(pr.proposal_draft(None, "TC1", "7", ["Tax Return Deposit=400.00"], dry_run=True))
    assert r["dry_run"] is True and f.writes == []
    assert r["would_create"]["charged_at_signing"] == 400.0 and "note" in r
    r = run(pr.proposal_draft(None, "TC1", "7", [], dry_run=True, allow_zero=True))
    assert r["would_create"]["zero_lines"] == ["invoice 1: Tax Return Deposit"]


def test_draft_saves_waits_and_reads_back(monkeypatch):
    f = Fake(monkeypatch)
    r = run(pr.proposal_draft(None, "TC1", "7", ["Tax Return Deposit=400.00"]))
    assert f.writes == [("POST", "/api/v1/firm/proposals/batch_create")]
    assert r["proposal_id"] == 11 and r["verified"] is True and r["proposal"]["state"] == "draft"


def test_draft_with_unfilled_shortcode_fails_and_leaves_the_draft(monkeypatch):
    f = Fake(monkeypatch)

    async def blank(s, client_id):
        return {**FIELDS, "Pricing Package": ""}
    from taxdome_tool import accounts
    monkeypatch.setattr(accounts, "field_values_by_name", blank)
    with pytest.raises(ToolError) as e:
        run(pr.proposal_draft(None, "TC1", "7", ["Tax Return Deposit=400.00"]))
    assert e.value.details["missing_fields"] == ["Pricing Package"] and e.value.details["proposal_id"] == 11
    assert f.writes == [("POST", "/api/v1/firm/proposals/batch_create")]


@pytest.mark.parametrize("state", ["created", "sent", "signed", "viewed", "archived"])
def test_delete_refuses_anything_but_a_draft(monkeypatch, state):
    f = Fake(monkeypatch, detail=proposal(state=state))
    with pytest.raises(ToolError) as e:
        run(pr.proposal_delete(None, "TC1", "11"))
    assert e.value.code == "refused" and f.writes == []


def test_delete_refuses_another_clients_proposal(monkeypatch):
    f = Fake(monkeypatch, detail={**proposal(), "client_id": 999})
    with pytest.raises(ToolError) as e:
        run(pr.proposal_delete(None, "TC1", "11"))
    assert e.value.code == "not_found" and f.writes == []


def test_delete_a_draft_and_confirm_it_is_gone(monkeypatch):
    f = Fake(monkeypatch)
    f.listed = [[]]
    assert run(pr.proposal_delete(None, "TC1", "11", dry_run=True))["dry_run"] is True and f.writes == []
    r = run(pr.proposal_delete(None, "TC1", "11"))
    assert f.writes == [("DELETE", "/api/v1/firm/proposals/11")] and r["verified"] is True


def test_parse_line_args():
    assert pr.parse_line_args(["Tax Return Deposit=$1,400.00", "A=B=2"]) == {
        "Tax Return Deposit": Decimal("1400.00"), "A=B": Decimal("2.00")}
    for bad in (["no equals"], ["X=abc"], ["X=-5"]):
        with pytest.raises(ToolError):
            pr.parse_line_args(bad)


# ── proposal-send ────────────────────────────────────────────────────────────

NAMES = {"a@example.com": "Ann Example", "b@example.com": "Bob Example"}


def sendable(**kw):
    return {**proposal(**{k: v for k, v in kw.items() if k in ("state", "rate", "intro", "pay")}),
            "custom_email_message_required": True,
            "custom_email_message": kw.get("email", "<p>Hello,</p><p>Please review and sign.</p>"),
            "reminder": {"repeat_count": 3, "repeat_delay_days": 3}}


@pytest.fixture
def send_fake(monkeypatch):
    def make(detail):
        f = Fake(monkeypatch, detail=detail)

        async def ctx(s, client_id):
            return FIELDS, NAMES
        monkeypatch.setattr(pr, "_account_context", ctx)
        return f
    return make


def test_price_lines():
    assert pr.price_lines("Package: Family\n- Your price: $500\nHow Pricing Works\nthe price is adjusted") == ["Your price: $500"]


def test_send_dry_run_shows_what_goes_out_and_sends_nothing(send_fake):
    f = send_fake(sendable())
    r = run(pr.proposal_send(None, "TC1", "11", dry_run=True))
    w = r["would_send"]
    assert f.writes == [] and r["dry_run"] is True
    assert w["to"] == [{"name": "Ann Example", "email": "a@example.com"}, {"name": "Bob Example", "email": "b@example.com"}]
    assert w["email_text"] == "Hello,\nPlease review and sign."
    assert w["charged_at_signing"] == 400.0 and w["price_in_intro"] == ["Your price: $500"]
    assert w["reminders"] == {"count": 3, "every_days": 3}


def test_send_posts_send_draft_and_reads_back(send_fake):
    f = send_fake(sendable())
    r = run(pr.proposal_send(None, "TC1", "11"))
    assert f.writes == [("POST", "/api/v1/firm/proposals/11/send_draft")]
    assert r["sent"] is True and r["state"] == "created" and r["verified"] is True and r["sent_at"]


@pytest.mark.parametrize("detail, why", [
    (sendable(state="created"), "not a draft"),
    ({**sendable(), "client_id": 999}, "does not belong"),
    (sendable(rate=0.0), "$0.00 line"),
    (sendable(intro="<p>[embed video here]</p>"), "[embed video here]"),
    (sendable(email="<p>Hi [ACCOUNT_CUSTOM_FIELD:Nickname]</p>"), "Nickname"),
    (sendable(pay=False), "nothing is charged at signing"),
])
def test_send_refusals_write_nothing(send_fake, detail, why):
    f = send_fake(detail)
    with pytest.raises(ToolError) as e:
        run(pr.proposal_send(None, "TC1", "11", dry_run=True))
    assert why in e.value.message and f.writes == []
    with pytest.raises(ToolError):
        run(pr.proposal_send(None, "TC1", "11"))
    assert f.writes == []
