"""account and set-fields logic on TaxDome-shaped data. No browser, no network."""

import pytest

from taxdome_tool import accounts as a
from taxdome_tool.errors import ToolError

DEFS = [
    {"id": 5105, "order": 0, "name": "Pricing Package", "kind": "string", "options": []},
    {"id": 5104, "order": 1, "name": "Taxpayer Name (Legal Name)", "kind": "string", "options": []},
    {"id": 5103, "order": 2, "name": "Return Filing Timeline", "kind": "dropdown",
     "options": ["March 15th", "April 15th", "September 15th", "October 15th", "(Date not yet determined)"]},
    {"id": 5102, "order": 3, "name": "Tax Return Revenue", "kind": "number", "options": []},
    {"id": 5101, "order": 4, "name": "Return Type", "kind": "dropdown",
     "options": ["1040", "1065", "1120S", "1120", "Other Return Type", "N/A"]},
    {"id": 99, "order": 5, "name": "Spouse SSN", "kind": "string", "options": []},
]
VALUES = [
    {"id": 5104, "value": "Sample, Jane and John", "kind": "string"},
    {"id": 5103, "value": "April 15th", "kind": "dropdown"},
    {"id": 5102, "value": "600", "kind": "number"},
    {"id": 5101, "value": "1040", "kind": "dropdown"},
    {"id": 5105, "value": "Family + 1 rental property ($500 + $100)", "kind": "string"},
    {"id": 99, "value": "123456789", "kind": "string"},
]


def test_custom_field_rows_show_five_and_hide_the_sensitive_one():
    rows, hidden = a.custom_field_rows(DEFS, VALUES)
    assert hidden == 1
    assert [r["name"] for r in rows] == ["Pricing Package", "Taxpayer Name (Legal Name)",
                                         "Return Filing Timeline", "Tax Return Revenue", "Return Type"]
    by = {r["name"]: r for r in rows}
    assert by["Tax Return Revenue"] == {"name": "Tax Return Revenue", "type": "number", "value": "600", "options": []}
    assert by["Pricing Package"]["type"] == "text"
    assert by["Return Type"]["options"][0] == "1040"
    assert "123456789" not in str(rows)


def test_contacts_with_access():
    client = {
        "client_users": [
            {"notifications_enabled": True, "user": {"email": "john@example.com"}},
            {"notifications_enabled": False, "user": {"email": "JANE@example.com"}},
        ],
        "family_members": [
            {"contact": {"full_name": "Jane Sample", "email": "jane@example.com", "emails": ["jane@example.com"],
                         "ssn": "secret", "phone_number_options": [1]}},
            {"contact": {"full_name": "John Sample", "email": "john@example.com"}},
            {"contact": {"full_name": "Kid Sample", "email": "kid@example.com"}},
        ],
    }
    out = a.contacts_with_access(client)
    assert out == [
        {"name": "Jane Sample", "email": "jane@example.com", "login": True, "notify": False},
        {"name": "John Sample", "email": "john@example.com", "login": True, "notify": True},
        {"name": "Kid Sample", "email": "kid@example.com", "login": False, "notify": False},
    ]


def test_plan_number_strips_dollar_and_commas():
    plan = a.plan_field_changes(DEFS, VALUES, {"Tax Return Revenue": "$1,250.50"})
    assert plan == [{"id": 5102, "name": "Tax Return Revenue", "type": "number", "before": "600", "after": "1250.50"}]


def test_plan_empty_value_clears():
    plan = a.plan_field_changes(DEFS, VALUES, {"Pricing Package": ""})
    assert plan[0]["after"] is None and plan[0]["before"].startswith("Family")


def test_plan_dropdown_must_match_an_option_exactly():
    with pytest.raises(ToolError) as e:
        a.plan_field_changes(DEFS, VALUES, {"Return Type": "1040 "  .strip() + "X"})
    assert e.value.code == "bad_args" and "options" in e.value.message
    assert a.plan_field_changes(DEFS, VALUES, {"Return Filing Timeline": "October 15th"})[0]["after"] == "October 15th"
    with pytest.raises(ToolError):
        a.plan_field_changes(DEFS, VALUES, {"Return Filing Timeline": "october 15th"})


def test_plan_number_must_parse():
    with pytest.raises(ToolError) as e:
        a.plan_field_changes(DEFS, VALUES, {"Tax Return Revenue": "eight hundred"})
    assert "not a number" in e.value.message


def test_plan_unknown_field_lists_the_fields_that_exist_without_sensitive_ones():
    with pytest.raises(ToolError) as e:
        a.plan_field_changes(DEFS, VALUES, {"Tax Revenue": "1"})
    names = [f["name"] for f in e.value.details["fields"]]
    assert "Tax Return Revenue" in names and "Spouse SSN" not in names


def test_plan_refuses_sensitive_field():
    with pytest.raises(ToolError) as e:
        a.plan_field_changes(DEFS, VALUES, {"Spouse SSN": "000-00-0000"})
    assert "sensitive" in e.value.message
    assert "000-00-0000" not in str(e.value.to_dict())


def test_plan_needs_at_least_one_field():
    with pytest.raises(ToolError):
        a.plan_field_changes(DEFS, VALUES, {})


def test_parse_field_args():
    assert a.parse_field_args(["Tax Return Revenue=600", "Pricing Package=A=B", "Return Type="]) == {
        "Tax Return Revenue": "600", "Pricing Package": "A=B", "Return Type": ""}
    with pytest.raises(ToolError):
        a.parse_field_args(["no equals sign"])


@pytest.mark.parametrize("kind,x,y,same", [
    ("number", "600", "600.00", True), ("number", "600", "$600", True), ("number", "600", "601", False),
    ("string", "a", "a", True), ("string", None, "", True), ("dropdown", "1040", None, False),
])
def test_same_value(kind, x, y, same):
    assert a.same_value(kind, x, y) is same


# ── set-fields: the full custom-field list TaxDome needs on save ─────────────

EMPTY_SSN = [v if v["id"] != 99 else {"id": 99, "value": None, "kind": "string"} for v in VALUES]


def test_body_refuses_when_a_sensitive_field_holds_a_value():
    plan = a.plan_field_changes(DEFS, VALUES, {"Tax Return Revenue": "900"})
    with pytest.raises(ToolError) as e:
        a.custom_fields_body(DEFS, VALUES, plan)
    assert e.value.code == "refused"
    assert "123456789" not in e.value.message and "SSN" not in e.value.message


def test_body_sends_every_other_value_back_and_applies_the_change():
    plan = a.plan_field_changes(DEFS, EMPTY_SSN, {"Tax Return Revenue": "$1,200"})
    body = a.custom_fields_body(DEFS, EMPTY_SSN, plan)
    by_id = {f["id"]: f for f in body}
    assert by_id[5102]["value"] == "1200" and by_id[5102]["kind"] == "number"
    assert by_id[5104]["value"] == "Sample, Jane and John"
    assert set(by_id) == {5104, 5103, 5102, 5101, 5105}  # the empty sensitive field is left out


def test_body_clears_a_field_by_leaving_it_out():
    plan = a.plan_field_changes(DEFS, EMPTY_SSN, {"Return Type": ""})
    ids = {f["id"] for f in a.custom_fields_body(DEFS, EMPTY_SSN, plan)}
    assert 5101 not in ids and 5102 in ids


def test_body_adds_a_field_the_account_had_no_value_for():
    values = [v for v in EMPTY_SSN if v["id"] != 5105]
    plan = a.plan_field_changes(DEFS, values, {"Pricing Package": "Essentials ($450)"})
    body = a.custom_fields_body(DEFS, values, plan)
    assert {"id": 5105, "kind": "string", "value": "Essentials ($450)"} in body


class FakeTaxDome:
    """Stands in for the TaxDome calls set_fields makes."""

    def __init__(self, values, keep_others=True):
        self.values = [dict(v) for v in values]
        self.keep_others = keep_others
        self.writes = []

    async def get_client(self, s, ref):
        return {"code": "TC1", "name": "John & Jane Sample", "id": 1000001}

    async def field_definitions(self, s):
        return DEFS

    async def load_account(self, s, client_id):
        return {"account_name": "John & Jane Sample", "custom_fields": [dict(v) for v in self.values]}

    async def api_write(self, s, method, path, body):
        self.writes.append((method, path, body))
        sent = body["client"]["custom_fields"]
        self.values = sent if self.keep_others else sent[:1]
        return {}


@pytest.fixture
def fake(monkeypatch):
    def make(values, **kw):
        f = FakeTaxDome(values, **kw)
        for name in ("get_client", "field_definitions", "load_account", "api_write"):
            monkeypatch.setattr(a, name, getattr(f, name))
        return f
    return make


def run(coro):
    import asyncio
    return asyncio.run(coro)


def test_set_fields_dry_run_writes_nothing(fake):
    f = fake(EMPTY_SSN)
    r = run(a.set_fields(None, "TC1", ["Tax Return Revenue=900"], dry_run=True))
    assert r["dry_run"] is True and f.writes == []
    assert r["fields"] == [{"name": "Tax Return Revenue", "type": "number", "before": "600", "after": "900", "changes": True}]


def test_set_fields_writes_reads_back_and_verifies(fake):
    f = fake(EMPTY_SSN)
    r = run(a.set_fields(None, "TC1", ["Tax Return Revenue=900"]))
    assert len(f.writes) == 1 and f.writes[0][:2] == ("PATCH", "/api/v1/clients/1000001")
    assert r["verified"] is True
    assert r["fields"][0]["before"] == "600" and r["fields"][0]["after"] == "900"


def test_set_fields_flags_other_fields_that_moved(fake):
    fake(EMPTY_SSN, keep_others=False)
    r = run(a.set_fields(None, "TC1", ["Tax Return Revenue=900"]))
    assert r["verified"] is False and "Return Type" in r["other_fields_changed"]


def test_set_fields_sends_nothing_when_already_set(fake):
    f = fake(EMPTY_SSN)
    r = run(a.set_fields(None, "TC1", ["Tax Return Revenue=$600"]))
    assert f.writes == [] and r["changed"] is False and r["verified"] is True
