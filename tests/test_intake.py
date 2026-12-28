"""create-account and portal-access checks. No browser, no network; made-up people only."""

import asyncio

import pytest

from taxdome_tool import intake as i
from taxdome_tool.errors import ToolError


def test_parse_contact_arg():
    c = i.parse_contact_arg("First=Pat; last name=Example ;Email=Pat@Example.com;Phone=(612) 555-0100;Middle=;City=Edina")
    assert c == {"first_name": "Pat", "last_name": "Example", "email": "pat@example.com", "phone": "16125550100",
                 "city": "Edina"}


@pytest.mark.parametrize("bad, why", [
    ("First=Pat;SSN=123456789", "sensitive"),
    ("First=Pat;DOB=1/1/1980", "sensitive"),
    ("First=Pat;Bank=Chase", "sensitive"),
    ("First=Pat;Nickname=P", "isn't one the tool takes"),
    ("Email=pat@example.com", "at least First or Last"),
    ("First=Pat;Email=not-an-email", "doesn't look like"),
    ("First Pat", "Key=Value"),
    ("First=Pat;Phone=555-0100", "10-digit US number"),
    ("First=Pat;Phone=+44 20 7946 0000", "10-digit US number"),
])
def test_parse_contact_arg_refusals(bad, why):
    with pytest.raises(ToolError) as e:
        i.parse_contact_arg(bad)
    assert why in e.value.message and "123456789" not in e.value.message


def test_exact_email_matches_ignore_partial_hits_and_deleted_contacts():
    found = [
        {"id": 1, "email": "pat@example.com.au"},
        {"id": 2, "email": None, "emails": ["PAT@example.com"]},
        {"id": 3, "email": "pat@example.com", "deleted_at": "2026-01-01"},
        {"id": 4, "custom_email_fields": [{"value": "pat@example.com"}]},
    ]
    assert [c["id"] for c in i.exact_email_matches(found, "Pat@Example.com")] == [2, 4]


def test_same_name_accounts():
    clients = [{"name": "Sample, Alex"}, {"name": "Sample, Alexander"}]
    assert i.same_name_accounts(clients, "  sample,   ALEX ") == [{"name": "Sample, Alex"}]


def test_resolve_tags():
    tags = [{"id": 1, "name": "Prospect"}, {"id": 2, "name": "New client"}]
    assert i.resolve_tags(tags, ["prospect", "Prospect", "New client"]) == [{"id": 1, "name": "Prospect"}, {"id": 2, "name": "New client"}]
    with pytest.raises(ToolError) as e:
        i.resolve_tags(tags, ["Nope"])
    assert "Prospect" in e.value.message


CONTACTS = [{"name": "Pat Example", "email": "pat@example.com", "login": False, "notify": False},
            {"name": "Sam Example", "email": "sam@example.com", "login": True, "notify": True}]


def test_plan_access_login_on_sends_an_invite():
    p = i.plan_access(CONTACTS, "PAT@example.com", True, True)
    assert p["before"] == {"login": False, "notify": False} and p["after"] == {"login": True, "notify": True}
    assert p["sends_invite"] is True


def test_plan_access_login_off_turns_notify_off_too():
    p = i.plan_access(CONTACTS, "sam@example.com", False, None)
    assert p["after"] == {"login": False, "notify": False} and p["sends_invite"] is False


def test_plan_access_refusals():
    with pytest.raises(ToolError) as e:
        i.plan_access(CONTACTS, "nobody@example.com", True, None)
    assert e.value.code == "not_found"
    with pytest.raises(ToolError):
        i.plan_access(CONTACTS, "pat@example.com", None, None)
    with pytest.raises(ToolError):
        i.plan_access(CONTACTS, "pat@example.com", None, True)  # notify without a login


def test_on_off():
    assert i.on_off("ON", "login") is True and i.on_off("off", "login") is False and i.on_off(None, "x") is None
    with pytest.raises(ToolError):
        i.on_off("maybe", "login")


# ── create-account with TaxDome faked ────────────────────────────────────────


class Fake:
    def __init__(self, monkeypatch, clients=(), contacts=()):
        self.clients, self.contacts = list(clients), list(contacts)
        monkeypatch.setattr(i, "search_clients", self.search_clients)
        monkeypatch.setattr(i, "api_pages", self.api_pages)
        monkeypatch.setattr(i, "api", self.api)
        monkeypatch.setattr(i, "field_definitions", self.field_definitions)

    async def search_clients(self, s, q):
        return self.clients

    async def api_pages(self, s, path, key, params):
        return [c for c in self.contacts if params["q[search_text]"].lower() in str(c).lower()]

    async def api(self, s, path, params=None):
        return {"tags": [{"id": 1, "name": "Prospect"}]}

    async def field_definitions(self, s):
        return [{"id": 9, "name": "Return Type", "kind": "dropdown", "options": ["1040", "1065"]}]


def run(coro):
    return asyncio.run(coro)


def test_create_account_dry_run_links_existing_contacts(monkeypatch):
    Fake(monkeypatch, contacts=[{"id": 5, "contact_name": "Example, Pat", "email": "pat@example.com",
                                 "clients": [{"code": "EP1"}]}])
    r = run(i.create_account(None, "Example, Pat", "Individual", ["First=Pat;Last=Example;Email=pat@example.com",
                                                                  "First=Sam;Last=Example;Email=sam@example.com"],
                             ["prospect"], ["Return Type=1040"], dry_run=True))
    w = r["would_create"]
    assert [c["action"] for c in w["contacts"]] == ["link existing contact", "create new contact"]
    assert w["contacts"][0]["contact_id"] == 5 and w["contacts"][0]["already_on_accounts"] == ["EP1"]
    assert w["tags"] == ["Prospect"] and w["custom_fields"] == [{"name": "Return Type", "type": "dropdown", "value": "1040"}]
    assert w["type"] == "individual" and "1 existing" in r["message"]


def test_create_account_refuses_a_name_that_exists(monkeypatch):
    Fake(monkeypatch, clients=[{"code": "EP1", "name": "Example, Pat"}])
    with pytest.raises(ToolError) as e:
        run(i.create_account(None, "example, pat", "individual", [], [], [], dry_run=True))
    assert e.value.code == "ambiguous" and e.value.details["candidates"][0]["code"] == "EP1"


def test_create_account_other_refusals(monkeypatch):
    Fake(monkeypatch)
    with pytest.raises(ToolError):
        run(i.create_account(None, "X", "trust", [], [], [], dry_run=True))
    with pytest.raises(ToolError):
        run(i.create_account(None, "X", "individual", ["First=A;Email=a@example.com", "First=B;Email=A@example.com"],
                             [], [], dry_run=True))
    with pytest.raises(ToolError) as e:
        run(i.create_account(None, "X", "individual", [], [], ["Return Type=1041"], dry_run=True))
    assert "1040" in e.value.message


# ── the writes ───────────────────────────────────────────────────────────────


def test_contact_body():
    b = i.contact_body({"first_name": "Pat", "middle_name": "Q", "last_name": "Example", "email": "pat@example.com"}, 5001)
    c = b["contact"]
    assert c["custom_email_fields"] == [{"id": 5001, "kind": "email", "value": "pat@example.com"}]
    assert c["contact_name"] == "Example, Pat Q" and c["client_ids"] == [] and c["middle_name"] == "Q"
    assert i.contact_body({"first_name": "Pat"}, 1)["contact"]["custom_email_fields"] == []


def test_account_body_keeps_login_off_and_sends_no_invite():
    c = i.account_body("Example, Pat", "individual", [1], 5200, {"first_name": "Pat", "last_name": "Example"},
                       [5, 6], [{"actor_id": 9, "actor_type": "Owner", "full_name": "x"}],
                       [{"id": 3, "kind": "dropdown", "value": "1040"}])["client"]
    assert c["users_attributes"] == [] and c["contacts_invitation"] == {"send_invite": False}
    assert c["family_members_attributes"] == [{"contact_id": 5, "mailbox_synced_email_field_ids": []},
                                              {"contact_id": 6, "mailbox_synced_email_field_ids": []}]
    assert c["client_assignments_attributes"] == [{"actor_id": 9, "actor_type": "Owner"}]
    assert c["directory_template_id"] == 5200 and c["tag_ids"] == [1] and c["first_name"] == "Pat"


USERS = [
    {"id": 1, "notifications_enabled": True, "primary": True, "user": {"id": 11, "email": "sam@example.com"}},
    {"id": 2, "notifications_enabled": False, "primary": False, "user": {"id": 12, "email": "Pat@example.com"}},
    {"id": 3, "notifications_enabled": False, "primary": False, "user": {"id": 13, "email": None}},  # placeholder
]


def test_access_batch_sends_every_other_login_back_unchanged():
    assert i.access_batch(USERS, "pat@example.com", False, None) == [USERS[0], {"id": 2, "_destroy": True}]
    assert i.access_batch(USERS, "pat@example.com", True, True) == [USERS[0], {**USERS[1], "notifications_enabled": True}]
    assert i.access_batch(USERS, "new@example.com", True, None) == [USERS[0], USERS[1], {"user_attributes": {"email": "new@example.com"}}]


class WriteFake(Fake):
    def __init__(self, monkeypatch, **kw):
        super().__init__(monkeypatch, **kw)
        self.writes, self.account = [], None
        self.users = []
        monkeypatch.setattr(i, "api_write", self.api_write)
        monkeypatch.setattr(i, "load_account", self.load_account)
        monkeypatch.setattr(i, "get_client", self.get_client)
        from taxdome_tool import accounts
        monkeypatch.setattr(accounts, "get_client", self.get_client)
        monkeypatch.setattr(accounts, "load_account", self.load_account)
        monkeypatch.setattr(accounts, "field_definitions", self.field_definitions)

    async def api(self, s, path, params=None):
        if "contact_custom_fields" in path:
            return {"contact_custom_fields": [{"id": 1, "kind": "string"}, {"id": 5001, "kind": "email"}]}
        if "directory_templates" in path:
            return {"directory_templates": [{"id": 1, "is_default": False}, {"id": 5200, "is_default": True}]}
        if "default_assignments" in path:
            return {"default_assignments": [{"actor_id": 9, "actor_type": "Owner"}]}
        return await super().api(s, path, params)

    async def get_client(self, s, ref):
        return {"code": "EP1", "name": "Example, Pat", "id": 77}

    async def api_write(self, s, method, path, body=None, params=None):
        self.writes.append((method, path, body))
        if path == "/api/v1/firm/contacts":
            return {"contact": {"id": 600 + len(self.writes), "full_name": "Sam Example"}}
        if path == "/api/v1/clients":
            c = body["client"]
            self.account = {"id": 77, "account_name": c["account_name"], "account_type": c["account_type"],
                            "tags": [{"name": "Prospect"}], "custom_fields": [{"id": 9, "value": "1040"}],
                            "family_members": [{"contact": {"id": f["contact_id"], "full_name": "x"}}
                                               for f in c["family_members_attributes"]], "client_users": []}
            return {"client": {"id": 77, "code": "EP1"}}
        if path == "/api/v1/client_users/batch_update":
            out = []
            for cu in body["client_users"]:
                if cu.get("_destroy"):
                    continue
                if "user_attributes" in cu:
                    cu = {"id": 99, "notifications_enabled": False, "user": {"email": cu["user_attributes"]["email"]}}
                out.append(cu)
            self.users = out
            return {"client_users": out}
        return {}

    async def load_account(self, s, client_id):
        if self.account is None:
            self.account = {"id": 77, "account_name": "Example, Pat", "custom_fields": [], "tags": [],
                            "family_members": [{"contact": {"full_name": "Pat Example", "email": "pat@example.com"}},
                                               {"contact": {"full_name": "Sam Example", "email": "sam@example.com"}}]}
        return {**self.account, "client_users": self.users}


def test_create_account_creates_new_contacts_then_the_account(monkeypatch):
    f = WriteFake(monkeypatch, contacts=[{"id": 5, "contact_name": "Example, Pat", "first_name": "Pat",
                                          "last_name": "Example", "email": "pat@example.com", "clients": []}])
    r = run(i.create_account(None, "Example, Pat", "individual",
                             ["First=Pat;Last=Example;Email=pat@example.com",
                              "First=Sam;Last=Example;Email=sam@example.com;Phone=612-555-0100;Zip=55401"],
                             ["Prospect"], ["Return Type=1040"]))
    assert [w[:2] for w in f.writes] == [("POST", "/api/v1/firm/contacts"), ("POST", "/api/v1/clients")]
    body = f.writes[1][2]["client"]
    assert [m["contact_id"] for m in body["family_members_attributes"]] == [5, 601]
    assert body["users_attributes"] == [] and body["directory_template_id"] == 5200
    assert body["first_name"] == "Pat" and body["custom_fields"] == [{"id": 9, "kind": "dropdown", "value": "1040"}]
    assert r["client"] == "EP1" and r["verified"] is True, r.get("problems")
    assert r["contacts_created"][0]["contact_id"] == 601 and "not_set" not in r
    sam = f.writes[0][2]["contact"]
    assert sam["phone_number_options"] == [{"primary": True, "phone_number": {
        "value": "16125550100", "country_attributes": {"iso_code": "US", "phone_code": "1"}}}]
    assert sam["zip"] == "55401" and "_phone" not in sam


def test_portal_access_login_on_then_notify(monkeypatch):
    f = WriteFake(monkeypatch)
    f.users = [{"id": 1, "notifications_enabled": True, "user": {"email": "sam@example.com"}}]
    r = run(i.portal_access(None, "EP1", "pat@example.com", "on", "on"))
    assert len(f.writes) == 2
    first, second = f.writes[0][2]["client_users"], f.writes[1][2]["client_users"]
    assert first == [{"id": 1, "notifications_enabled": True, "user": {"email": "sam@example.com"}},
                     {"user_attributes": {"email": "pat@example.com"}}]
    assert second[1]["id"] == 99 and second[1]["notifications_enabled"] is True
    assert r["contact"]["after"] == {"login": True, "notify": True} and r["verified"] is True
    assert "invite" in r["message"]


def test_portal_access_login_off(monkeypatch):
    f = WriteFake(monkeypatch)
    f.users = [{"id": 1, "notifications_enabled": True, "user": {"email": "sam@example.com"}},
               {"id": 2, "notifications_enabled": True, "user": {"email": "pat@example.com"}}]
    r = run(i.portal_access(None, "EP1", "pat@example.com", "off", None))
    assert f.writes[0][2]["client_users"][1] == {"id": 2, "_destroy": True}
    assert r["contact"]["after"] == {"login": False, "notify": False} and r["verified"] is True


def test_portal_access_dry_run_writes_nothing(monkeypatch):
    f = WriteFake(monkeypatch)
    r = run(i.portal_access(None, "EP1", "pat@example.com", "on", None, dry_run=True))
    assert f.writes == [] and "invite" in r["message"]
