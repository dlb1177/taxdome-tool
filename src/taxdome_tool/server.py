"""Local MCP tool server (stdio) so Claude can call the tool directly.

Thin on purpose: each tool runs the `taxdome` command line in a child process and returns its
JSON. The command line stays the one place where TaxDome behaviour lives, a crash in one call
can't take the server down, and the profile lock still keeps calls one at a time.

Every write needs consent: each write tool (upload, set_fields, proposal_draft,
proposal_send, proposal_delete, create_account, portal_access, request_send, request_edit,
request_delete, contact_create, contact_update, contact_link, contact_unlink, contact_delete)
refuses unless `confirm` is true, and Claude asks the user before passing it. A
dry run needs no confirmation because it changes nothing.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from . import config

# Generous ceilings; each command has its own shorter internal timeouts.
CALL_TIMEOUT_S = 30 * 60
LOGIN_TIMEOUT_S = 15 * 60

READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True)
LOCAL = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True)

INSTRUCTIONS = """\
Tools for the firm's TaxDome portal, run on this Mac with the user's own TaxDome login.
- Clients are named by code (TC1) or an unambiguous name; use taxdome_lookup when unsure.
- Folder paths are full paths from a top folder, e.g. "Private/3. Tax/2025/1. PBC"; taxdome_tree shows them.
- Downloads land in a scratch folder outside any project and are deleted after 24 hours. Never copy
  client files or their contents into notes, logs, commits or repos.
- Never open TaxDome in Claude's browser panel. It signs this tool out, because TaxDome allows two
  sessions per login and the user always holds one.
- If a TaxDome action isn't one of these tools, stop and ask the user which they want: add it to this
  tool, or use the browser panel this one time (which will sign the tool out).
- error "session_ended" or "signed_out": ask the user to sign in with taxdome_login (it opens a window
  on this Mac for them). Don't retry another way. The tool never types a password, handles a 2FA
  code or clicks a consent screen.
- error "busy": another call is using the browser; wait and retry.
- Every write tool refuses with "confirmation_required" unless confirm=true. Pass confirm=true only
  after the user has said yes to that exact change; dry_run=true first shows what would change.
- taxdome_upload is a write the client may see. Before calling it with confirm=true, tell the user the
  client, folder, file names and whether Notify client is on, and get their yes. A dry_run first shows
  client_can_see_folder.
- taxdome_portal_access with login "on" emails the contact a portal invite. Before confirm=true, tell
  the user the client, the contact and that an invite will go out, and get their yes. taxdome_create_account
  keeps Login and Notify off, so it emails no one.
- taxdome_proposal_send emails the proposal to the client's signers. Before confirm=true, run it
  with dry_run=true, show the user who it goes to, the email text, the amount charged at signing and
  the price the intro shows, and get their yes for that exact proposal. Never sign a proposal.
- taxdome_request_send sends a custom client request built from a markdown file, and TaxDome emails
  the client's contacts. Write the markdown, run it with dry_run=true, show the user in chat the request
  name, intro, every item (required or not), who it goes to and the reminders, and ask whether to send
  it. Call with confirm=true only after they say yes to that request. Defaults: Require login off,
  reminders every 2 days, 3 times. taxdome_requests lists a client's requests; taxdome_request_show
  gives one as markdown.
- taxdome_request_edit changes a sent request. It emails no one: the client sees the edited request
  the next time they open it. Take request_show's markdown, change what the user asked for, save it to
  a file and run it with dry_run=true. Show the user the changes it lists and ask; call
  with confirm=true after their yes. Items the client already answered keep their answers; removing
  one is refused unless drop_answered=true, which needs their yes for that item.
- Contacts are named by email. taxdome_contact_create, _update, _link, _unlink and _delete email
  no one and never turn a portal login on (that is taxdome_portal_access). Before confirm=true, run
  dry_run=true and tell the user the contact, the account and the change. contact_create refuses an
  email that already exists (link that contact instead). contact_unlink refuses a contact with
  portal Login on that account (turn it off first). contact_delete only deletes a contact linked
  to no account, and can't be undone.
- taxdome_request_delete deletes a client request (emails no one). Refused if the client uploaded
  files to it unless force=true, which needs the user's yes for that request.
- Documents and folders: taxdome_doc_rename, _move, _trash, _restore, _delete_forever,
  taxdome_trash_list, taxdome_folder_create, _rename, _move. Run dry_run=true first and tell the user
  the change; doc_move and folder_move say when a move shows something to the client or hides it.
  Trash is restorable; doc_delete_forever is not and needs their yes knowing that.
- taxdome_doc_notify EMAILS THE CLIENT a link to a document. Show the user the dry run (document,
  recipients, message) and send only on their yes for that document.
- taxdome_doc_signature reads who has signed and who hasn't. taxdome_doc_signature_void voids a
  waiting request, which can't be reopened; it emails no one unless notify_client=true.
- Organizers and checklists: taxdome_organizers, _organizer_show, _organizer_review, _unreview,
  _archive, _restore; taxdome_checklists, _checklist_show, _checklist_item_update, _add, _delete.
  None of them emails the client. Postponing an item or marking it additional is done by the
  client in the portal; there is no firm-side way.
- Tax return delivery: taxdome_returns, _return_show (read); taxdome_return_draft (start a draft on
  an uploaded PDF, with its intro), _return_intro, _return_lock, _return_unlock, _return_delete.
  taxdome_return_send EMAILS THE CLIENT: run it with dry_run=true, show the user the PDF, who is
  emailed, the message, intro, reminders, invoice and signature request, and send only on their yes
  for that return. The return's PDF must be in a folder the client can see; doc_move puts it there.
- Out of scope: messages to clients, invoices, creating signature requests, pipelines, jobs.
"""


def instructions() -> str:
    """INSTRUCTIONS, plus the firm's own notes from config.INSTRUCTIONS_FILE when it exists."""
    try:
        extra = config.INSTRUCTIONS_FILE.read_text().strip()
    except OSError:
        extra = ""
    return INSTRUCTIONS + (extra + "\n" if extra else "")


mcp = MCPServer("taxdome", instructions=instructions())


# ── running the command line ────────────────────────────────────────────────


def build_argv(command: str, *args: str, **opts) -> list[str]:
    """['tree', '--documents', '--', 'TC1'] style argv. None/False options are left out, True ones
    are flags, anything else is '--name=value'. A '--' ends options, so no value can be read as a
    flag even when it starts with '-'."""
    argv = [command]
    for name, value in opts.items():
        if value is None or value is False:
            continue
        flag = "--" + name.replace("_", "-")
        if isinstance(value, (list, tuple)):  # a repeated option: --field=A=1 --field=B=2
            argv += [f"{flag}={v}" for v in value]
        else:
            argv += [flag] if value is True else [f"{flag}={value}"]
    positional = [str(a) for a in args if a is not None and a != ""]
    if positional:
        argv += ["--", *positional]
    return argv


async def run_cli(argv: list[str], timeout: float = CALL_TIMEOUT_S) -> dict:
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "taxdome_tool.cli", *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=os.environ.copy(),
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return {"ok": False, "error": "timeout", "message": f"taxdome {argv[0]} did not finish in {int(timeout)} s"}
    try:
        return json.loads(out.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        tail = err.decode("utf-8", "replace").strip().splitlines()[-1:] or ["no output"]
        return {"ok": False, "error": "internal", "message": f"taxdome {argv[0]} exited {proc.returncode}: {tail[0][:300]}"}


def write_refusal(confirm: bool, dry_run: bool = False, what: str = "This change") -> dict | None:
    """Every write tool's gate: refuse unless confirm=true or it is only a dry run."""
    if confirm or dry_run:
        return None
    return {
        "ok": False,
        "error": "confirmation_required",
        "message": f"{what} changes TaxDome. Tell the user exactly what will change (dry_run=true shows it), get "
                   "their yes for this exact change, then call again with confirm=true.",
    }


def pairs(mapping: dict[str, str] | None) -> list[str]:
    """{"Name": "Value"} -> ["Name=Value"] for a repeated --field / --line option."""
    return [f"{k}={'' if v is None else v}" for k, v in (mapping or {}).items()]


def upload_refusal(files: list[str], confirm: bool, dry_run: bool) -> dict | None:
    """Why an upload call must not run, or None when it may."""
    if not files:
        return {"ok": False, "error": "bad_args", "message": "no files given"}
    relative = [f for f in files if not Path(os.path.expanduser(f)).is_absolute()]
    if relative:
        return {"ok": False, "error": "bad_args", "message": "file paths must be absolute", "files": relative}
    if not confirm and not dry_run:
        return {
            "ok": False,
            "error": "confirmation_required",
            "message": "An upload is a write the client may see. Tell the user the client, folder, file names and "
                       "whether Notify client is on, get their yes, then call again with confirm=true. "
                       "dry_run=true shows client_can_see_folder without uploading.",
        }
    return None


# ── tools ───────────────────────────────────────────────────────────────────


@mcp.tool(annotations=READ)
async def taxdome_status() -> dict:
    """Is the tool's browser profile signed in to TaxDome? Fast; call it first when unsure."""
    return await run_cli(build_argv("status"))


@mcp.tool(annotations=LOCAL)
async def taxdome_login() -> dict:
    """Open a visible Chrome window on this Mac at the TaxDome sign-in page and wait (up to
    10 minutes) for the user to sign in themselves with "Log in with Google". Only when the user is at the
    computer and has said they'll sign in. If TaxDome shows "Multiple sessions in progress", the user
    picks which session to end."""
    return await run_cli(build_argv("login"), timeout=LOGIN_TIMEOUT_S)


@mcp.tool(annotations=READ)
async def taxdome_lookup(query: str) -> dict:
    """Find clients by name or code with TaxDome's own client search. Returns code, name, type,
    archived, best match first."""
    return await run_cli(build_argv("lookup", query))


@mcp.tool(annotations=READ)
async def taxdome_tree(client: str, documents: bool = False) -> dict:
    """A client's folder tree with document counts (docs = everything beneath a folder) and
    client_access per top folder (read_write, read, forbidden = client can't see it).
    documents=true also lists each file's name and size."""
    return await run_cli(build_argv("tree", client, documents=documents))


@mcp.tool(annotations=READ)
async def taxdome_download(client: str, folder: str | None = None) -> dict:
    """Download one folder and everything beneath it (default: the whole client) into a new
    scratch folder on this Mac. Returns download_dir and a manifest (name, path, folder,
    taxdome_folder, size); complete=true when every file TaxDome counts arrived at the right size.
    Files are deleted after 24 hours."""
    return await run_cli(build_argv("download", client, folder=folder))


@mcp.tool(annotations=WRITE)
async def taxdome_upload(
    client: str,
    folder: str,
    files: list[str],
    confirm: bool = False,
    notify: bool = False,
    dry_run: bool = False,
) -> dict:
    """Upload files (absolute paths on this Mac) into an existing nested folder, e.g.
    "Private/3. Tax/2025/1. PBC". Notify client stays OFF unless notify=true. Each file is
    confirmed by reading the folder back from TaxDome; taxdome_notification says "quiet" (no
    notice sent) or "sent". REQUIRES confirm=true, given only after the user has said yes to this
    exact upload. dry_run=true walks the dialog and cancels without uploading (no confirm needed)."""
    refusal = upload_refusal(files, confirm, dry_run)
    if refusal:
        return refusal
    paths = [os.path.expanduser(f) for f in files]
    return await run_cli(build_argv("upload", client, *paths, folder=folder, notify=notify, dry_run=dry_run))


@mcp.tool(annotations=READ)
async def taxdome_contacts(query: str = "", client: str | None = None) -> dict:
    """Contacts whose name, company or email contains query, each with emails, phones, address,
    tags and linked accounts (client codes). client="TC1" limits to contacts linked to that client.
    Give a query, a client, or both. At most 50 returned; count is the full number."""
    return await run_cli(build_argv("contacts", query, client=client))


@mcp.tool(annotations=READ)
async def taxdome_proposals(client: str) -> dict:
    """A client's proposals, newest first: id, name, state (draft, created, signed,
    deposit_required), dates, signed_at, signers and whether they signed, counts of packages,
    services and invoices."""
    return await run_cli(build_argv("proposals", client))


@mcp.tool(annotations=READ)
async def taxdome_proposal_pdf(client: str, proposal_id: int) -> dict:
    """Download TaxDome's own PDF of one proposal (id from taxdome_proposals) into scratch.
    Returns path, name and size. Refuses an id belonging to another client."""
    return await run_cli(build_argv("proposal-pdf", client, str(proposal_id)))


@mcp.tool(annotations=READ)
async def taxdome_account(client: str) -> dict:
    """An account's name, type, tags, linked contacts (name, email, portal login on/off, notify
    on/off) and every custom field as {name, type, value, options}; options lists a dropdown's
    choices. Sensitive fields (SSN, EIN, date of birth, bank) are never returned."""
    return await run_cli(build_argv("account", client))


@mcp.tool(annotations=WRITE)
async def taxdome_set_fields(client: str, fields: dict[str, str], confirm: bool = False, dry_run: bool = False) -> dict:
    """Set account custom fields, e.g. {"Tax Return Revenue": "600", "Return Type": "1040"}.
    Firm only: the client never sees these. Each field must already exist; a dropdown value
    must match one of its options exactly; a number may have $ and commas; "" clears a field.
    Returns before and after values read back from TaxDome, with verified true/false.
    REQUIRES confirm=true, given only after the user has said yes to these exact values.
    dry_run=true shows before and after and changes nothing."""
    refusal = write_refusal(confirm, dry_run, "Setting custom fields")
    if refusal:
        return refusal
    return await run_cli(build_argv("set-fields", client, field=pairs(fields), dry_run=dry_run))


@mcp.tool(annotations=READ)
async def taxdome_templates() -> dict:
    """The firm's proposal templates: id, name, the proposal name the client sees, and whether
    each has a deposit and packages."""
    return await run_cli(build_argv("templates"))


@mcp.tool(annotations=READ)
async def taxdome_proposal_show(client: str, proposal_id: str) -> dict:
    """One proposal in full: state, name, signature rule, signers, the intro as the client
    reads it (shortcodes filled from the account), each invoice with when it issues and its
    lines, deposit settings, the amount charged at signing, and unresolved_shortcodes."""
    return await run_cli(build_argv("proposal-show", client, str(proposal_id)))


@mcp.tool(annotations=WRITE)
async def taxdome_proposal_draft(
    client: str,
    template: str,
    lines: dict[str, str] | None = None,
    confirm: bool = False,
    dry_run: bool = False,
    allow_zero: bool = False,
    intro_file: str | None = None,
    no_invoices: bool = False,
) -> dict:
    """Save a DRAFT proposal for a client from a template (name or id from taxdome_templates),
    keeping everything the template sets. lines sets invoice line rates by exact service name,
    e.g. {"Tax Return Deposit": "400.00"}. Refused if any line would be $0 (allow_zero=true
    overrides) and, after saving, if any shortcode is unfilled (the draft stays; fix the
    account's fields, delete it and draft again). Never sends it. Firm only until sent.
    REQUIRES confirm=true, given only after the user has said yes to this exact draft.
    dry_run=true shows the lines, totals and intro and creates nothing.
    intro_file: absolute path to a plain-text file whose text replaces the template's intro
    (headings end in ':', '- ' lines are bullets). no_invoices=true leaves out the package
    invoices, for a fee already paid."""
    refusal = write_refusal(confirm, dry_run, "Drafting a proposal")
    if refusal:
        return refusal
    return await run_cli(build_argv("proposal-draft", client, template=template, line=pairs(lines),
                                    allow_zero=allow_zero, dry_run=dry_run, intro_file=intro_file,
                                    no_invoices=no_invoices))


def contact_args(contacts: list[dict[str, str]] | None) -> list[str]:
    """[{"First": "Mike", "Email": "..."}] -> ["First=Mike;Email=..."] for repeated --contact."""
    return [";".join(f"{k}={'' if v is None else v}" for k, v in c.items()) for c in contacts or []]


def access_refusal(confirm: bool, dry_run: bool, login: str | None) -> dict | None:
    """portal_access's gate. Turning Login on emails the client, so it says so."""
    if confirm or dry_run:
        return None
    msg = ("Changing portal access changes TaxDome. Run it with dry_run=true, tell the user the client, the contact "
           "and the change")
    if login == "on":
        msg += ", and that turning Login on emails the contact a portal invite"
    return {"ok": False, "error": "confirmation_required",
            "message": msg + ". Get their yes for this exact change, then call again with confirm=true."}


def send_refusal(confirm: bool, dry_run: bool) -> dict | None:
    """proposal_send's gate: it emails the client, so it says so."""
    if confirm or dry_run:
        return None
    return {
        "ok": False,
        "error": "confirmation_required",
        "message": "Sending emails this proposal to the client's signers. Run it with dry_run=true, show the user "
                   "who it goes to, the email text, the amount charged at signing and the price, get their yes "
                   "for this exact proposal, then call again with confirm=true.",
    }


@mcp.tool(annotations=WRITE)
async def taxdome_proposal_send(client: str, proposal_id: str, confirm: bool = False, dry_run: bool = False) -> dict:
    """Send a DRAFT proposal to its signers, exactly as the draft's Send does (same signers,
    email text and reminders). This EMAILS THE CLIENT. Refused unless it is this client's draft,
    with no $0 line, no unfilled shortcode and a non-zero amount charged at signing. Returns the
    new state, read back. REQUIRES confirm=true, given only after the user has seen the dry run
    and said yes to sending this exact proposal. dry_run=true shows who gets it, the email
    text, the amount charged at signing and the price in the intro, and sends nothing."""
    refusal = send_refusal(confirm, dry_run)
    if refusal:
        return refusal
    return await run_cli(build_argv("proposal-send", client, str(proposal_id), dry_run=dry_run))


@mcp.tool(annotations=WRITE)
async def taxdome_create_account(
    name: str,
    account_type: str,
    contacts: list[dict[str, str]] | None = None,
    tags: list[str] | None = None,
    fields: dict[str, str] | None = None,
    confirm: bool = False,
    dry_run: bool = False,
) -> dict:
    """Create a client account, e.g. name "Sample, Alex", account_type "individual" (or
    "company", "other"). contacts: [{"First": "Alex", "Last": "Sample", "Email": "...",
    "Phone": "..."}]; a contact whose email already exists is linked, not duplicated. tags: tag
    names. fields: custom fields {"Return Type": "1040"}. Refused (ambiguous) if an account with
    that name exists. Portal Login and Notify stay OFF, so nothing is emailed; use
    taxdome_portal_access for that. A new contact's Phone (US), Street, City, State and Zip
    are set too. Firm only. REQUIRES confirm=true, given only after the user has said yes to this exact account.
    dry_run=true shows which contacts would be linked or created and creates nothing."""
    refusal = write_refusal(confirm, dry_run, "Creating an account")
    if refusal:
        return refusal
    return await run_cli(build_argv("create-account", name=name, type=account_type, contact=contact_args(contacts),
                                    tag=list(tags or []), field=pairs(fields), dry_run=dry_run))


@mcp.tool(annotations=WRITE)
async def taxdome_portal_access(
    client: str,
    contact: str,
    login: str | None = None,
    notify: str | None = None,
    confirm: bool = False,
    dry_run: bool = False,
) -> dict:
    """Turn a contact's portal Login and/or Notify "on" or "off" on one account; contact is the
    contact's email. Turning Login ON EMAILS THE CONTACT A PORTAL INVITE. Notify needs Login.
    Reads each setting back and returns before/after with verified. REQUIRES confirm=true,
    given only after the user has been told the client, the contact, the change and whether an
    invite goes out, and has said yes. dry_run=true shows current and resulting settings."""
    refusal = access_refusal(confirm, dry_run, login)
    if refusal:
        return refusal
    return await run_cli(build_argv("portal-access", client, contact=contact, login=login, notify=notify,
                                    dry_run=dry_run))


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True,
                                      open_world_hint=True))
async def taxdome_proposal_delete(client: str, proposal_id: str, confirm: bool = False, dry_run: bool = False) -> dict:
    """Delete one DRAFT proposal. Any other state (sent, signed...) is refused; the user removes
    those by hand. The proposal must belong to the client. Confirmed by listing the client's
    proposals again. REQUIRES confirm=true, given only after the user has said yes to deleting
    this exact proposal. dry_run=true checks it and deletes nothing."""
    refusal = write_refusal(confirm, dry_run, "Deleting a proposal")
    if refusal:
        return refusal
    return await run_cli(build_argv("proposal-delete", client, str(proposal_id), dry_run=dry_run))


REQUEST_CONFIRM = {
    "send": "Sending a client request emails the client. Run it with dry_run=true, show the user the request (name, "
            "intro, items, who it goes to, reminders), get their yes for this request, then call again with confirm=true.",
    "edit": "Editing changes what the client sees in the request (no email goes out). Run it with dry_run=true, show the user the changes "
            "it lists, get their yes for them, then call again with confirm=true.",
}


def request_refusal(file: str, confirm: bool, dry_run: bool, action: str = "send") -> dict | None:
    """The gate for request_send and request_edit: an absolute markdown path, and confirm=true
    unless it is a dry run."""
    if not file or not Path(os.path.expanduser(file)).is_absolute():
        return {"ok": False, "error": "bad_args", "message": "file must be an absolute path to the request's markdown"}
    if confirm or dry_run:
        return None
    return {"ok": False, "error": "confirmation_required", "message": REQUEST_CONFIRM[action]}


@mcp.tool(annotations=READ)
async def taxdome_requests(client: str) -> dict:
    """A client's client requests (Requests tab, active ones), newest first: id, name, state
    (pending, in_progress, completed), progress (answered/total items), require_login, reminders."""
    return await run_cli(build_argv("requests", client))


@mcp.tool(annotations=READ)
async def taxdome_request_show(client: str, request_id: str) -> dict:
    """One client request: its settings, each item in order (id, kind, text, required, hint,
    answered, uploaded file names) and the whole request as markdown in the request_send format.
    Text answers are never returned."""
    return await run_cli(build_argv("request-show", client, str(request_id)))


@mcp.tool(annotations=WRITE)
async def taxdome_request_send(
    client: str,
    file: str,
    confirm: bool = False,
    dry_run: bool = False,
    require_login: bool = False,
    reminders: str | None = None,
    allow_duplicate: bool = False,
) -> dict:
    """Send a custom client request built from a markdown file (absolute path) to a client, exactly
    as the New client request panel's Send does. This EMAILS THE CLIENT's contacts with portal Login
    and Notify on. The markdown: '# Name' (request name), '## Intro' (plain-text intro),
    '## Heading' (large text block), '- item' (File upload, optional), '- item (required)', an
    indented line under an item (its hint), '- Q: question' (Text entry), '> note' (left out).
    Defaults: require_login false; reminders every 2 days, 3 times ("DAYS,COUNT" or "off" to
    change). Refused if the client already has a request with the same name (allow_duplicate=true
    overrides). Reads the request back and returns request_id and verified. REQUIRES confirm=true,
    given only after the user has seen the request in chat and said to send it. dry_run=true shows
    what would go out and to whom, and sends nothing."""
    refusal = request_refusal(file, confirm, dry_run)
    if refusal:
        return refusal
    return await run_cli(build_argv("request-send", client, os.path.expanduser(file), require_login=require_login,
                                    reminders=reminders, allow_duplicate=allow_duplicate, dry_run=dry_run))


@mcp.tool(annotations=WRITE)
async def taxdome_request_edit(
    client: str,
    request_id: str,
    file: str,
    confirm: bool = False,
    dry_run: bool = False,
    require_login: str | None = None,
    reminders: str | None = None,
    drop_answered: bool = False,
) -> dict:
    """Change a sent client request so it matches a markdown file (absolute path): the whole request
    as taxdome_request_show gives it, with the user's changes made. Emails no one: the client sees
    the edited request the next time they open it. Name, intro, item text, required,
    hints, added, removed and reordered items are all taken from the file; items that stay keep the
    client's uploads and answers. Blocks and an intro left unchanged keep formatting added in TaxDome.
    require_login ("on"/"off") and reminders ("DAYS,COUNT" or "off") change only when given.
    Removing an item the client has answered is refused unless drop_answered=true. Pending and
    in-progress requests only. Returns the changes and verified. REQUIRES confirm=true, given only
    after the user has seen the changes (dry_run=true lists them) and said yes."""
    refusal = request_refusal(file, confirm, dry_run, action="edit")
    if refusal:
        return refusal
    if require_login is not None and require_login not in ("on", "off"):
        return {"ok": False, "error": "bad_args", "message": 'require_login is "on" or "off"'}
    return await run_cli(build_argv("request-edit", client, str(request_id), os.path.expanduser(file),
                                    require_login=require_login, reminders=reminders,
                                    drop_answered=drop_answered, dry_run=dry_run))


DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=True)


def contact_refusal(confirm: bool, dry_run: bool, what: str) -> dict | None:
    if confirm or dry_run:
        return None
    return {"ok": False, "error": "confirmation_required",
            "message": f"{what} changes TaxDome. Run it with dry_run=true, tell the user the contact, the account and "
                       "the change, get their yes for this exact change, then call again with confirm=true."}


@mcp.tool(annotations=WRITE)
async def taxdome_contact_create(
    first_name: str | None = None,
    last_name: str | None = None,
    email: str | None = None,
    phone: str | None = None,
    middle_name: str | None = None,
    street: str | None = None,
    city: str | None = None,
    state: str | None = None,
    zip: str | None = None,
    link: list[str] | None = None,
    confirm: bool = False,
    dry_run: bool = False,
) -> dict:
    """Create a contact (first and/or last name; email, US phone, middle name and address
    optional) and optionally link it to accounts by client code (link: ["TC1"]). Refused if a
    contact with that email exists: use taxdome_contact_link for it. Emails no one; portal Login
    stays off. Reads the contact back and returns it with verified. REQUIRES confirm=true, given
    only after the user has said yes to this exact contact. dry_run=true shows it, creates nothing."""
    refusal = contact_refusal(confirm, dry_run, "Creating a contact")
    if refusal:
        return refusal
    return await run_cli(build_argv("contact-create", first=first_name, middle=middle_name, last=last_name,
                                    email=email, phone=phone, street=street, city=city, state=state, zip=zip,
                                    link=list(link or []), dry_run=dry_run))


@mcp.tool(annotations=WRITE)
async def taxdome_contact_update(
    contact: str,
    first_name: str | None = None,
    middle_name: str | None = None,
    last_name: str | None = None,
    new_email: str | None = None,
    phone: str | None = None,
    street: str | None = None,
    city: str | None = None,
    state: str | None = None,
    zip: str | None = None,
    confirm: bool = False,
    dry_run: bool = False,
) -> dict:
    """Change a contact's name, email, US phone or address; contact is its current email. Only
    the fields given change; "" clears middle name or an address field. Changing an email that
    is a portal login is refused (do that in TaxDome); removing the email or phone is refused.
    Emails no one. Returns before/after per field, read back, with verified. REQUIRES
    confirm=true, given only after the user has said yes to these exact changes. dry_run=true shows
    before and after and changes nothing."""
    refusal = contact_refusal(confirm, dry_run, "Changing a contact")
    if refusal:
        return refusal
    return await run_cli(build_argv("contact-update", contact, first=first_name, middle=middle_name, last=last_name,
                                    new_email=new_email, phone=phone, street=street, city=city, state=state, zip=zip,
                                    dry_run=dry_run))


@mcp.tool(annotations=WRITE)
async def taxdome_contact_link(client: str, contact: str, confirm: bool = False, dry_run: bool = False) -> dict:
    """Link an existing contact (by email) to an account, as the account's Contacts > Link does.
    Portal Login stays OFF and no one is emailed (taxdome_portal_access turns Login on). Every
    other contact and login on the account is sent back unchanged and checked afterwards.
    REQUIRES confirm=true, given only after the user has said yes to this exact link.
    dry_run=true checks it and changes nothing."""
    refusal = contact_refusal(confirm, dry_run, "Linking a contact")
    if refusal:
        return refusal
    return await run_cli(build_argv("contact-link", client, contact=contact, dry_run=dry_run))


@mcp.tool(annotations=DESTRUCTIVE)
async def taxdome_contact_unlink(client: str, contact: str, confirm: bool = False, dry_run: bool = False) -> dict:
    """Unlink a contact (by email) from an account, as the contact's Unlink menu item does. The
    contact itself and its other accounts stay. Refused if the contact has portal Login on that
    account (turn it off with taxdome_portal_access first). Emails no one. REQUIRES confirm=true,
    given only after the user has said yes to this exact unlink. dry_run=true changes nothing."""
    refusal = contact_refusal(confirm, dry_run, "Unlinking a contact")
    if refusal:
        return refusal
    return await run_cli(build_argv("contact-unlink", client, contact=contact, dry_run=dry_run))


@mcp.tool(annotations=DESTRUCTIVE)
async def taxdome_contact_delete(contact: str, confirm: bool = False, dry_run: bool = False) -> dict:
    """Delete a contact (by email) that is linked to NO account; one still linked is refused
    (unlink it first). This can't be undone in TaxDome. Emails no one. Confirmed by reading the
    contact back. REQUIRES confirm=true, given only after the user has said yes to deleting this
    exact contact. dry_run=true shows it and deletes nothing."""
    refusal = contact_refusal(confirm, dry_run, "Deleting a contact")
    if refusal:
        return refusal
    return await run_cli(build_argv("contact-delete", contact, dry_run=dry_run))


@mcp.tool(annotations=DESTRUCTIVE)
async def taxdome_request_delete(client: str, request_id: str, force: bool = False, confirm: bool = False,
                                 dry_run: bool = False) -> dict:
    """Delete one client request (id from taxdome_requests), as the Requests tab's Delete does.
    Emails no one. Refused if the client has uploaded files to it, unless force=true (needs
    the user's yes for this request after they see how many). Confirmed by listing the client's
    requests again. REQUIRES confirm=true, given only after the user has said yes to deleting this
    exact request. dry_run=true shows its name, state, progress and uploads and deletes nothing."""
    if not (confirm or dry_run):
        return {"ok": False, "error": "confirmation_required",
                "message": "Deleting a request changes TaxDome. Run it with dry_run=true, tell the user the request's name, "
                           "state, progress and uploads, get their yes for this exact request, then call again with confirm=true."}
    return await run_cli(build_argv("request-delete", client, str(request_id), force=force, dry_run=dry_run))


# ── documents and folders ───────────────────────────────────────────────────

DOC_REF = ("doc is the document's id, or its full path as taxdome_tree with documents=true shows it "
           "(\"Private/3. Tax/2025/W-2.pdf\").")


def doc_refusal(confirm: bool, dry_run: bool, what: str, tell: str = "the client, the document and the change") -> dict | None:
    if confirm or dry_run:
        return None
    return {"ok": False, "error": "confirmation_required",
            "message": f"{what} changes TaxDome. Run it with dry_run=true, tell the user {tell}, get their yes for this "
                       "exact change, then call again with confirm=true."}


@mcp.tool(annotations=WRITE)
async def taxdome_doc_rename(client: str, doc: str, name: str, confirm: bool = False, dry_run: bool = False) -> dict:
    """Rename a document, as Edit info's Save does. A name without the old extension gets it back.
    Notes, tags and linked invoices are sent back as they are. TaxDome has no per-file "visible
    to client" switch: what the client sees follows the folder, so use taxdome_doc_move for that.
    Emails no one. Read back with verified. """ + DOC_REF + """ REQUIRES confirm=true, given only
    after the user has said yes to this rename. dry_run=true shows before and after."""
    refusal = doc_refusal(confirm, dry_run, "Renaming a document")
    if refusal:
        return refusal
    return await run_cli(build_argv("doc-rename", client, doc, name, dry_run=dry_run))


@mcp.tool(annotations=WRITE)
async def taxdome_doc_move(client: str, doc: str, folder: str, confirm: bool = False, dry_run: bool = False) -> dict:
    """Move a document into another folder (full path, exact). The result says whether the client
    could see it before and after; moving into a folder the client can see shows it to them (no
    email goes out). Read back with verified. """ + DOC_REF + """ REQUIRES confirm=true, given
    only after the user has said yes to this move, including any visibility change. dry_run=true
    changes nothing."""
    refusal = doc_refusal(confirm, dry_run, "Moving a document", "the client, the document, both folders and "
                                                                  "any visibility change")
    if refusal:
        return refusal
    return await run_cli(build_argv("doc-move", client, doc, to=folder, dry_run=dry_run))


@mcp.tool(annotations=DESTRUCTIVE)
async def taxdome_doc_trash(client: str, doc: str, confirm: bool = False, dry_run: bool = False) -> dict:
    """Move a document to the client's trash, as Delete does. Trash is restorable with
    taxdome_doc_restore (taxdome_trash_list shows it). Emails no one. """ + DOC_REF + """
    REQUIRES confirm=true, given only after the user has said yes to deleting this document.
    dry_run=true deletes nothing."""
    refusal = doc_refusal(confirm, dry_run, "Deleting a document")
    if refusal:
        return refusal
    return await run_cli(build_argv("doc-trash", client, doc, dry_run=dry_run))


@mcp.tool(annotations=READ)
async def taxdome_trash_list(client: str) -> dict:
    """A client's trashed documents: id, name, the folder each restores to, when deleted. Anything
    here can be put back with taxdome_doc_restore, or destroyed with taxdome_doc_delete_forever."""
    return await run_cli(build_argv("trash", client))


@mcp.tool(annotations=WRITE)
async def taxdome_doc_restore(client: str, doc_id: str, confirm: bool = False, dry_run: bool = False) -> dict:
    """Put a trashed document (id from taxdome_trash_list) back in the folder it came from.
    Emails no one. Read back with verified. REQUIRES confirm=true, given only after the user has
    said yes. dry_run=true shows where it would go."""
    refusal = doc_refusal(confirm, dry_run, "Restoring a document")
    if refusal:
        return refusal
    return await run_cli(build_argv("doc-restore", client, str(doc_id), dry_run=dry_run))


@mcp.tool(annotations=DESTRUCTIVE)
async def taxdome_doc_delete_forever(client: str, doc_id: str, confirm: bool = False, dry_run: bool = False) -> dict:
    """PERMANENTLY destroy a document that is already in the trash (id from taxdome_trash_list).
    A document not in the trash is refused (taxdome_doc_trash it first). This can't be undone:
    the file is gone from TaxDome. REQUIRES confirm=true, given only after the user has said yes to
    destroying this exact file, having been told it can't be undone. dry_run=true deletes nothing."""
    refusal = doc_refusal(confirm, dry_run, "Deleting a document forever",
                          "the client, the file's name and that it can't be undone")
    if refusal:
        return refusal
    return await run_cli(build_argv("doc-delete-forever", client, str(doc_id), dry_run=dry_run))


@mcp.tool(annotations=WRITE)
async def taxdome_doc_notify(client: str, doc: str, message: str | None = None, confirm: bool = False,
                             dry_run: bool = False) -> dict:
    """EMAILS THE CLIENT a link to one document, as "Send individual link by email" does. Goes to
    the account's users who have notifications on (recipients); the document must be in a folder
    the client can see. message is an optional note, 550 characters at most. The result has
    sends_email and recipients. TaxDome keeps no copy of the email, so verified means it accepted
    it. """ + DOC_REF + """ REQUIRES confirm=true, given only after the user has seen the dry run
    (document, recipients, message) and said send."""
    refusal = doc_refusal(confirm, dry_run, "Emailing a document link", "the document, who gets the email and "
                                                                       "the message")
    if refusal:
        return refusal
    return await run_cli(build_argv("doc-notify", client, doc, message=message, dry_run=dry_run))


@mcp.tool(annotations=READ)
async def taxdome_doc_signature(client: str, doc: str) -> dict:
    """A document's e-signature request: status (requested, partially_signed, signed, voided),
    whether KBA is required, each signer and whether they have signed, and who is pending.
    """ + DOC_REF
    return await run_cli(build_argv("doc-signature", client, doc))


@mcp.tool(annotations=DESTRUCTIVE)
async def taxdome_doc_signature_void(client: str, doc: str, reason: str, notify_client: bool = False,
                                     confirm: bool = False, dry_run: bool = False) -> dict:
    """Void a document's signature request that is still waiting: signers who haven't signed no
    longer can. A voided request can't be reopened (a new request has to be sent in TaxDome).
    reason is kept on the firm's record. notify_client=true EMAILS the signers who haven't signed;
    off by default, then no one is emailed. """ + DOC_REF + """ REQUIRES confirm=true, given only
    after the user has said yes to voiding this request. dry_run=true shows the signers."""
    refusal = doc_refusal(confirm, dry_run, "Voiding a signature request",
                          "the document, who has and hasn't signed, that it can't be reopened and whether anyone is emailed")
    if refusal:
        return refusal
    return await run_cli(build_argv("doc-signature-void", client, doc, reason=reason, notify_client=notify_client,
                                    dry_run=dry_run))


@mcp.tool(annotations=WRITE)
async def taxdome_folder_create(client: str, path: str, confirm: bool = False, dry_run: bool = False) -> dict:
    """Create a folder at a full path whose parent exists ("Private/3. Tax/2026/4. Notes"). It
    takes its top folder's privacy; client_can_see says whether the client will see it. Top-level
    folders are refused. Emails no one. REQUIRES confirm=true after the user's yes. dry_run=true
    creates nothing."""
    refusal = doc_refusal(confirm, dry_run, "Creating a folder", "the client and the folder path")
    if refusal:
        return refusal
    return await run_cli(build_argv("folder-create", client, path, dry_run=dry_run))


@mcp.tool(annotations=WRITE)
async def taxdome_folder_rename(client: str, folder: str, name: str, confirm: bool = False,
                                dry_run: bool = False) -> dict:
    """Rename a folder (full path; not a top-level one). Everything inside stays. Emails no one.
    REQUIRES confirm=true after the user's yes. dry_run=true changes nothing."""
    refusal = doc_refusal(confirm, dry_run, "Renaming a folder", "the client, the folder and the new name")
    if refusal:
        return refusal
    return await run_cli(build_argv("folder-rename", client, folder, name, dry_run=dry_run))


@mcp.tool(annotations=WRITE)
async def taxdome_folder_move(client: str, folder: str, to: str, confirm: bool = False,
                              dry_run: bool = False) -> dict:
    """Move a folder and everything in it into another folder (full paths). Says whether that
    shows it to the client or hides it. Refused if the target already has a folder of that name.
    Emails no one. REQUIRES confirm=true after the user's yes, including any visibility change.
    dry_run=true moves nothing."""
    refusal = doc_refusal(confirm, dry_run, "Moving a folder", "the client, both folders, how many documents "
                                                                "and any visibility change")
    if refusal:
        return refusal
    return await run_cli(build_argv("folder-move", client, folder, to=to, dry_run=dry_run))


# ── organizers and checklists ───────────────────────────────────────────────


@mcp.tool(annotations=READ)
async def taxdome_organizers(client: str, archived: bool = False) -> dict:
    """A client's organizers: id, name, status (pending, submitted, sealed, archived), progress
    (answered / questions shown), linked checklist, dates. archived=true lists archived ones."""
    return await run_cli(build_argv("organizers", client, archived=archived))


@mcp.tool(annotations=READ)
async def taxdome_organizer_show(client: str, organizer_id: str, unanswered: bool = False) -> dict:
    """One organizer's questions and answers, section by section in order: the option text for
    choices, the file names for uploads, and whether each answer is reviewed. Answers to questions
    about an SSN, EIN, TIN, date of birth or bank/account number are hidden. unanswered=true also
    lists questions with no answer. Organizer contents stay in chat; never copy them into files."""
    return await run_cli(build_argv("organizer-show", client, str(organizer_id), unanswered=unanswered))


def organizer_refusal(confirm: bool, dry_run: bool, what: str) -> dict | None:
    if confirm or dry_run:
        return None
    return {"ok": False, "error": "confirmation_required",
            "message": f"{what} changes TaxDome. Run it with dry_run=true, tell the user what it changes, get their yes, "
                       "then call again with confirm=true."}


@mcp.tool(annotations=WRITE)
async def taxdome_organizer_review(client: str, organizer_id: str, section: str | None = None,
                                   question_ids: list[int] | None = None, confirm: bool = False,
                                   dry_run: bool = False) -> dict:
    """Mark organizer answers reviewed, as the Reviewed ticks do: the given question_ids, or one
    section's answers, or (neither given) every answered question. Firm only; emails no one.
    Read back with verified. REQUIRES confirm=true after the user's yes. dry_run=true lists them."""
    refusal = organizer_refusal(confirm, dry_run, "Reviewing organizer answers")
    if refusal:
        return refusal
    return await run_cli(build_argv("organizer-review", client, str(organizer_id), section=section,
                                    question=[str(q) for q in question_ids or []], dry_run=dry_run))


@mcp.tool(annotations=WRITE)
async def taxdome_organizer_unreview(client: str, organizer_id: str, section: str | None = None,
                                     question_ids: list[int] | None = None, confirm: bool = False,
                                     dry_run: bool = False) -> dict:
    """Clear the reviewed mark on organizer answers (question_ids, one section, or all). Firm only;
    emails no one. REQUIRES confirm=true after the user's yes. dry_run=true lists them."""
    refusal = organizer_refusal(confirm, dry_run, "Unreviewing organizer answers")
    if refusal:
        return refusal
    return await run_cli(build_argv("organizer-unreview", client, str(organizer_id), section=section,
                                    question=[str(q) for q in question_ids or []], dry_run=dry_run))


@mcp.tool(annotations=WRITE)
async def taxdome_organizer_archive(client: str, organizer_id: str, confirm: bool = False,
                                    dry_run: bool = False) -> dict:
    """Archive an organizer (taxdome_organizer_restore brings it back). Emails no one.
    REQUIRES confirm=true after the user's yes."""
    refusal = organizer_refusal(confirm, dry_run, "Archiving an organizer")
    if refusal:
        return refusal
    return await run_cli(build_argv("organizer-archive", client, str(organizer_id), dry_run=dry_run))


@mcp.tool(annotations=WRITE)
async def taxdome_organizer_restore(client: str, organizer_id: str, confirm: bool = False,
                                    dry_run: bool = False) -> dict:
    """Restore an archived organizer. Emails no one. REQUIRES confirm=true after the user's yes."""
    refusal = organizer_refusal(confirm, dry_run, "Restoring an organizer")
    if refusal:
        return refusal
    return await run_cli(build_argv("organizer-restore", client, str(organizer_id), dry_run=dry_run))


@mcp.tool(annotations=READ)
async def taxdome_checklists(client: str) -> dict:
    """A client's document checklists: id, name, type, period, draft or visible to the client,
    progress, linked organizers."""
    return await run_cli(build_argv("checklists", client))


@mcp.tool(annotations=READ)
async def taxdome_checklist_show(client: str, checklist_id: str) -> dict:
    """One checklist's items: uuid, document type, description, received (with the file's name),
    whether the client marked it missing or postponed, whether it's additional, roll-over."""
    return await run_cli(build_argv("checklist-show", client, str(checklist_id)))


@mcp.tool(annotations=WRITE)
async def taxdome_checklist_item_update(client: str, checklist_id: str, item: str, description: str | None = None,
                                        document_type: str | None = None, rollover: bool | None = None,
                                        confirm: bool = False, dry_run: bool = False) -> dict:
    """Change a checklist item's description, document type ("W-2", "1099-INT") or roll-over, as
    Edit checklist's Save does. item is its uuid or exact description (taxdome_checklist_show).
    Emails no one; a client who can see the checklist sees the change. Postponing an item and
    marking one additional are client-only in TaxDome, so they aren't here. REQUIRES confirm=true
    after the user's yes. dry_run=true shows before and after."""
    refusal = organizer_refusal(confirm, dry_run, "Changing a checklist item")
    if refusal:
        return refusal
    return await run_cli(build_argv("checklist-item-update", client, str(checklist_id), item, description=description,
                                    type=document_type, rollover=None if rollover is None else ("on" if rollover else "off"),
                                    dry_run=dry_run))


@mcp.tool(annotations=WRITE)
async def taxdome_checklist_item_add(client: str, checklist_id: str, document_type: str, description: str = "",
                                     rollover: bool = True, confirm: bool = False, dry_run: bool = False) -> dict:
    """Add an item (document type such as "W-2", optional description) to a checklist. Emails no
    one; a client who can see the checklist sees it. REQUIRES confirm=true after the user's yes."""
    refusal = organizer_refusal(confirm, dry_run, "Adding a checklist item")
    if refusal:
        return refusal
    return await run_cli(build_argv("checklist-item-add", client, str(checklist_id), type=document_type,
                                    description=description or None, rollover="on" if rollover else "off",
                                    dry_run=dry_run))


@mcp.tool(annotations=DESTRUCTIVE)
async def taxdome_checklist_item_delete(client: str, checklist_id: str, item: str, confirm: bool = False,
                                        dry_run: bool = False) -> dict:
    """Remove an item from a checklist. A file the client uploaded for it stays in their documents.
    Emails no one. REQUIRES confirm=true after the user's yes for this item."""
    refusal = organizer_refusal(confirm, dry_run, "Deleting a checklist item")
    if refusal:
        return refusal
    return await run_cli(build_argv("checklist-item-delete", client, str(checklist_id), item, dry_run=dry_run))


# ── tax return delivery ──────────────────────────────────────────────────────


def return_refusal(confirm: bool, dry_run: bool, what: str, tell: str = "the delivery and the change") -> dict | None:
    if confirm or dry_run:
        return None
    return {"ok": False, "error": "confirmation_required",
            "message": f"{what} changes TaxDome. Run it with dry_run=true, tell the user {tell}, get their yes for this "
                       "exact delivery, then call again with confirm=true."}


@mcp.tool(annotations=READ)
async def taxdome_returns(client: str) -> dict:
    """A client's tax return deliveries, newest first: id, the return PDF, state (draft, sent,
    approved, changes requested), sent and approved dates, tax due and refund totals, linked
    invoices, signature status, approval and reminders. state is the delivery, not e-signature:
    read signature for that."""
    return await run_cli(build_argv("returns", client))


@mcp.tool(annotations=READ)
async def taxdome_return_show(client: str, return_id: str) -> dict:
    """One delivery: its PDF and folder (and whether the client can see that folder), intro title
    and text, the message for the client, invoices, signature status, approval and reminders."""
    return await run_cli(build_argv("return-show", client, str(return_id)))


@mcp.tool(annotations=WRITE)
async def taxdome_return_draft(client: str, doc: str, intro_title: str | None = None, intro_text: str | None = None,
                               confirm: bool = False, dry_run: bool = False) -> dict:
    """Start a DRAFT tax return delivery on an uploaded return PDF, as the Docs row menu's
    "Prepare tax return delivery" does, and optionally set its intro (a blank line in intro_text
    starts a new paragraph). Emails no one; the client sees nothing until taxdome_return_send.
    TaxDome's AI starts reading the PDF when the draft is made, as in the UI. Refused if the PDF
    already has a delivery. The firm has no delivery templates, so none is applied. """ + DOC_REF + """
    REQUIRES confirm=true after the user's yes. dry_run=true shows the PDF and intro."""
    refusal = return_refusal(confirm, dry_run, "Starting a tax return delivery", "the client, the PDF and the intro")
    if refusal:
        return refusal
    return await run_cli(build_argv("return-draft", client, doc, intro_title=intro_title, intro=intro_text,
                                    dry_run=dry_run))


@mcp.tool(annotations=WRITE)
async def taxdome_return_intro(client: str, return_id: str, title: str, text: str, confirm: bool = False,
                               dry_run: bool = False) -> dict:
    """Replace a DRAFT delivery's intro (title and text; a blank line starts a new paragraph).
    Sent deliveries are refused. Emails no one. Read back with verified. REQUIRES confirm=true
    after the user's yes; dry_run=true shows before and after."""
    refusal = return_refusal(confirm, dry_run, "Changing a delivery's intro", "the intro before and after")
    if refusal:
        return refusal
    return await run_cli(build_argv("return-intro", client, str(return_id), title=title, text=text, dry_run=dry_run))


@mcp.tool(annotations=WRITE)
async def taxdome_return_send(client: str, return_id: str, message: str | None = None, reminders: bool = True,
                              every_days: int = 3, count: int = 3, confirm: bool = False,
                              dry_run: bool = False) -> dict:
    """Send a DRAFT tax return delivery to the client, as "Send to client" does. This EMAILS THE
    CLIENT: TaxDome notifies the account's portal users who have notifications on (recipients), and
    a drafted signature request is sent to its signers. message is the email's custom message, 300
    characters at most; reminders default on, every 3 days, 3 times. Refused unless it is a draft
    whose PDF is in a folder the client can see and TaxDome's AI has finished reading it. Read
    back with verified. REQUIRES confirm=true, given only after the user has seen the dry run
    (PDF, who is emailed, message, intro, reminders, invoice, signature) and said yes to sending
    this exact return."""
    if not confirm and not dry_run:
        return {"ok": False, "error": "confirmation_required",
                "message": "Sending a tax return emails the client. Run it with dry_run=true, show the user the PDF, "
                           "who is emailed, the message, the intro, reminders, invoice and signature request, get their "
                           "yes for this exact return, then call again with confirm=true."}
    return await run_cli(build_argv("return-send", client, str(return_id), message=message or None,
                                    reminders="on" if reminders else "off", every=every_days, count=count,
                                    dry_run=dry_run))


@mcp.tool(annotations=WRITE)
async def taxdome_return_lock(client: str, return_id: str, invoice: str, confirm: bool = False,
                              dry_run: bool = False) -> dict:
    """Lock a delivery's PDF behind an UNPAID invoice (Link invoice): the client can't open,
    download or sign it until that invoice is paid. invoice is its number or id; only unpaid
    invoices can be linked. Built from the web app's code and not yet tried live (no unpaid
    invoice existed to test with), so check verified. REQUIRES confirm=true after the user's yes."""
    refusal = return_refusal(confirm, dry_run, "Locking a tax return", "the delivery and the invoice")
    if refusal:
        return refusal
    return await run_cli(build_argv("return-lock", client, str(return_id), invoice=str(invoice), dry_run=dry_run))


@mcp.tool(annotations=DESTRUCTIVE)
async def taxdome_return_unlock(client: str, return_id: str, confirm: bool = False, dry_run: bool = False) -> dict:
    """Unlink the invoice a delivery's PDF is locked behind. The client can then view, download and
    sign the return whether or not the invoice is paid; locking again doesn't take back a copy
    they downloaded. Built from the web app's code and not yet tried live, so check verified.
    REQUIRES confirm=true after the user's yes knowing that."""
    refusal = return_refusal(confirm, dry_run, "Unlocking a tax return", "the delivery, the invoice, and that the "
                                                                          "client can then open it unpaid")
    if refusal:
        return refusal
    return await run_cli(build_argv("return-unlock", client, str(return_id), dry_run=dry_run))


@mcp.tool(annotations=DESTRUCTIVE)
async def taxdome_return_delete(client: str, return_id: str, confirm: bool = False, dry_run: bool = False) -> dict:
    """Delete a tax return delivery for good, even a sent one: its intro, summary and signature
    request go with it and nothing brings them back. The PDF goes to the trash, where
    taxdome_doc_restore brings it back without the delivery. Emails no one. REQUIRES confirm=true
    after the user's yes knowing that; dry_run=true shows the delivery and warns if it was sent."""
    refusal = return_refusal(confirm, dry_run, "Deleting a tax return delivery",
                             "the delivery, that it can't be undone, and whether it was sent")
    if refusal:
        return refusal
    return await run_cli(build_argv("return-delete", client, str(return_id), dry_run=dry_run))


@mcp.tool(annotations=LOCAL)
async def taxdome_cleanup(older_than: str | None = None) -> dict:
    """Delete scratch downloads on this Mac: all of them, or only those older than e.g. "24h",
    "30m", "2d". Anything older than 24 hours is removed automatically anyway."""
    return await run_cli(build_argv("cleanup", older_than=older_than))


def main() -> None:
    mcp.run("stdio")


if __name__ == "__main__":
    main()
