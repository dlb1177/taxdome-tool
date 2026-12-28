"""contact-create/-update/-link/-unlink/-delete and request-delete. No browser, no network;
made-up people only. Bodies are held to the shapes recorded on TC1 on Dec 17, 2026."""

import asyncio

import pytest

from taxdome_tool import client_requests as cr
from taxdome_tool import contact_writes as cw
from taxdome_tool.errors import ToolError
from taxdome_tool.intake import contact_body, parse_phone


def run(coro):
    return asyncio.run(coro)


def contact(**kw):
    c = {
        "id": 500, "contact_name": "Example, Pat", "full_name": "Pat Example", "first_name": "Pat",
        "middle_name": None, "last_name": "Example", "email": "pat@example.com", "emails": ["pat@example.com"],
        "custom_email_fields": [{"id": 5001, "value": "pat@example.com"}], "street_address": "1 Main St",
        "city": "Edina", "province": "MN", "zip": "55424", "ssn": "x", "custom_fields": [], "tags": [{"id": 4, "name": "Prospect"}],
        "phone_number_options": [{"id": 81, "primary": True, "phone_number": {
            "id": 57, "value": "16125550100", "country_attributes": {"iso_code": "US", "phone_code": "1"}}}],
        "family_members": [{"id": 9, "client_id": 77, "contact_id": 500, "client": {"code": "EP1", "account_name": "Example, Pat"}}],
    }
    c.update(kw)
    return c


def account(**kw):
    a = {
        "id": 77,
        "family_members": [
            {"id": 20, "contact_id": 501, "mailbox_synced_email_field_ids": [3]},
            {"id": 10, "contact_id": 500, "mailbox_synced_email_field_ids": []},
        ],
        "client_users": [
            {"id": 1, "notifications_enabled": True, "user": {"email": "pat@example.com"}},
            {"id": 2, "notifications_enabled": False, "user": {"email": "sam@example.com"}},
            {"id": 3, "notifications_enabled": False, "user": {"email": None}},
        ],
    }
    a.update(kw)
    return a


# ── pure helpers ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("text, want", [
    ("612-555-0142", "16125550142"), ("(612) 555-0142", "16125550142"), ("+1 612 555 0142", "16125550142"),
    ("1.612.555.0142", "16125550142"),
])
def test_parse_phone(text, want):
    assert parse_phone(text) == want


@pytest.mark.parametrize("bad", ["555-0142", "+44 20 7946 0000", "612-555-014x", ""])
def test_parse_phone_refuses_non_us(bad):
    with pytest.raises(ToolError):
        parse_phone(bad)


def test_new_contact_body_is_the_recorded_shape():
    b = contact_body({"first_name": "ZZ", "last_name": "Phase1 Test", "email": "zz@example.com", "phone": "16125550142",
                      "street_address": "1 Test Street", "city": "Minneapolis", "province": "MN", "zip": "55401"}, 5001)
    assert b == {"contact": {
        "custom_email_fields": [{"id": 5001, "kind": "email", "value": "zz@example.com"}],
        "first_name": "ZZ", "contact_name": "Phase1 Test, ZZ", "last_name": "Phase1 Test", "custom_fields": [],
        "client_ids": [],
        "phone_number_options": [{"primary": True, "phone_number": {
            "value": "16125550142", "country_attributes": {"iso_code": "US", "phone_code": "1"}}}],
        "street_address": "1 Test Street", "city": "Minneapolis", "province": "MN", "zip": "55401"}}


def test_links_body_adds_keeps_order_and_echoes_logins():
    b = cw.links_body(account(), add=600)["client"]
    assert b["family_members"] == [{"contact_id": 500, "mailbox_synced_email_field_ids": []},
                                   {"contact_id": 501, "mailbox_synced_email_field_ids": [3]},
                                   {"contact_id": 600, "mailbox_synced_email_field_ids": []}]
    assert b["users_attributes"] == [{"email": "pat@example.com", "client_user": {"notifications_enabled": True}},
                                     {"email": "sam@example.com", "client_user": {"notifications_enabled": False}}]


def test_links_body_unlink_leaves_only_that_contact_out():
    b = cw.links_body(account(), remove=501)["client"]
    assert [f["contact_id"] for f in b["family_members"]] == [500]
    assert len(b["users_attributes"]) == 2
    assert [f["contact_id"] for f in cw.links_body(account(), add=500)["client"]["family_members"]] == [500, 501]


def test_contact_view_never_carries_ssn():
    v = cw.contact_view(contact())
    assert "ssn" not in v and v["phone"] == "+1 612-555-0100" and v["accounts"] == [{"code": "EP1", "name": "Example, Pat"}]


def test_plan_update_lists_only_real_changes():
    plan = cw.plan_update(contact(), {"phone": "612-555-0199", "city": "Edina", "zip": "", "first_name": None})
    assert plan == [{"field": "phone", "before": "16125550100", "after": "16125550199"},
                    {"field": "zip", "before": "55424", "after": None}]
    assert cw.plan_update(contact(), {"email": "PAT@example.com"}) == []


@pytest.mark.parametrize("changes, why", [
    ({}, "at least one field"),
    ({"email": ""}, "removing a contact's email"),
    ({"phone": ""}, "removing a phone"),
    ({"phone": "555-0100"}, "10-digit"),
    ({"email": "nope"}, "doesn't look like"),
    ({"first_name": "", "last_name": ""}, "first or last name"),
])
def test_plan_update_refusals(changes, why):
    with pytest.raises(ToolError) as e:
        cw.plan_update(contact(), changes)
    assert why in e.value.message


def test_update_body_echoes_the_contact_without_ssn():
    c = contact()
    plan = cw.plan_update(c, {"phone": "612-555-0199", "last_name": "Sample", "email": "pat2@example.com"})
    b = cw.update_body(c, plan)["contact"]
    assert "ssn" not in b
    assert b["phone_number_options"] == [{"id": 81, "primary": True, "phone_number": {
        "id": 57, "value": "16125550199", "country_attributes": {"iso_code": "US", "phone_code": "1"}}}]
    assert b["custom_email_fields"] == [{"id": 5001, "value": "pat2@example.com"}] and b["email"] == "pat2@example.com"
    assert b["contact_name"] == "Sample, Pat"  # followed the parts, as the form does
    assert b["tag_ids"] == [4] and b["client_ids"] == [77]
    assert b["street_address"] == "1 Main St" and c["phone_number_options"][0]["phone_number"]["value"] == "16125550100"


def test_update_body_keeps_a_custom_display_name():
    c = contact(contact_name="Pat (Patricia) Example")
    b = cw.update_body(c, cw.plan_update(c, {"last_name": "Sample"}))["contact"]
    assert b["contact_name"] == "Pat (Patricia) Example"


def test_update_body_adds_a_first_phone():
    c = contact(phone_number_options=[])
    b = cw.update_body(c, cw.plan_update(c, {"phone": "6125550142"}))["contact"]
    assert b["phone_number_options"] == [{"primary": True, "phone_number": {
        "value": "16125550142", "country_attributes": {"iso_code": "US", "phone_code": "1"}}}]


# ── flows against a fake TaxDome ─────────────────────────────────────────────


class Fake:
    def __init__(self, monkeypatch, contacts=None, acct=None):
        self.writes = []
        self.contacts = {c["id"]: c for c in (contacts or [contact()])}
        self.acct = acct or account()
        for name in ("api_write", "load_account", "get_client", "api", "_contacts_by_email", "_email_field_id"):
            monkeypatch.setattr(cw, name, getattr(self, name))
        monkeypatch.setattr(cw, "SEARCH_LAG_SECONDS", 0)

    async def get_client(self, s, ref):
        return {"code": "EP1", "name": "Example, Pat", "id": 77}

    async def _contacts_by_email(self, s, email):
        return [{"id": c["id"], "contact_name": c["contact_name"], "clients": []}
                for c in self.contacts.values() if c.get("email") == email]

    async def _email_field_id(self, s):
        return 5001

    async def load_account(self, s, cid):
        return self.acct

    async def api(self, s, path, params=None):
        if path.startswith("/api/v1/firm/contacts/"):
            cid = int(path.rsplit("/", 1)[1])
            if cid not in self.contacts:
                raise ToolError("not_found", "gone")
            return {"contact": self.contacts[cid]}
        if "contact_custom_fields" in path:
            return {"contact_custom_fields": [{"id": 1, "name": "Referral Source"}]}
        raise AssertionError(path)

    async def api_write(self, s, method, path, body=None, params=None):
        self.writes.append((method, path, body))
        if path == "/api/v1/firm/contacts":
            c = body["contact"]
            new = {**c, "id": 600, "email": (c["custom_email_fields"] or [{}])[0].get("value"), "family_members": []}
            self.contacts[600] = new
            return {"contact": {"id": 600}}
        if path == "/api/v1/clients/77":
            fms = body["client"]["family_members"]
            self.acct = {**self.acct, "family_members": [{"id": 100 + n, **f} for n, f in enumerate(fms)]}
            for c in self.contacts.values():
                c["family_members"] = [{"client_id": 77, "client": {"code": "EP1"}}] if c["id"] in {f["contact_id"] for f in fms} else []
            return {}
        if path.startswith("/api/v1/firm/contacts/") and method == "PATCH":
            cid = int(path.rsplit("/", 1)[1])
            new = {**self.contacts[cid], **body["contact"]}
            self.contacts[cid] = new
            return {"contact": new}
        if path.endswith("batch_destroy"):
            for cid in body["contact_ids"]:
                self.contacts.pop(cid, None)
            return {"async_operation": {"status": "await"}}
        raise AssertionError(path)


def test_contact_create_refuses_an_existing_email(monkeypatch):
    Fake(monkeypatch)
    with pytest.raises(ToolError) as e:
        run(cw.contact_create(None, {"first_name": "Pat", "email": "PAT@example.com"}))
    assert e.value.code == "refused" and "contact-link" in e.value.message


def test_contact_create_then_link(monkeypatch):
    f = Fake(monkeypatch)
    dry = run(cw.contact_create(None, {"first_name": "Sam", "last_name": "Example", "email": "sam2@example.com",
                                       "phone": "612 555 0142"}, ["EP1"], dry_run=True))
    assert dry["would_create"]["phone"] == "+1 612-555-0142" and dry["would_create"]["link_to"] == ["EP1"]
    assert dry["sends_email"] is False and f.writes == []
    r = run(cw.contact_create(None, {"first_name": "Sam", "last_name": "Example", "email": "sam2@example.com",
                                     "phone": "612 555 0142"}, ["EP1"]))
    assert [w[:2] for w in f.writes] == [("POST", "/api/v1/firm/contacts"), ("PATCH", "/api/v1/clients/77")]
    assert [m["contact_id"] for m in f.writes[1][2]["client"]["family_members"]] == [500, 501, 600]
    assert r["verified"] is True, r.get("problems")


def test_contact_unlink_refuses_a_contact_with_login(monkeypatch):
    Fake(monkeypatch)
    with pytest.raises(ToolError) as e:
        run(cw.contact_link(None, "pat@example.com", "EP1", unlink=True))
    assert e.value.code == "refused" and "portal-access" in e.value.message


def test_contact_link_is_a_no_op_when_already_linked(monkeypatch):
    f = Fake(monkeypatch)
    r = run(cw.contact_link(None, "pat@example.com", "EP1"))
    assert r["changed"] is False and f.writes == []


def test_contact_unlink_then_delete(monkeypatch):
    c = contact(id=501, email="lee@example.com", emails=["lee@example.com"], contact_name="Example, Lee",
                custom_email_fields=[{"id": 5001, "value": "lee@example.com"}])
    f = Fake(monkeypatch, contacts=[c])
    with pytest.raises(ToolError) as e:
        run(cw.contact_delete(None, "lee@example.com"))
    assert "unlink it first" in e.value.message
    r = run(cw.contact_link(None, "lee@example.com", "EP1", unlink=True))
    assert r["verified"] is True and [m["contact_id"] for m in f.writes[0][2]["client"]["family_members"]] == [500]
    r = run(cw.contact_delete(None, "lee@example.com"))
    assert f.writes[-1] == ("POST", "/api/v1/firm/contacts/batch_destroy", {"contact_ids": [501]})
    assert r["verified"] is True


def test_contact_update_reads_back(monkeypatch):
    f = Fake(monkeypatch)
    dry = run(cw.contact_update(None, "pat@example.com", {"phone": "612-555-0199"}, dry_run=True))
    assert dry["changes"] == [{"field": "phone", "before": "+1 612-555-0100", "after": "+1 612-555-0199"}]
    r = run(cw.contact_update(None, "pat@example.com", {"phone": "612-555-0199"}))
    assert f.writes[0][0] == "PATCH" and "ssn" not in f.writes[0][2]["contact"]
    assert r["verified"] is True and r["changes"][0]["after"] == "+1 612-555-0199"


def test_contact_update_refuses_changing_a_login_email(monkeypatch):
    Fake(monkeypatch)
    with pytest.raises(ToolError) as e:
        run(cw.contact_update(None, "pat@example.com", {"email": "pat.new@example.com"}))
    assert "portal login" in e.value.message


# ── request-delete ───────────────────────────────────────────────────────────


def a_request(files=0):
    docs = [{"document": {"name": f"w2-{n}.pdf"}} for n in range(files)]
    return {"id": 9, "name": "Docs", "state": "in_progress" if files else "pending", "questions_count": 1,
            "completed_questions_count": 1 if files else 0,
            "questions": [{"id": 1, "order": 1, "fields": [{"field_documents": docs}]}]}


def req_fake(monkeypatch, r):
    writes, live = [], [r]

    async def get_client(s, ref):
        return {"code": "EP1", "name": "Example, Pat", "id": 77}

    async def client_requests(s, cid):
        return list(live)

    async def api_write(s, method, path, body=None, params=None):
        writes.append((method, path, body))
        live.clear()
        return {}

    monkeypatch.setattr(cr, "get_client", get_client)
    monkeypatch.setattr(cr, "client_requests", client_requests)
    monkeypatch.setattr(cr, "api_write", api_write)
    return writes


def test_request_delete_refuses_uploads_without_force(monkeypatch):
    writes = req_fake(monkeypatch, a_request(files=2))
    with pytest.raises(ToolError) as e:
        run(cr.request_delete(None, "EP1", "9"))
    assert e.value.code == "refused" and "2 file(s)" in e.value.message and writes == []
    r = run(cr.request_delete(None, "EP1", "9", force=True))
    assert writes == [("DELETE", "/api/v1/clients/77/data_requests/9", None)] and r["verified"] is True


def test_request_delete_dry_run_then_delete(monkeypatch):
    writes = req_fake(monkeypatch, a_request())
    d = run(cr.request_delete(None, "EP1", "9", dry_run=True))
    assert d["dry_run"] is True and d["request"]["files_uploaded"] == 0 and writes == []
    r = run(cr.request_delete(None, "EP1", "9"))
    assert r["deleted"] is True and r["sends_email"] is False
