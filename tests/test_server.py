"""The tool server's argument building and upload gate. No browser, no TaxDome."""

import pytest

pytest.importorskip("mcp")

from taxdome_tool.cli import build_parser  # noqa: E402
from taxdome_tool.server import build_argv, upload_refusal  # noqa: E402


def parse(argv):
    return vars(build_parser().parse_args(argv))


def test_build_argv_round_trips_through_the_cli_parser():
    a = parse(build_argv("upload", "TC1", "/tmp/a b.pdf", "/tmp/-c.pdf", folder="-odd/Private", notify=False, dry_run=True))
    assert a["client"] == "TC1"
    assert a["files"] == ["/tmp/a b.pdf", "/tmp/-c.pdf"]
    assert a["folder"] == "-odd/Private"
    assert a["dry_run"] is True and a["notify"] is False


def test_build_argv_skips_empty_values():
    assert build_argv("contacts", "", client="TC1") == ["contacts", "--client=TC1"]
    assert build_argv("download", "TC1", folder=None) == ["download", "--", "TC1"]
    assert parse(build_argv("contacts", "-dash", client=None))["query"] == ["-dash"]
    assert parse(build_argv("tree", "TC1", documents=True))["documents"] is True


def test_upload_needs_confirm_unless_dry_run():
    r = upload_refusal(["/tmp/x.pdf"], confirm=False, dry_run=False)
    assert r["error"] == "confirmation_required"
    assert upload_refusal(["/tmp/x.pdf"], confirm=False, dry_run=True) is None
    assert upload_refusal(["/tmp/x.pdf"], confirm=True, dry_run=False) is None


def test_upload_rejects_relative_paths_and_empty_lists():
    assert upload_refusal(["x.pdf"], confirm=True, dry_run=False)["error"] == "bad_args"
    assert upload_refusal([], confirm=True, dry_run=False)["error"] == "bad_args"
    assert upload_refusal(["~/x.pdf"], confirm=True, dry_run=False) is None


def test_new_commands_round_trip_through_the_cli_parser():
    from taxdome_tool.server import pairs

    a = parse(build_argv("set-fields", "TC1", field=pairs({"Tax Return Revenue": "600", "Return Type": None}), dry_run=True))
    assert a["client"] == "TC1" and a["field"] == ["Tax Return Revenue=600", "Return Type="] and a["dry_run"] is True
    a = parse(build_argv("proposal-draft", "TC1", template="Individual & Family Proposal",
                         line=pairs({"Tax Return Deposit": "400.00"}), allow_zero=False, dry_run=False))
    assert a["template"] == "Individual & Family Proposal" and a["line"] == ["Tax Return Deposit=400.00"]
    assert a["allow_zero"] is False and a["dry_run"] is False
    a = parse(build_argv("proposal-draft", "TC1", template="-odd", line=pairs(None)))
    assert a["template"] == "-odd" and a["line"] == []
    a = parse(build_argv("proposal-delete", "TC1", "4650001", dry_run=True))
    assert a["id"] == "4650001" and a["dry_run"] is True
    assert parse(build_argv("proposal-show", "TC1", "11"))["id"] == "11"
    a = parse(build_argv("proposal-send", "TC1", "11", dry_run=True))
    assert a["command"] == "proposal-send" and a["id"] == "11" and a["dry_run"] is True
    assert parse(build_argv("proposal-send", "TC1", "11", dry_run=False))["dry_run"] is False


def test_send_gate_says_it_emails_the_client():
    from taxdome_tool.server import send_refusal

    r = send_refusal(confirm=False, dry_run=False)
    assert r["error"] == "confirmation_required" and "emails" in r["message"]
    assert send_refusal(confirm=False, dry_run=True) is None and send_refusal(confirm=True, dry_run=False) is None


def test_every_write_tool_needs_confirm(monkeypatch):
    import asyncio

    from taxdome_tool import server

    calls = []

    async def fake_run_cli(argv, timeout=None):
        calls.append(argv)
        return {"ok": True}

    monkeypatch.setattr(server, "run_cli", fake_run_cli)
    gated = [
        lambda **kw: server.taxdome_set_fields("TC1", {"Tax Return Revenue": "600"}, **kw),
        lambda **kw: server.taxdome_proposal_draft("TC1", "Individual & Family Proposal", {"Tax Return Deposit": "400.00"}, **kw),
        lambda **kw: server.taxdome_proposal_delete("TC1", "11", **kw),
        lambda **kw: server.taxdome_proposal_send("TC1", "11", **kw),
    ]
    for tool in gated:
        assert asyncio.run(tool())["error"] == "confirmation_required"
    assert calls == []
    for tool in gated:
        assert asyncio.run(tool(dry_run=True))["ok"] is True
        assert "--dry-run" in calls[-1]
        assert asyncio.run(tool(confirm=True))["ok"] is True
        assert "--dry-run" not in calls[-1]


def test_intake_tools_argv_and_gates(monkeypatch):
    import asyncio

    from taxdome_tool import server

    a = parse(build_argv("create-account", name="Sample, Alex", type="individual",
                         contact=server.contact_args([{"First": "Alex", "Last": "Sample", "Email": "m@example.com"}]),
                         tag=["New client"], field=server.pairs({"Return Type": "1040"}), dry_run=True))
    assert a["name"] == "Sample, Alex" and a["contact"] == ["First=Alex;Last=Sample;Email=m@example.com"]
    assert a["tag"] == ["New client"] and a["field"] == ["Return Type=1040"] and a["dry_run"] is True
    a = parse(build_argv("portal-access", "TC1", contact="a@example.com", login="on", notify=None))
    assert a["client"] == "TC1" and a["contact"] == "a@example.com" and a["login"] == "on" and a["notify"] is None

    calls = []

    async def fake_run_cli(argv, timeout=None):
        calls.append(argv)
        return {"ok": True}

    monkeypatch.setattr(server, "run_cli", fake_run_cli)
    r = asyncio.run(server.taxdome_portal_access("TC1", "a@example.com", login="on"))
    assert r["error"] == "confirmation_required" and "invite" in r["message"]
    r = asyncio.run(server.taxdome_create_account("Sample, Alex", "individual"))
    assert r["error"] == "confirmation_required" and calls == []
    assert asyncio.run(server.taxdome_portal_access("TC1", "a@example.com", login="on", dry_run=True))["ok"] is True
    assert asyncio.run(server.taxdome_create_account("Sample, Alex", "individual", confirm=True))["ok"] is True
    assert len(calls) == 2 and "--dry-run" in calls[0] and "--dry-run" not in calls[1]


def test_contact_and_request_delete_tools_argv_and_gates(monkeypatch):
    import asyncio

    from taxdome_tool import server

    calls = []

    async def fake_run_cli(argv, timeout=None):
        calls.append(argv)
        return {"ok": True}

    monkeypatch.setattr(server, "run_cli", fake_run_cli)
    gated = [
        lambda **kw: server.taxdome_contact_create(first_name="Pat", last_name="Example", email="pat@example.com",
                                                   phone="612-555-0142", link=["EP1"], **kw),
        lambda **kw: server.taxdome_contact_update("pat@example.com", phone="612-555-0199", zip="", **kw),
        lambda **kw: server.taxdome_contact_link("EP1", "pat@example.com", **kw),
        lambda **kw: server.taxdome_contact_unlink("EP1", "pat@example.com", **kw),
        lambda **kw: server.taxdome_contact_delete("pat@example.com", **kw),
        lambda **kw: server.taxdome_request_delete("EP1", "9", **kw),
    ]
    for tool in gated:
        assert asyncio.run(tool())["error"] == "confirmation_required"
    assert calls == []
    for tool in gated:
        assert asyncio.run(tool(dry_run=True))["ok"] is True and "--dry-run" in calls[-1]
        assert asyncio.run(tool(confirm=True))["ok"] is True and "--dry-run" not in calls[-1]
    a = parse(calls[1])
    assert a["command"] == "contact-create" and a["first"] == "Pat" and a["phone"] == "612-555-0142" and a["link"] == ["EP1"]
    a = parse(calls[3])
    assert a["contact"] == "pat@example.com" and a["phone"] == "612-555-0199" and a["zip"] == "" and a["email"] is None
    assert parse(calls[5])["command"] == "contact-link" and parse(calls[7])["command"] == "contact-unlink"
    assert parse(calls[9]) ["contact"] == "pat@example.com"
    a = parse(calls[11])
    assert a["command"] == "request-delete" and a["id"] == "9" and a["force"] is False
    assert parse(server.build_argv("request-delete", "EP1", "9", force=True))["force"] is True
    a = parse(server.build_argv("contact-update", "pat@example.com", new_email="pat2@example.com"))
    assert a["email"] == "pat2@example.com"


def test_document_tools_argv_and_gates(monkeypatch):
    import asyncio

    from taxdome_tool import server

    calls = []

    async def fake_run_cli(argv, timeout=None):
        calls.append(argv)
        return {"ok": True}

    monkeypatch.setattr(server, "run_cli", fake_run_cli)
    gated = [
        lambda **kw: server.taxdome_doc_rename("EP1", "900", "New name", **kw),
        lambda **kw: server.taxdome_doc_move("EP1", "900", "Private/3. Tax/2025", **kw),
        lambda **kw: server.taxdome_doc_trash("EP1", "900", **kw),
        lambda **kw: server.taxdome_doc_restore("EP1", "900", **kw),
        lambda **kw: server.taxdome_doc_delete_forever("EP1", "900", **kw),
        lambda **kw: server.taxdome_doc_notify("EP1", "900", message="--hi", **kw),
        lambda **kw: server.taxdome_doc_signature_void("EP1", "900", "wrong file", **kw),
        lambda **kw: server.taxdome_folder_create("EP1", "Private/3. Tax/2026/Notes", **kw),
        lambda **kw: server.taxdome_folder_rename("EP1", "Private/3. Tax/2026/Notes", "Memos", **kw),
        lambda **kw: server.taxdome_folder_move("EP1", "Private/3. Tax/2026/Notes", "Private/3. Tax/2025", **kw),
    ]
    for tool in gated:
        assert asyncio.run(tool())["error"] == "confirmation_required"
    assert calls == []
    for tool in gated:
        assert asyncio.run(tool(dry_run=True))["ok"] is True and "--dry-run" in calls[-1]
        assert asyncio.run(tool(confirm=True))["ok"] is True and "--dry-run" not in calls[-1]
    a = parse(calls[1])
    assert a["command"] == "doc-rename" and (a["client"], a["doc"], a["name"]) == ("EP1", "900", "New name")
    a = parse(calls[3])
    assert a["command"] == "doc-move" and a["to"] == "Private/3. Tax/2025"
    a = parse(calls[11])
    assert a["command"] == "doc-notify" and a["message"] == "--hi"
    a = parse(calls[13])
    assert a["reason"] == "wrong file" and a["notify_client"] is False
    a = parse(calls[19])
    assert a["command"] == "folder-move" and a["folder"] == "Private/3. Tax/2026/Notes" and a["to"] == "Private/3. Tax/2025"
    assert asyncio.run(server.taxdome_trash_list("EP1"))["ok"] and calls[-1] == ["trash", "--", "EP1"]
    asyncio.run(server.taxdome_doc_signature("EP1", "900"))
    assert calls[-1] == ["doc-signature", "--", "EP1", "900"]


def test_organizer_and_checklist_tools_argv_and_gates(monkeypatch):
    import asyncio

    from taxdome_tool import server

    calls = []

    async def fake_run_cli(argv, timeout=None):
        calls.append(argv)
        return {"ok": True}

    monkeypatch.setattr(server, "run_cli", fake_run_cli)
    gated = [
        lambda **kw: server.taxdome_organizer_review("EP1", "600", section="Basics", **kw),
        lambda **kw: server.taxdome_organizer_unreview("EP1", "600", question_ids=[11, 12], **kw),
        lambda **kw: server.taxdome_organizer_archive("EP1", "600", **kw),
        lambda **kw: server.taxdome_organizer_restore("EP1", "600", **kw),
        lambda **kw: server.taxdome_checklist_item_update("EP1", "4001", "u2", description="Interest",
                                                          document_type="1099-INT", rollover=False, **kw),
        lambda **kw: server.taxdome_checklist_item_add("EP1", "4001", "W-2", "Acme", **kw),
        lambda **kw: server.taxdome_checklist_item_delete("EP1", "4001", "u2", **kw),
    ]
    for tool in gated:
        assert asyncio.run(tool())["error"] == "confirmation_required"
    assert calls == []
    for tool in gated:
        assert asyncio.run(tool(dry_run=True))["ok"] is True and "--dry-run" in calls[-1]
        assert asyncio.run(tool(confirm=True))["ok"] is True and "--dry-run" not in calls[-1]
    a = parse(calls[1])
    assert a["command"] == "organizer-review" and a["section"] == "Basics" and a["id"] == "600"
    a = parse(calls[3])
    assert a["command"] == "organizer-unreview" and a["question"] == [11, 12]
    a = parse(calls[9])
    assert a["command"] == "checklist-item-update" and (a["item"], a["description"], a["type"], a["rollover"]) == (
        "u2", "Interest", "1099-INT", "off")
    a = parse(calls[11])
    assert a["command"] == "checklist-item-add" and a["type"] == "W-2" and a["description"] == "Acme" and a["rollover"] == "on"
    asyncio.run(server.taxdome_organizer_show("EP1", "600"))
    assert calls[-1] == ["organizer-show", "--", "EP1", "600"]
    asyncio.run(server.taxdome_checklist_show("EP1", "4001"))
    assert calls[-1] == ["checklist-show", "--", "EP1", "4001"]


def test_return_tools_argv_and_gates(monkeypatch):
    import asyncio

    from taxdome_tool import server

    calls = []

    async def fake_run_cli(argv, timeout=None):
        calls.append(argv)
        return {"ok": True}

    monkeypatch.setattr(server, "run_cli", fake_run_cli)
    gated = [
        lambda **kw: server.taxdome_return_draft("EP1", "Private/R.pdf", intro_title="Hi", intro_text="-a\n\nb", **kw),
        lambda **kw: server.taxdome_return_intro("EP1", "900", "T", "x", **kw),
        lambda **kw: server.taxdome_return_send("EP1", "900", message="Thanks", reminders=False, **kw),
        lambda **kw: server.taxdome_return_lock("EP1", "900", "100200", **kw),
        lambda **kw: server.taxdome_return_unlock("EP1", "900", **kw),
        lambda **kw: server.taxdome_return_delete("EP1", "900", **kw),
    ]
    for tool in gated:
        r = asyncio.run(tool())
        assert r["error"] == "confirmation_required"
    assert "emails the client" in asyncio.run(server.taxdome_return_send("EP1", "900"))["message"]
    assert calls == []
    for tool in gated:
        assert asyncio.run(tool(dry_run=True))["ok"] is True and "--dry-run" in calls[-1]
        assert asyncio.run(tool(confirm=True))["ok"] is True and "--dry-run" not in calls[-1]
    a = parse(calls[1])
    assert a["command"] == "return-draft" and a["doc"] == "Private/R.pdf" and a["intro"] == "-a\n\nb"
    a = parse(calls[5])
    assert a["command"] == "return-send" and a["reminders"] == "off" and a["message"] == "Thanks" and a["every"] == 3
    a = parse(calls[7])
    assert a["command"] == "return-lock" and a["invoice"] == "100200" and a["id"] == "900"
    asyncio.run(server.taxdome_returns("EP1"))
    assert calls[-1] == ["returns", "--", "EP1"]
    asyncio.run(server.taxdome_return_show("EP1", "900"))
    assert calls[-1] == ["return-show", "--", "EP1", "900"]


def test_firm_notes_are_added_to_the_instructions(monkeypatch, tmp_path):
    from taxdome_tool import server

    monkeypatch.setattr(server.config, "INSTRUCTIONS_FILE", tmp_path / "instructions.md")
    assert server.instructions() == server.INSTRUCTIONS
    (tmp_path / "instructions.md").write_text("- Finished work goes in the Done folder.\n")
    assert server.instructions() == server.INSTRUCTIONS + "- Finished work goes in the Done folder.\n"
