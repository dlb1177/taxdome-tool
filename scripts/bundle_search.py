"""Search the web app's JS bundles for a pattern, to read how a page builds a request body.

    uv run python scripts/webapp_routes.py /tmp/td-bundles > captures/webapp-api-routes.txt   # download them
    uv run python scripts/bundle_search.py /tmp/td-bundles 'manage_document_lock|ManageDocumentLock' 300 10

Prints each match with `width` characters either side (default 150), at most `max` matches
(default 20). Look for the generated client's name (e.g. apiV1ClientsByClientIdTaxReturnsByIdPatch),
then for where the page calls it with `body:{...}`.

webapp_routes.py only downloads the chunks /app loads at start. A sidebar or dialog that loads
later (e.g. SendTaxReturnToClientSidebar) has its own chunk: find its file name in
GlobalSidebarsRegister-*.js and fetch it from https://cdn-prod.taxdome.com/packs/assets/<name>.js
inside the tool's page (drive_server's eval), since only the page is past Cloudflare.
Never guess a body: record the call on TC1 when you can, and say in ENDPOINTS.md when a body
was only read from the code.
"""
import os
import re
import sys

folder, pattern = sys.argv[1], re.compile(sys.argv[2])
width = int(sys.argv[3]) if len(sys.argv) > 3 else 150
most = int(sys.argv[4]) if len(sys.argv) > 4 else 20
n = 0
for f in sorted(os.listdir(folder)):
    text = open(os.path.join(folder, f), errors="ignore").read()
    for m in pattern.finditer(text):
        print(f"[{f}] ...{text[max(0, m.start() - width):m.end() + width]}...\n")
        n += 1
        if n >= most:
            sys.exit()
