# taxdome-tool

Scripted access to your firm's TaxDome portal from a Mac, as a command line (`taxdome`) and a local
MCP tool server (`taxdome-mcp`), so Claude can look up clients and contacts, read folder trees,
download and upload documents, and work with proposals, client requests, organizers, checklists and
tax return deliveries without TaxDome's paid API. Every command prints one JSON object and never
asks a question.

It signs in as you, in its own Chrome profile, and makes the same requests the TaxDome web app makes.

**Before you use it**

- This is an unofficial tool, not made or supported by TaxDome. It relies on the web app's internal
  requests, which can change without notice. Check that using it fits your TaxDome agreement.
- It works on real client data with your own access. Many commands write, and some email clients.
  Start with `--dry-run` and a test client.
- It is built and used on macOS only.
- Live-tested on test clients in December 2026, with two exceptions: `return-send` has only been run
  as a dry run, and `return-lock` / `return-unlock` haven't been run against a real invoice.

[ENDPOINTS.md](ENDPOINTS.md) lists the web-app requests it makes and how to record more.

## Install

[INSTALL.md](INSTALL.md) has every step, including adding it to Claude. In short:

```bash
git clone https://github.com/dlb1177/taxdome-tool.git
cd taxdome-tool
uv sync --extra server
mkdir -p ~/Library/Application\ Support/taxdome-tool
echo "https://portal.yourfirm.com" > ~/Library/Application\ Support/taxdome-tool/portal_url
uv run taxdome login
uv run taxdome status
```

`--extra server` installs the MCP library for the tool server; the command line works without it.

It drives the installed Google Chrome (`/Applications/Google Chrome.app`); no separate
browser download is needed. Set `TAXDOME_CHROME` to use a different Chrome binary.

## Where things live

Nothing the tool downloads or remembers is in this repo. All of it is under
`~/Library/Application Support/taxdome-tool/` (override with `TAXDOME_TOOL_HOME`):

| Name | What |
| --- | --- |
| `portal_url` | Your firm's TaxDome portal address, one line. `TAXDOME_BASE` overrides it |
| `instructions.md` | Optional: your firm's own notes for Claude, added to the tool server's instructions |
| `profile/` | The tool's own Chrome profile, holding the TaxDome sign-in |
| `scratch/` | Downloads. Anything older than 24 h is deleted at the start of every command |
| `logs/` | One line per command: name, result, counts, file names. Never file contents |
| `debug/` | Screenshots saved when a page step breaks, and `record` HAR files. Cleaned like scratch |

Set `TAXDOME_SCRATCH` to put downloads in another folder instead of `scratch/`, for example
`~/taxdome-downloads`, a plain folder a linked Claude chat can be given access to. The
sign-in, logs and debug screenshots stay where they are. Each download is its own job folder
holding a `.taxdome-download` marker file, and cleanup (the 24-hour automatic one and
`taxdome cleanup`) deletes only folders with that marker. Anything else you keep in that
folder is never touched.

## Signing in: `taxdome login`

```bash
uv run taxdome login
```

Opens a normal, visible Chrome window on the tool's profile. Click **Log in with Google**
and sign in. The window closes itself about 5 seconds after the portal loads. The tool never
types a password, never touches a two-factor code and never clicks a consent screen.

- **"Multiple sessions in progress"**: TaxDome caps how many sessions one login may have.
  If it shows this screen, pick a session to log out of in the window. Ending your own
  browser's session only means signing in again there.
- If Chrome offers to make a work profile for the Google account, accept. The tool follows
  whichever profile Chrome last used inside its own folder.
- When the session expires, every command fails with `"error": "signed_out"`. Run `login`
  again.
- TaxDome allows two sessions per login, and the user always holds one. Any third sign-in, such
  as Claude's browser panel, takes this tool's session. The next command then fails with
  `"error": "session_ended"` (TaxDome answers 409 once), and the ones after it with
  `signed_out`. `status` reports `"reason": "session_ended"` when it sees the 409. Run `login`
  again, and never open TaxDome in Claude's browser panel.

## Commands

All output is JSON. Exit code 0 = success, 1 = known failure (`ok: false` with an `error`
code and `message`), 2 = unexpected failure.

| Command | Does |
| --- | --- |
| `status` | `{"signed_in": true/false}` |
| `login [--wait SECONDS]` | See above |
| `lookup <name or code>` | Matching clients with their code, best match first, from TaxDome's own client search |
| `tree <client> [--documents]` | Folder tree with TaxDome's document counts (`docs` counts everything beneath a folder). `client_access` on each top folder says what the client can see (`read_write`, `read`, `forbidden`). `--documents` adds each file's name and size |
| `download <client> [--folder "A/B/C"]` | Downloads one folder and everything beneath it (default: the whole client) into a new scratch folder. Returns a manifest: `name`, `path`, `relative_path`, `folder`, `taxdome_folder`, `size` |
| `upload <client> --folder "A/B/C" [--notify] [--dry-run] <files...>` | Uploads each file into that folder through the portal's upload dialog, one file per dialog. **Notify client stays off** unless `--notify` is given. Each file is confirmed by reading the folder back from TaxDome (name and size). `--dry-run` does everything except click Upload |
| `contacts <search> [--client <client>]` | Contacts whose name, company or email contains the search, each with its email(s), phone(s), address, tags and linked accounts (`code`, `name`). `--client TC1` (with or without a search) lists only the contacts linked to that client. At most 50 are returned; `count` is the full number |
| `proposals <client>` | The client's proposals, newest first: `id`, `name`, `state` (`draft`, `created`, `signed`, `deposit_required`), dates, `signed_at`, each signer's email and whether they signed, and counts of packages, services and invoices |
| `proposal-pdf <client> <id>` | Downloads TaxDome's own PDF of that proposal (the row menu's Download, not print-to-PDF) into a new scratch folder. Returns `name`, `path`, `size`. Refuses an id that belongs to another client |
| `account <client>` | The account's name, type, tags, linked contacts (name, email) with portal Login and Notify, and every custom field as `{name, type, value, options}`. Sensitive fields are left out |
| `set-fields <client> --field "Name=Value" ... [--dry-run]` | **Write, firm only.** Sets account custom fields. Each field must exist (the error lists those that do); a dropdown value must match an option exactly (the error lists them); a number may carry `$` and `,`; `"Name="` clears it. Reads the account back and returns `before`, `requested` and `after` per field with `verified` |
| `templates` | The proposal templates: `id`, `name`, the `proposal_name` the client sees, `has_deposit`, `has_packages` |
| `proposal-show <client> <id>` | One proposal in full: state, name, signature rule, signers, the intro as the client reads it (shortcodes filled from the account), each invoice (one-time or recurring, when it issues, lines with service, description, rate, qty, amount), deposit settings, `charged_at_signing` with its basis, `zero_lines` and `unresolved_shortcodes`. Refuses an id that belongs to another client |
| `proposal-draft <client> --template "<name or id>" [--line "Service=Rate" ...] [--allow-zero] [--dry-run]` | **Write, firm only.** Saves a draft from the template exactly as New proposal → Template → Save draft does, with each `--line` setting that invoice line's rate (matched by exact service name). Refused before saving if any line would be $0.00, unless `--allow-zero`. Returns the draft as `proposal-show` sees it, with `verified`. If a shortcode is left unfilled it fails with `bad_args` naming the missing fields and leaves the draft in place. `--intro-file PATH` replaces the intro with plain text; `--no-invoices` leaves out the invoices (fee already paid). Never sends |
| `proposal-send <client> <id> [--dry-run]` | **Write, emails the client.** Sends a draft exactly as its Send does (same signers, email text and reminders). Refused (`refused`) unless it is this client's draft with no $0 line, no unfilled shortcode (intro, invoices or email) and something charged at signing. `--dry-run` returns `would_send`: the signers' names and emails, the email text, reminders, `charged_at_signing` and the price the intro states. After sending it reads the proposal back and returns its `state` (`created`) and `sent_at` (TaxDome keeps no separate send time, so this is when the proposal last changed). A sent proposal can't be deleted by the tool; the user removes it by hand. Never sign one: signing charges the saved card |
| `proposal-delete <client> <id> [--dry-run]` | **Write.** Deletes a draft. Any other state is `refused`. Confirms by listing the client's proposals again |
| `create-account --name "Sample, Alex" --type individual\|company\|other [--contact "First=..;Last=..;Email=..;Phone=.."] [--tag NAME] [--field "Name=Value"] [--dry-run]` | **Write, firm only.** Refused (`ambiguous`, listing it) if an account with that name exists. Each contact's email is searched first: an existing contact is linked as it is, not duplicated; otherwise a new contact is made. Tags and fields must exist. Uses the firm's default folder template and default assignees, as the New account dialog does. **Login and Notify stay off** and no invite is sent. Reads the account back and returns the new code, `account`-style details and `verified`. A new contact also takes `Phone` (US, 10 digits), `Middle`, `Street`, `City`, `State`, `Zip`; an existing one is linked unchanged |
| `portal-access <client> --contact EMAIL [--login on\|off] [--notify on\|off] [--dry-run]` | **Write; Login on emails the contact a portal invite.** Changes one contact's portal Login and Notify on that account (Notify needs Login). Every other login is sent back unchanged and checked afterwards (`other_logins_changed`). Reads both settings back and returns before and after with `verified` |
| `contact-create --first F --last L [--email E] [--phone 612-555-0142] [--middle M] [--street S --city C --state MN --zip Z] [--link CLIENT ...] [--dry-run]` | **Write, firm only; emails no one.** Creates a contact as New contact does, and links it to each `--link` account (portal Login stays off). Refused (`refused`, listing it) if a contact with that email exists: link it with `contact-link` instead. Phones are US only. Reads the contact back: `verified` |
| `contact-update <email> [--first ..] [--middle ..] [--last ..] [--new-email ..] [--phone ..] [--street ..] [--city ..] [--state ..] [--zip ..] [--dry-run]` | **Write, firm only; emails no one.** Changes only the fields given (`""` clears middle name or an address field), as Edit contact does. Refused: removing the email or phone, and changing an email that is a portal login (do that in TaxDome). Returns each field's before, requested and after, read back, with `verified`; `other_fields_changed` if anything else moved |
| `contact-link <client> --contact EMAIL [--dry-run]` | **Write, firm only; emails no one.** Links an existing contact to the account, as Link does. Portal Login stays off. Every other link and login is sent back unchanged and checked afterwards |
| `contact-unlink <client> --contact EMAIL [--dry-run]` | **Write, firm only; emails no one.** Unlinks the contact from that account; the contact and its other accounts stay. Refused if it has portal Login on that account (turn it off with `portal-access` first) |
| `contact-delete <email> [--dry-run]` | **Write; can't be undone.** Deletes a contact linked to no account (a linked one is refused: unlink it first). Waits until TaxDome reads it back as gone |
| `requests <client>` | The client's requests (Requests tab), newest first: `id`, `name`, `state` (pending, in_progress, completed), `progress` (answered/total), `require_login`, `reminders` |
| `request-show <client> <id>` | One request: its settings, each item in order (`id`, kind, text, required, hint, `answered`, uploaded file names) and the whole request as `markdown` in the format below. Typed answers are never returned |
| `request-send <client> <file.md> [--require-login] [--reminders DAYS,COUNT\|off] [--allow-duplicate] [--dry-run]` | **Write, emails the client.** Sends a custom request built from the markdown (below), exactly as the New client request panel's Send does: it is created `pending` and the contacts with portal Login and Notify on are emailed. Defaults: Require login off, reminders every 2 days, 3 times. Refused if the client already has a request with that name. Reads it back: `request_id`, `to`, `verified`. `--dry-run` shows every item, the settings and who would be emailed |
| `request-edit <client> <id> <file.md> [--require-login on\|off] [--reminders DAYS,COUNT\|off] [--drop-answered] [--dry-run]` | **Write, the client sees the change; no email goes out.** Makes a pending or in-progress request match the markdown: `request-show`'s markdown, changed. Lists the `changes` (name, intro, item text, required, hints, added, removed, reordered); login and reminders change only when given. Items that stay keep the client's uploads and answers; removing an answered item is refused without `--drop-answered`. Reads it back: `verified` |
| `request-delete <client> <id> [--force] [--dry-run]` | **Write; emails no one.** Deletes a request, as its row menu's Delete does. The dry run shows its name, state, progress, files uploaded and items answered. Refused if the client uploaded files to it, unless `--force`. Confirms by listing the client's requests again |
| `doc-rename <client> <doc> <name> [--dry-run]` | **Write, firm only.** Renames a document as Edit info does; a name without the old extension gets it back. `<doc>` is the document id or its full path (`"Private/3. Tax/2025/W-2.pdf"`) |
| `doc-move <client> <doc> --to "A/B" [--dry-run]` | **Write.** Moves a document; `visibility_change` says when that shows it to the client or hides it (no email either way) |
| `doc-trash <client> <doc> [--dry-run]`, `trash <client>`, `doc-restore <client> <id> [--dry-run]` | **Write.** To the trash, list the trash, bring one back to its folder |
| `doc-delete-forever <client> <id> [--dry-run]` | **Write; can't be undone.** Only for a document already in the trash |
| `doc-notify <client> <doc> [--message ..] [--dry-run]` | **Write, emails the client** a link to the document ("Send individual link by email"): the account's users with notifications on. Refused from a folder the client can't see. Message up to 550 characters |
| `doc-signature <client> <doc>`, `doc-signature-void <client> <doc> --reason .. [--notify-client] [--dry-run]` | A document's signature request (who signed, who hasn't); void a waiting one (can't be reopened; emails no one unless `--notify-client`) |
| `folder-create <client> "A/B/New"`, `folder-rename <client> "A/B" <name>`, `folder-move <client> "A/B" --to "A/C"` (each `[--dry-run]`) | **Write.** Top-level folders are refused: they set what the client sees. A move says if it shows or hides the folder |
| `organizers <client> [--archived]`, `organizer-show <client> <id> [--unanswered]` | A client's organizers (status, progress, dates); one organizer's questions and answers in order, with upload file names. Questions about SSN, EIN, birth date or bank numbers are hidden |
| `organizer-review` / `organizer-unreview <client> <id> [--section ..] [--question N ...] [--dry-run]` | **Write, firm only.** Marks answers reviewed or not: a section, some questions, or every answered question |
| `organizer-archive` / `organizer-restore <client> <id> [--dry-run]` | **Write.** Archive an organizer or bring it back |
| `checklists <client>`, `checklist-show <client> <id>` | A client's document checklists; one checklist's items (type, description, received, missing reason) |
| `checklist-item-update <client> <id> <item> [--description ..] [--type ..] [--rollover on\|off]`, `checklist-item-add <client> <id> --type .. [--description ..]`, `checklist-item-delete <client> <id> <item>` (each `[--dry-run]`) | **Write; emails no one.** `<item>` is its uuid or exact description; an uploaded file stays when its item is deleted. Postponing and marking additional are client-only in TaxDome |
| `returns <client>`, `return-show <client> <id>` | Tax return deliveries: PDF, state (draft, sent, approved, changes requested), tax due and refund, invoices, signature, reminders; one delivery adds its folder, intro and message |
| `return-draft <client> <doc> [--intro-title ..] [--intro ..] [--dry-run]` | **Write; emails no one.** Starts a draft delivery on an uploaded return PDF, as "Prepare tax return delivery" does, and sets its intro (a blank line starts a paragraph). TaxDome's AI starts reading the PDF |
| `return-intro <client> <id> --title .. --text .. [--dry-run]` | **Write.** Replaces a draft's intro |
| `return-send <client> <id> [--message ..] [--reminders on\|off] [--every 3] [--count 3] [--dry-run]` | **Write, emails the client.** Sends a draft as "Send to client" does. The PDF must be in a folder the client can see. The dry run lists who is emailed (users with notifications on), the message, intro, reminders, invoice and any signature request it would send |
| `return-lock <client> <id> --invoice N`, `return-unlock <client> <id>` (each `[--dry-run]`) | **Write.** Lock the PDF behind an unpaid invoice, or unlink it (the client can then open it unpaid) |
| `return-delete <client> <id> [--dry-run]` | **Write; can't be undone.** Deletes a delivery, even a sent one; its PDF goes to the trash |
| `record [--start /app] [--visit PATH ...] [--wait SECONDS]` | For building and repairs only. Opens a visible window on the tool's own profile (so it bumps no session) and records the web app's requests to `debug/<time>-record.har` while someone acts by hand on a test client. Cookies, CSRF tokens and sensitive values are stripped before saving |
| `cleanup [--older-than 24h]` | Deletes scratch downloads (all of them when no age is given) |

`<client>` is a client code (`TC1`) or a name that matches exactly one client.
Folder paths match exactly, then case-insensitively, then by a unique prefix
(`"Private/3. Tax/2025/1. PBC"`, `"private/3./2025"`). Write a literal `/` in a folder name
as `\/`.

`upload` details:

- The folder must already exist; the tool checks before opening the dialog, and the error
  lists the folders that do exist.
- In the dialog it expands one level at a time and picks each folder only among the children
  of the one above, so `2025/1. PBC` can't land in `2024/1. PBC`. It confirms the "Selected"
  badge is on exactly that row before going on.
- "Notify client" is set and read back before Upload is clicked. Folders the client can't see
  (`client_access: forbidden`, e.g. Private) have no such toggle: the result says
  `"notify_client": "not_offered"`, and `--notify` there is refused.
- After the upload, each file's `taxdome_notification` is TaxDome's own record of whether the
  client was told: `"quiet"` means no notification, `"sent"` means notified. If notify was off
  and TaxDome reports anything other than `"quiet"`, the result carries a `warning`.
- `client_can_see_folder` in the result says whether the client can open the folder.
- If a document with the same name is already there, TaxDome keeps both; the result notes it.
- The page stays open until TaxDome lists the file (up to 300 s), because closing it cancels
  an upload in flight.
- Anything a client can see is a write to them: Claude confirms with the user before uploading.

Client request details:

- TaxDome has no draft for a client request: Send creates it and emails the client in one step.
  So the user reviews the request in chat (Claude shows the dry run) and the tool sends it on their
  yes. He can still change it in TaxDome afterwards, or ask Claude to (`request-edit`). An edit
  emails no one: the client just sees the edited request the next time they open the link.
- `request-send` posts the same body as the panel's Send, recorded on a test client; a unit test holds it
  to that recording field for field. `request-edit` sends the same PATCH as the edit panel's
  Save, with every item: kept ones with their ids (so uploads and answers stay with them), new
  ones without, removed ones as `{"id", "_destroy": true}`. Turning reminders off sends
  `{"_destroy": true}`. Both were checked on a test client by reading the request back.
- How `request-edit` matches the file's items to the request's: unchanged items match exactly; in
  a stretch that changed, a new item takes the place of the old item of the same type with the
  closest wording (an edit in place, reported as `text 'old' -> 'new'`, with a note when that
  item already has answers). An item moved elsewhere keeps its id only if its wording is
  unchanged; moved and reworded is a removal and an addition. Blocks and an intro left
  unchanged go back exactly as TaxDome has them, so formatting added in TaxDome survives.
- Requests with other item types (radio buttons, dates, ...) are shown by `request-show` as
  `- [kind] text` lines; the tool refuses to edit them (change those in TaxDome).
- The markdown:

  ```markdown
  # Request name                       the title the client sees
  > note                               notes for yourself; never put in the request
  ## Intro                             plain-text intro: each line a line, a blank line a blank line
  ## 1. Entity LLC (1065)              a heading: a Text block in large type
  Plain text                           a Text block in normal type
  - Item                               a File upload, Required off
  - Item (required)                    Required on ("(optional)" is accepted too)
    indented line                      that item's hint (shown under the item)
  - Q: question                        a Text entry (an open-ended answer)
  ```

  Text before the first `##` counts as intro too. `**bold**` and backticks are dropped, since
  the item fields are plain text.

`download` checks every file's size against TaxDome's record and compares the file count
with TaxDome's own count. `complete: true` means both matched. Otherwise you get
`error: "download_incomplete"` with a `failures` list, or a `warning`.

Writes: every write takes `--dry-run`, which prints exactly what would change and changes
nothing, and every write reads its result back from TaxDome and returns `verified`. Saving
custom fields sends the account's whole list back (TaxDome clears any field left out), so
`set-fields` sends every current value with only the requested ones changed, reports
`other_fields_changed` if anything else moved, and refuses (`refused`) when the account holds
a value in a sensitive field. `proposal-draft` can only draft templates whose shape has been
recorded: packages holding one-time invoices. Others are refused with `bad_args` until they
are recorded with `record`. Saving an account's contact form in TaxDome (PATCH with
`users_attributes`) turns Login back on for every email it lists, so the tool never uses it;
portal settings go through the Login and Notify toggles' own request.

Error codes: `not_configured` (no portal address set yet), `signed_out`, `session_ended` (another sign-in took this tool's session; run
`login`), `not_found`, `ambiguous` (with `details.candidates`), `busy` (another command holds
the browser, or a `login` or `record` window is open), `forbidden`, `timeout`,
`taxdome_error`, `download_incomplete`, `bad_args`, `rejected` (TaxDome refused a write;
`details.errors` holds its own messages), `refused` (a write the tool won't make, such as
deleting a proposal that isn't a draft), `confirmation_required` (an MCP write tool called
without `confirm=true`), `internal`.

## The tool server (MCP)

`taxdome-mcp` is a local stdio MCP server, so Claude calls the tool directly instead of typing
commands. Each tool runs the matching `taxdome` command in a child process and returns its JSON,
so the server holds no TaxDome logic of its own and behaves exactly like the command line.

| Tool | Command |
| --- | --- |
| `taxdome_status`, `taxdome_login` | `status`, `login` |
| `taxdome_lookup(query)` | `lookup` |
| `taxdome_tree(client, documents)` | `tree` |
| `taxdome_download(client, folder)` | `download` |
| `taxdome_upload(client, folder, files, confirm, notify, dry_run)` | `upload` |
| `taxdome_contacts(query, client)` | `contacts` |
| `taxdome_proposals(client)`, `taxdome_proposal_pdf(client, proposal_id)` | `proposals`, `proposal-pdf` |
| `taxdome_account(client)` | `account` |
| `taxdome_set_fields(client, fields, confirm, dry_run)` | `set-fields` (`fields` is `{"Name": "Value"}`) |
| `taxdome_templates()` | `templates` |
| `taxdome_proposal_show(client, proposal_id)` | `proposal-show` |
| `taxdome_proposal_draft(client, template, lines, confirm, dry_run, allow_zero)` | `proposal-draft` (`lines` is `{"Service": "Rate"}`) |
| `taxdome_proposal_send(client, proposal_id, confirm, dry_run)` | `proposal-send` |
| `taxdome_create_account(name, account_type, contacts, tags, fields, confirm, dry_run)` | `create-account` (`contacts` is `[{"First", "Last", "Email", "Phone"}]`) |
| `taxdome_portal_access(client, contact, login, notify, confirm, dry_run)` | `portal-access` (`login`, `notify` are `"on"` / `"off"`) |
| `taxdome_proposal_delete(client, proposal_id, confirm, dry_run)` | `proposal-delete` |
| `taxdome_requests(client)` | `requests` |
| `taxdome_request_show(client, request_id)` | `request-show` |
| `taxdome_request_send(client, file, confirm, dry_run, require_login, reminders, allow_duplicate)` | `request-send` (`file` absolute) |
| `taxdome_request_edit(client, request_id, file, confirm, dry_run, require_login, reminders, drop_answered)` | `request-edit` (`file` absolute; `require_login` is `"on"` / `"off"`) |
| `taxdome_request_delete(client, request_id, force, confirm, dry_run)` | `request-delete` |
| `taxdome_contact_create(first_name, last_name, email, phone, middle_name, street, city, state, zip, link, confirm, dry_run)` | `contact-create` (`link` is `["TC1"]`) |
| `taxdome_contact_update(contact, first_name, middle_name, last_name, new_email, phone, street, city, state, zip, confirm, dry_run)` | `contact-update` |
| `taxdome_contact_link(client, contact, confirm, dry_run)`, `taxdome_contact_unlink(...)` | `contact-link`, `contact-unlink` |
| `taxdome_contact_delete(contact, confirm, dry_run)` | `contact-delete` |
| `taxdome_doc_rename`, `_doc_move`, `_doc_trash`, `_trash_list`, `_doc_restore`, `_doc_delete_forever`, `_doc_notify`, `_doc_signature`, `_doc_signature_void` | `doc-*`, `trash` |
| `taxdome_folder_create`, `_folder_rename`, `_folder_move` | `folder-*` |
| `taxdome_organizers`, `_organizer_show`, `_organizer_review`, `_organizer_unreview`, `_organizer_archive`, `_organizer_restore` | `organizer*` |
| `taxdome_checklists`, `_checklist_show`, `_checklist_item_update`, `_checklist_item_add`, `_checklist_item_delete` | `checklist*` |
| `taxdome_returns`, `_return_show`, `_return_draft`, `_return_intro`, `_return_send`, `_return_lock`, `_return_unlock`, `_return_delete` | `returns`, `return-*` |
| `taxdome_cleanup(older_than)` | `cleanup` |

Every write tool (`taxdome_upload`, `taxdome_set_fields`, `taxdome_proposal_draft`,
`taxdome_proposal_send`, `taxdome_proposal_delete`, `taxdome_create_account`,
`taxdome_portal_access`, `taxdome_request_send`, `taxdome_request_edit`, `taxdome_request_delete`,
the five `taxdome_contact_*` writes, and every document, folder, organizer, checklist and
return write) refuses with
`confirmation_required` unless `confirm` is true, and Claude asks the user before passing it.
`taxdome_upload` (with Notify on), `taxdome_portal_access` (Login on), `taxdome_proposal_send`,
`taxdome_request_send`, `taxdome_doc_notify` and `taxdome_return_send` reach a client, and `taxdome_request_edit` changes what one sees;
before `taxdome_proposal_send`, `taxdome_request_send`, `taxdome_doc_notify` and
`taxdome_return_send` Claude shows the user the dry run and gets their yes for that exact one. `dry_run` needs no confirmation because it changes
nothing. Upload paths must be absolute. Every write's result says `sends_email` and lists the
`recipients` when it emails anyone.

It is registered at user scope, so every Claude Code session on this Mac (desktop Code tab or
terminal, any folder) gets it. New sessions pick it up; a session that was already open may need
restarting. Cloud sessions can't reach it, because it runs on this Mac. To register it again,
or remove it, use the Claude Code CLI (the desktop app bundles one under
`~/Library/Application Support/Claude/claude-code/<version>/.../claude` if `claude` isn't on PATH):

```bash
claude mcp add --scope user taxdome -- /path/to/taxdome-tool/.venv/bin/taxdome-mcp
```

```bash
claude mcp remove taxdome -s user
```

If a tool returns `internal` while the same command works in a terminal, check that
`/path/to/taxdome-tool/.venv` still exists (`uv sync --extra server` rebuilds it).

## How it works, and what to do when it breaks

Reads use the same JSON calls the TaxDome web app makes for itself, sent with the tool's
signed-in Chrome profile. They're listed at the top of `src/taxdome_tool/portal.py`. This
avoids the page layout entirely, which is what kept breaking earlier click-through scripts
(hashed CSS class names, the folder accordion, "no documents" read from a half-loaded page).
Downloads fetch each document from its own `download_path` rather than building a zip in the
UI, so a nested folder needs no clicking and every file can be size-checked.

If a command starts failing with `taxdome_error` or `not_found` where it used to work:

1. `uv run taxdome status`. If you're signed out, run `login`.
2. Open the portal in the tool's window (`TAXDOME_HEADED=1` shows the browser for any
   command), open DevTools > Network, filter by `api/`, and do the same thing by hand. Compare
   the request the page makes with the one in `portal.py`: path, query parameters, and the
   JSON field names the code reads (`doc_count`, `dir_count`, `download_path`, `file_size`,
   `client_access_right`). Contacts and proposals are in `records.py`; the fields they pass on
   are picked in `contact_summary` and `proposal_summary` in `parsing.py`.
   An `includes[]` value TaxDome doesn't recognise makes it answer 403 (`forbidden`), so if a
   read suddenly says `forbidden`, try removing includes one at a time.
3. Fix the code, run `uv run pytest`, then rerun the failing command on a test client.

`upload` goes through the page itself, because that is the path TaxDome supports for adding a
document. Its selectors are all `data-test` names, listed at the top of
`src/taxdome_tool/upload.py`. When an upload step can't find what it expects, it saves a
screenshot and the page HTML to `debug/` and returns `selector_broken` without clicking
Upload. To repair:

1. Run the same command with `--dry-run` and `TAXDOME_HEADED=1` to watch it in a window.
2. Open the newest file in `debug/` to see where it stopped.
3. In the portal, right-click the element > Inspect, find its new `data-test`, update the
   constant in `upload.py`, and dry-run again on a test client before a real upload.

Never select on hashed class names like `_tr_1qsw4_1`; they change with every TaxDome build.

## Tests

```bash
uv run pytest
```

These cover tree assembly, folder-path matching, file naming, the download manifest, zip
safety, cleanup, the upload dialog's folder matching, and the contact and proposal fields
(including that a contact's SSN field, internal notes and sign-in data are never passed on),
the tool server's argument passing and every write tool's confirmation gate, the error mapping
(409 is `session_ended`), sensitive-field filtering, custom-field validation and the full-list
save, the proposal draft request and its $0 line guard, the proposal view (filled intro,
unresolved shortcodes, the amount charged at signing), proposal-send's refusals ($0 line,
unfilled shortcode, nothing charged at signing, not a draft, another client's), that delete
refuses anything but a draft, create-account's checks (existing name, contacts matched by exact
email, tags, sensitive contact details refused) and its Login-off request, portal-access
sending every other login back unchanged, and client requests (the markdown, the Send body held
to a recording, request-show's markdown read back into the same request, typed answers
never shown, and request-edit's item matching: edits in place, moves, removals, answered
items, reminders and login), and the contact writes and request-delete (each body held to its
recording, `ssn` never sent back, the link list's order and unchanged logins, the
refusals, phone parsing), and the Phase 2 writes: document rename/move/trash/notify/void bodies
and refusals, folder moves' visibility, organizer views (sensitive answers hidden, section
copies) and review/archive calls, checklist edits sent as the editor sends them, and tax return
delivery (the send body, its refusals, lock/unlock, delete). They run without a browser or a
network.

## License

[MIT](LICENSE)
