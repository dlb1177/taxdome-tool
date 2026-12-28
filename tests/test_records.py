"""Contact and proposal shaping. Fictional data only."""

from taxdome_tool import parsing


def _contact(**over):
    c = {
        "id": 11,
        "contact_name": "Sample,  Jane",
        "full_name": "Jane Sample",
        "first_name": "Jane",
        "last_name": "Sample",
        "company_name": None,
        "email": "jane@example.com",
        "emails": ["jane@example.com", "JANE@EXAMPLE.COM", "j.sample@example.org"],
        "custom_email_fields": [{"id": 1, "value": "billing@example.org"}],
        "phone_number": "+1 555 0100",
        "phone_number_options": [
            {"id": 1, "primary": False, "phone_number": {"value": "+1 555 0199"}},
            {"id": 2, "primary": True, "phone_number": {"value": "+1 555 0100"}},
        ],
        "street_address": "1 Test Way",
        "city": "Springfield",
        "province": "OH",
        "zip": "00000",
        "country": None,
        "tags": [{"id": 3, "name": "Individual", "color": "#fff"}],
        "clients": [
            {"id": 501, "code": "JS1", "account_name": "Jane Sample", "account_type": "individual", "archived": False,
             "current_sign_in_at": "2026-01-01T00:00:00Z"},
            {"id": 502, "code": "FT1", "account_name": "Firm Test LLC", "account_type": "company",
             "archived_at": "2026-02-01T00:00:00Z"},
        ],
        "ssn": "000-00-0000",
        "notes": "private firm note",
        "policy": {"can_edit": True},
    }
    c.update(over)
    return c


def test_contact_summary_fields_and_dedup():
    out = parsing.contact_summary(_contact())
    assert out["name"] == "Sample, Jane"
    assert out["email"] == "jane@example.com"
    assert out["other_emails"] == ["j.sample@example.org", "billing@example.org"]
    assert out["phones"] == ["+1 555 0100", "+1 555 0199"]
    assert out["address"] == "1 Test Way, Springfield, OH, 00000"
    assert out["tags"] == ["Individual"]
    assert [a["code"] for a in out["accounts"]] == ["JS1", "FT1"]
    assert out["accounts"][1]["archived"] is True


def test_contact_summary_never_passes_sensitive_fields():
    out = parsing.contact_summary(_contact())
    flat = repr(out)
    assert "000-00-0000" not in flat
    assert "private firm note" not in flat
    assert "current_sign_in_at" not in flat
    assert set(out) == {"id", "name", "first_name", "last_name", "company", "email", "other_emails", "phones",
                        "address", "tags", "accounts"}
    assert set(out["accounts"][0]) == {"code", "name", "type", "archived", "id"}


def test_contact_summary_sparse_record():
    out = parsing.contact_summary({"id": 1, "full_name": "Paula Other"})
    assert out["name"] == "Paula Other"
    assert out["email"] is None and out["other_emails"] == [] and out["phones"] == []
    assert out["address"] is None and out["accounts"] == []


def test_contact_belongs_to():
    c = _contact()
    assert parsing.contact_belongs_to(c, 502)
    assert not parsing.contact_belongs_to(c, 999)
    assert not parsing.contact_belongs_to({"id": 1}, 502)


def test_proposal_summary():
    p = {
        "id": 77,
        "name": " Tax  Return Proposal ",
        "state": "signed",
        "created_at": "2026-11-01T10:00:00Z",
        "updated_at": "2026-11-02T10:00:00Z",
        "expires_at": None,
        "signature_requirements": "all",
        "signatures": [
            {"email": "a@example.com", "signed": True, "signed_at": "2026-11-02T09:00:00Z", "name_typing": "A",
             "name_drawing_blob_signed_id": "blob"},
            {"email": "b@example.com", "signed": True, "signed_at": "2026-11-03T09:00:00Z"},
        ],
        "packages_count": 2,
        "selected_package_name": "Standard",
        "proposal_services_count": 3,
        "proposal_bills_count": 1,
        "proposal_recurring_invoices_count": 0,
        "client_id": 501,
        "stripe_payment_method_id": "pm_secret",
    }
    out = parsing.proposal_summary(p)
    assert out["name"] == "Tax Return Proposal"
    assert out["signed_at"] == "2026-11-03T09:00:00Z"
    assert out["signatures"][0] == {"email": "a@example.com", "signed": True, "signed_at": "2026-11-02T09:00:00Z"}
    assert out["packages"] == 2 and out["selected_package"] == "Standard"
    assert "pm_secret" not in repr(out) and "blob" not in repr(out)


def test_proposal_summary_unsigned():
    out = parsing.proposal_summary({"id": 1, "name": "Draft", "state": "created", "signatures": [
        {"email": "a@example.com", "signed": False, "signed_at": None}]})
    assert out["signed_at"] is None
    assert out["signatures"][0]["signed"] is False


def test_filename_from_disposition():
    f = parsing.filename_from_disposition
    assert f('attachment; filename="Tax Return Proposal.pdf"', "x.pdf") == "Tax Return Proposal.pdf"
    assert f("attachment; filename=\"a.pdf\"; filename*=UTF-8''Caf%C3%A9%20Plan.pdf", "x.pdf") == "Café Plan.pdf"
    assert f('attachment; filename="../../etc/passwd"', "x.pdf") != "../../etc/passwd"
    assert "/" not in f('attachment; filename="../../etc/passwd"', "x.pdf")
    assert f(None, "Fallback: Name.pdf") == parsing.safe_filename("Fallback: Name.pdf")
    assert f("inline", "fallback.pdf") == "fallback.pdf"
