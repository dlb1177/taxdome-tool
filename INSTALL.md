# Installing taxdome-tool

For macOS. The [README](README.md) explains what each command does and how to repair it when it
breaks.

Nothing personal is in this repo. Your sign-in, settings, downloads and logs live outside it, under
`~/Library/Application Support/taxdome-tool/`.

Built and tested with Python 3.14 (3.12 or newer works), playwright 1.65.3 and mcp 2.3.0. `uv.lock`
pins the exact versions.

## 1. Prerequisites

- [Homebrew](https://brew.sh), then uv and Python:

  ```bash
  brew install uv python@3.14
  ```

- **A Chrome.** The tool uses Google Chrome in `/Applications` when it is there. Without it, use
  Playwright's Chrome for Testing (step 5).
- **Claude Code or the Claude desktop app**, if you want Claude to use it. The command line works
  without either.

## 2. Get the code

```bash
git clone https://github.com/dlb1177/taxdome-tool.git
```

```bash
cd taxdome-tool
```

Any folder works. Don't move it after step 7, because Claude's settings hold its path.

## 3. Install the dependencies

```bash
uv sync --extra server
```

This creates `.venv` with the exact versions in `uv.lock`, and installs the two commands `taxdome`
and `taxdome-mcp` into `.venv/bin/`.

Then run the tests. They need no browser, no network and no sign-in:

```bash
uv run pytest
```

## 4. Set your portal address

Use the address your clients sign in at, such as `https://portal.yourfirm.com` or
`https://yourfirm.taxdome.com`:

```bash
mkdir -p ~/Library/Application\ Support/taxdome-tool
```

```bash
echo "https://portal.yourfirm.com" > ~/Library/Application\ Support/taxdome-tool/portal_url
```

Setting `TAXDOME_BASE` does the same and wins over the file. Until one is set, commands stop with
`not_configured`.

Optional: put notes for Claude in `instructions.md` in the same folder (your test client's code,
where finished files go). They are added to the tool server's instructions.

## 5. The browser

Skip this step if you have Google Chrome. Otherwise:

```bash
uv run playwright install chromium
```

```bash
export TAXDOME_CHROME="$HOME/Library/Caches/ms-playwright/chromium-1255/chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"
```

`chromium-1255` is the build playwright 1.65.3 installs. A playwright upgrade installs a new
`chromium-NNNN` folder, and then this path must be updated here and in step 7.

## 6. Sign in

```bash
uv run taxdome login
```

A Chrome window opens on the tool's own profile. Sign in to TaxDome there yourself. The window
closes about 5 seconds after the portal loads. Then check it:

```bash
uv run taxdome status
```

It should say `"signed_in": true`.

TaxDome allows two sessions per login: one is your own browser, and this tool holds the other. **Any
third sign-in, including Claude's browser panel, ends the tool's session**, and the tool then
answers `session_ended` or `signed_out` until `login` is run again. If TaxDome shows **"Multiple
sessions in progress"**, pick a session to log out of in that window.

## 7. Add it to Claude

**Claude Code** (any folder), run from the `taxdome-tool` folder:

```bash
claude mcp add --scope user taxdome -e "TAXDOME_SCRATCH=$HOME/taxdome-downloads" -- "$PWD/.venv/bin/taxdome-mcp"
```

If you set `TAXDOME_CHROME` in step 5, add `-e "TAXDOME_CHROME=$TAXDOME_CHROME"` before the `--`. To
remove it: `claude mcp remove taxdome -s user`.

**Claude desktop chats:** add the server under `mcpServers` in
`~/Library/Application Support/Claude/claude_desktop_config.json`, then quit and reopen the app:

```json
"taxdome": {
  "command": "/path/to/taxdome-tool/.venv/bin/taxdome-mcp",
  "env": {
    "TAXDOME_SCRATCH": "/Users/<you>/taxdome-downloads"
  }
}
```

Add `"TAXDOME_CHROME"` to `env` too if you set it in step 5.

`TAXDOME_SCRATCH` puts downloads in a plain folder a chat can be given access to. They are still
deleted after 24 hours, and cleanup only deletes the download folders the tool made there (see
"Where things live" in the README).

Start a **new** session or chat and ask Claude to run `taxdome_status`. It should return
`"signed_in": true`.

If a tool returns `internal` but the same command works in a terminal, the `.venv` is probably
missing or was moved. Run `uv sync --extra server` again in the `taxdome-tool` folder.

## 8. Updating

```bash
git pull
```

```bash
uv sync --extra server
```

Claude only sees new or renamed tools after its tool server restarts:

- **Claude desktop app (chats and Cowork):** quit the app completely (Cmd+Q; closing the window
  isn't enough), open it again, and start a new chat.
- **Claude Code:** start a new session. One that was already open keeps the old tool list.

After a Playwright upgrade, run `uv run playwright install chromium` and update `TAXDOME_CHROME`
wherever you set it.
