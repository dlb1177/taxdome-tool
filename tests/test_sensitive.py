import pytest

from taxdome_tool import sensitive as s


@pytest.mark.parametrize("name", [
    "SSN", "Spouse SSN", "ssn", "Social Security Number", "EIN", "Business EIN", "TIN", "ITIN",
    "FEIN", "Date of Birth", "date_of_birth", "dateOfBirth", "DOB", "Birthdate", "Bank Name",
    "Routing Number", "Account Number", "account_number", "Acct No", "Tax ID", "Taxpayer ID",
])
def test_sensitive_names(name):
    assert s.is_sensitive(name)


@pytest.mark.parametrize("name", [
    "Pricing Package", "Tax Return Revenue", "Return Type", "Return Filing Timeline",
    "Taxpayer Name (Legal Name)", "settings", "Einstein", "routine", "Account Type", "Accounts",
    "Banking Notes Count",  # "Banking" is not "bank" as a word
    None, "",
])
def test_not_sensitive_names(name):
    assert not s.is_sensitive(name)


def test_scrub_text_removes_ssn_and_ein_shapes_only():
    text = "SSN 123-45-6789, EIN 12-3456789, phone 763-555-0186, date 2026-12-07"
    out = s.scrub_text(text)
    assert "123-45-6789" not in out and "12-3456789" not in out
    assert "763-555-0186" in out and "2026-12-07" in out


def test_redact_custom_field_values_kept_apart_from_definitions():
    body = {
        "client_custom_fields": [{"id": 1, "name": "Spouse SSN", "kind": "string"},
                                 {"id": 2, "name": "Return Type", "kind": "dropdown"}],
        "client": {"custom_fields": [{"id": 1, "value": "123456789", "kind": "string"},
                                     {"id": 2, "value": "1040", "kind": "dropdown"}],
                   "contact": {"full_name": "Jane Sample", "ssn": "987654321", "date_of_birth": "1990-01-01"}},
    }
    out = s.redact(body)
    vals = {v["id"]: v["value"] for v in out["client"]["custom_fields"]}
    assert vals == {1: s.REMOVED, 2: "1040"}
    assert out["client"]["contact"]["ssn"] == s.REMOVED
    assert out["client"]["contact"]["date_of_birth"] == s.REMOVED
    assert out["client"]["contact"]["full_name"] == "Jane Sample"
    assert out["client_custom_fields"][0]["name"] == "Spouse SSN"  # the name stays, it is not the value


def test_redact_field_id_reference():
    body = {"defs": [{"id": 7, "label": "Bank Routing"}], "answers": [{"custom_field_id": 7, "answer": "021000021"}]}
    assert s.redact(body)["answers"][0]["answer"] == s.REMOVED
