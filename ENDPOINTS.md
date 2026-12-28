# TaxDome web-app endpoints the tool uses

The tool doesn't use TaxDome's paid API. It calls the same internal JSON routes the web app calls
for itself, from the tool's own signed-in browser page (`portal.api` for GET, `portal.api_write`
for writes, which adds the page's CSRF token).

How a route gets here:

1. List every method and path in the web app's generated API client with
   `scripts/webapp_routes.py` (it writes `captures/webapp-api-routes.txt`, which isn't in the repo).
   Being on that list means the route exists, not what it takes.
2. Record the web app making the call on TC1 (`scripts/drive_server.py` headless, or
   `taxdome record` in a window). Never guess a body.
3. Write the call below, with the date and what was clicked. The code that sends it says the same
   in its module docstring.

Every id, name and email in the examples is made up; TC1 and TC2 stand for test clients. Ids such
as the contact "Email" custom field's differ in every firm, so the tool looks them up. Phones are
US only for now: `"16125550142"` with `country_attributes {"iso_code": "US", "phone_code": "1"}`.

These routes are internal to TaxDome: undocumented, unsupported, and free to change at any time.

## Reads already in use (Dec 6–9, 2026)

| Call | Used by |
| --- | --- |
| `GET /api/v3/firm/clients/<id>?identification=id&includes[]=client_users,family_members,tags` | `account`, every account write's read-back (`accounts.load_account`) |
| `GET /api/v1/firm/contacts?includes[]=email,tags,clients,phone_number_options` (paged, `q[...]` search) | `contacts`, the email checks in create-account and contact-* |
| `GET /api/v1/firm/contact_custom_fields` | the Email field id; sensitive contact fields |
| `GET /api/v1/clients/<id>/data_requests?...` | `requests`, `request-show` |
| proposals, templates, tree, download, upload | see each module's docstring |

## Contacts (recorded Dec 17, 2026 on TC1 with test contacts)

**Create** (account Contacts card → Create; the firm Contacts list's New contact sends the same
body with `client_ids: []`):

```
POST /api/v1/firm/contacts
{"contact": {"custom_email_fields": [{"id": 5001, "kind": "email", "value": "zz@example.com"}],
             "phone_number_options": [{"primary": true, "phone_number": {"value": "16125550142",
                 "country_attributes": {"iso_code": "US", "phone_code": "1"}}}],
             "first_name": "ZZ", "last_name": "Test", "contact_name": "Test, ZZ",
             "street_address": "1 Test Street", "city": "Minneapolis", "province": "MN", "zip": "55401",
             "custom_fields": [], "client_ids": []}}
→ {"contact": {"id": ..., ...}}
```

The account-context Create then links the new contact with the account PATCH below.

**Read one:** `GET /api/v1/firm/contacts/<id>?includes[]=family_members&includes[]=tags&includes[]=phone_number_options`.
The answer includes an `ssn` key. The tool never reads, prints or sends it back.

**Update** (Edit contact → Save):

```
PATCH /api/v1/firm/contacts/<id>?includes[]=family_members&includes[]=tags
{"contact": <the contact as the GET returned it, with the changes>, plus "tag_ids": [...], "client_ids": [...]}
```

The page echoes the whole contact, `ssn` included. The tool sends the same without `ssn` and
other sensitive keys (Rails leaves an attribute that isn't sent as it is). Changing the phone
keeps the `phone_number_options` entry id; TaxDome makes a new `phone_number` id.

**Link and unlink** (account Contacts card → Link, a contact's ⋯ → Unlink, and the link after
Create; all the same call):

```
PATCH /api/v1/clients/<id>
{"client": {"family_members": [{"contact_id": 2000001, "mailbox_synced_email_field_ids": []},
                               {"contact_id": 2000002, "mailbox_synced_email_field_ids": []},
                               {"contact_id": <new>, "mailbox_synced_email_field_ids": []}],
            "users_attributes": [{"email": "<login>", "client_user": {"notifications_enabled": true}}, ...]}}
→ 204
```

- `family_members` is the whole list (oldest link first, the new one last). A contact left out is
  unlinked. Unlink has no confirm dialog.
- `users_attributes` is every real portal login with its current Notify, unchanged.
- The page then re-sends the logins unchanged to `POST /api/v1/client_users/batch_update`. That
  is a no-op and the tool skips it.

**Delete** (firm Contacts list → select → Delete, typed DELETE; "cannot be undone"):

```
POST /api/v1/firm/contacts/batch_destroy  {"contact_ids": [<id>]}
→ 202 {"async_operation": {"type": "contacts_destroy", "status": "await", ...}}
```

The tool waits until the contact reads back as gone (404 or `deleted_at`).

Not yet used: `PATCH /api/v1/firm/contacts/<id>/merge`, `POST /api/v1/firm/contacts/bulk_merge`,
`POST /api/v1/firm/contacts/batch_update` (Phase 3, contact_merge).

## Client requests

| Call | Recorded | Used by |
| --- | --- | --- |
| `POST /api/v1/clients/<id>/data_requests` | Dec 9 | `request-send` (body in client_requests.py) |
| `PATCH /api/v1/clients/<id>/data_requests/<rid>` | Dec 9 | `request-edit` |
| `DELETE /api/v1/clients/<id>/data_requests/<rid>` (no body) → 204 | Dec 17, row menu → Delete → confirm | `request-delete` |

The row menu also offers Copy request link, Print, Save as template and Link to job. An archive
route exists (`POST .../data_requests/<rid>/archive`) but isn't used.

## Portal logins (recorded Dec 7)

`POST /api/v1/client_users/batch_update {"client_id", "client_users": [...]}`: the whole list of
an account's logins. See intake.py (`access_batch`). Used by `portal-access` and create-account.

## Documents and folders (recorded Dec 17, 2026 on TC1 and TC2 with test files)

Docs tab row menus, its Trash tab, the Signatures tab and "Send individual link by email". Used by
documents.py (`doc-*`, `trash`, `folder-*`).

| Call | What clicked | Used by |
| --- | --- | --- |
| `GET /api/v1/clients/<cid>/documents/<id>?includes[]=signature_request,tags,bills,policy` | any document | every doc-* read and read-back |
| `PATCH /api/v1/clients/<cid>/documents/<id>` `{"document": {name, notes, tag_ids, bill_ids}}` | Edit info → Save | `doc-rename` (tags and bills are echoed: they replace the whole set) |
| `POST /api/v1/clients/<cid>/document_tree_nodes/move` `{"target_directory_id", "document_ids", "directory_ids"}` → `{moved_document_ids, not_moved_document_ids}` | Move | `doc-move`, `folder-move` |
| `POST /api/v1/clients/<cid>/document_tree_nodes/batch_destroy` `{"document_ids": [id]}` → 204 | Delete (to trash) | `doc-trash` |
| `POST .../document_tree_nodes/batch_destroy` `{"directory_ids": [id]}` → 204 | folder Delete | not built (used by hand for cleanup) |
| `GET /api/v1/clients/<cid>/documents/trash?per=&page=` | Trash tab | `trash`, restore and delete-forever checks |
| `POST /api/v1/clients/<cid>/documents/<id>/restore` → 204 | Trash → Restore | `doc-restore` |
| `POST /api/v1/clients/<cid>/documents/<id>/delete_forever` → 204 | Trash → Delete forever | `doc-delete-forever` |
| `POST /api/v1/clients/<cid>/sharing` `{"sharing": {"document_ids", "third_parties": [], "message"}}` | Send individual link by email | `doc-notify` (emails the account's users with notifications on) |
| `GET /api/v3/firm/clients/<cid>?identification=id&includes[]=emails_for_notifications` | | who doc-notify and return-send email |
| `POST /api/v3/firm/clients/<cid>/directories` `{"directory": {"name", "parent_id"}}` → 201 | New folder | `folder-create` |
| `PATCH /api/v1/clients/<cid>/directories/<id>` `{"directory": {"id", "name", "parent_id"}}` → 204 | folder Edit | `folder-rename` |

TaxDome has no per-file "visible to client" switch: what the client sees follows the top folder's
`client_access`, so the tool reports it on moves instead.

**Signatures.** Read: `GET /api/v3/firm/clients/<cid>/documents?q[with_signature_requests]=true&includes[]=signature_request,...`
(Signatures tab); `doc-signature` reads one document's `signature_request` instead.
Void: `POST /api/v1/clients/<cid>/documents/<id>/signature_request/void {"notify_clients": false, "void_reason"}`
→ 204 (`doc-signature-void`; the dialog's "Send client email notification" toggle is on by
default, the tool's `--notify-client` is off by default). Creating a request (recorded on TC2,
not built: placement needs a person dragging fields onto the page):
`PUT /api/v1/clients/<cid>/documents/<id>/signature_request?blob_changed_at=...&includes[]=signer_type`
`{"signature_request": {"kind": "ses_visual", "name_placeholders_attributes": [{x, y, scale, page, value, signer_attributes: {email, contact_id}}], "initials_placeholders_attributes": [], "date_placeholders_attributes": [], "custom_placeholders_attributes": [], "state_event": "request", "kba_required": false, ...}}` → 201.

## Organizers and checklists (recorded Dec 17 on a test organizer and checklist)

Used by organizers.py.

| Call | What clicked | Used by |
| --- | --- | --- |
| `GET /api/v1/clients/<cid>/organizers?q[archived_eq]=` | Organizers tab | `organizers` |
| `GET /api/v1/firm/organizers/<id>?includes[]=organizer_template_version` | an organizer | `organizer-show`, review read-backs |
| `POST /api/v1/firm/organizers/<id>/check_answer` / `uncheck_answer` `{"question_id", "client_id", "section_name"}` | one Reviewed tick | `organizer-unreview` (one call per answer) |
| `POST /api/v1/firm/organizers/<id>/batch_review_answers` `{"client_id", "is_reviewed": true, "question_ids"}` | Review section | `organizer-review` (no batch unreview exists) |
| `POST /api/v1/clients/<cid>/organizers/<id>/archive` / `/restore` → 204 | row menu | `organizer-archive`, `organizer-restore` |
| `GET /api/v1/firm/document_checklists?q[client_id_eq]=<cid>` | Checklists tab | `checklists`, and the client check before any checklist read |
| `GET /api/v1/firm/document_checklists/<id>` and `/<id>/items` | a checklist | `checklist-show` |
| `GET /api/v1/firm/document_checklists/document_types` | type picker | value/label pairs (`w2` / W-2) |
| `PATCH /api/v1/firm/document_checklists/<id>` `{"document_checklist": {checklist_type, name, period_kind, period_start_date, items: [{uuid, document_type, name, rollover_enabled} \| {uuid, _destroy: true}]}}` | Edit checklist → Save | `checklist-item-update`, `-add` (new uuid4), `-delete` |

Organizer document answers are lists of document ids. Postponing a checklist item and marking
one additional are client-portal routes (`/api/v1/client/...`); no firm page sends them.

## Tax return delivery (recorded Dec 17 on TC2 and TC1 with a blank test PDF)

Used by returns.py.

| Call | What clicked | Used by |
| --- | --- | --- |
| `GET /api/v1/firm/tax_returns?client_id=<cid>&includes[]=document,signature_request,bills,approval,reminder,...` | Tax return delivery tab | `returns` |
| `GET /api/v1/clients/<cid>/tax_returns/<id>?includes[]=intro,summary,...` | a delivery | `return-show`, every read-back |
| `POST /api/v1/clients/<cid>/tax_returns` `{"tax_return": {"document_id"}}` → 201, state `created` | Docs row menu → Prepare tax return delivery | `return-draft` (TaxDome's AI starts reading the PDF) |
| `PUT /api/v1/firm/tax_returns/<id>/intro` `{"intro": {"title", "body"}}` → 204 | the intro editor (autosaves) | `return-draft`, `return-intro` |
| `DELETE /api/v1/clients/<cid>/tax_returns/<id>` → 204 | row menu → Delete → confirm | `return-delete` (the PDF goes to the trash with its restore path) |
| `GET /api/v1/clients/<cid>/documents/<doc>?includes[]=unpaid_bills` | Invoice → Link invoice | `return-lock` (only unpaid bills can be linked) |

From the web app's code, not yet sent live:

- Send: `PATCH /api/v1/clients/<cid>/tax_returns/<id>` `{"tax_return": {"preparation_state": "sent_to_client", "request_approval_message", "reminder_attributes": {"_destroy", "repeat_count", "repeat_delay_days"}, "reminder_enabled", "reminder_repeat_delay_days", "reminder_repeat_count"}}`.
  With the `trd_delivery_templates` feature flag on, the page sends the three `reminder_*` fields too. It adds `"signature_request": {"state_event": "request"}`
  when a drafted signature request is waiting. The send form refuses a PDF in a folder the client can't
  see ("Move the document to a folder the client can view") and an invoice with no placement.
  Message limit 300; reminders default every 3 days, 3 times. (SendTaxReturnToClientSidebar chunk.)
- Lock / unlock: `PATCH /api/v1/clients/<cid>/tax_returns/<id>/manage_document_lock`
  `{"tax_return": {"invoice_id", "lock": true}}`; unlock sends the linked bill's id with
  `"lock": false`. Neither TC1 nor TC2 has an unpaid bill, and making one is out of scope.

Applying a delivery or intro template (`GET /api/v1/firm/tax_preparation/delivery/templates/tax_return_templates`
and `.../tax_return_intro_templates`) isn't built. Recall,
resend and client approval routes exist (`.../recall`, `.../resend`, `.../approval`) but aren't used.

## Next phases: routes found, not yet recorded

Phase 3 notes: `GET|POST client_notes`. Phase 4: mailbox threads/messages, messages. Phase 5
billing reads: `GET /api/v1/firm/bills` (`q[client_id_eq]` works), `/bills/<id>` (has
`document_ids`). Search `captures/webapp-api-routes.txt` for the rest.
