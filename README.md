# UpNote to Apple Notes

CLI importer that reads the local UpNote macOS database and creates corresponding notes in Apple Notes.

## Run a Migration

Run these commands from the repository root. Do **not** drag `export/` into Apple Notes: it contains internal JSON, HTML, state, and report files.

### 1. Choose the destination account

```bash
UV_CACHE_DIR=.uv-cache uv run upnote-to-apple-notes accounts
```

Copy the exact account name shown, for example `nidr0x@icloud.com`.

### 2. Export UpNote

```bash
UV_CACHE_DIR=.uv-cache uv run upnote-to-apple-notes discover
UV_CACHE_DIR=.uv-cache uv run upnote-to-apple-notes extract --export-root ./export
UV_CACHE_DIR=.uv-cache uv run upnote-to-apple-notes preflight --export-root ./export
```

If UpNote is stored in a non-standard location, pass `--db-path /path/to/UpNote.sqlite` to `discover`, `extract`, or `migrate`. `extract` snapshots the SQLite database (including WAL/SHM sidecars) before reading and copies only assets referenced by active notes, automatically disambiguating duplicate attachment filenames.

`preflight` must return `"ready": true`. It lists copied assets, unresolved local
image references, and any non-blocking warnings (such as orphaned notebooks or notes in multiple notebooks).

If extraction reports that macOS denied access to the database, grant Full Disk Access to Terminal or Codex in System Settings > Privacy & Security, then run the command again.

To include UpNote Spaces as top-level Apple Notes folders, add `--spaces-as-folders` to the `extract` command.

### 3. Import into Apple Notes

For the guided workflow, use `migrate`. It exports, runs preflight, imports in batches, and verifies the result:

```bash
UV_CACHE_DIR=.uv-cache uv run upnote-to-apple-notes migrate \
  --export-root ./export \
  --account "nidr0x@icloud.com" \
  --canary 5
```

The canary imports and verifies five notes before continuing with the remainder. Omit `--canary` to run the complete migration directly.

For manual control, use `import`:

```bash
UV_CACHE_DIR=.uv-cache uv run upnote-to-apple-notes import \
  --export-root ./export \
  --account "nidr0x@icloud.com" \
  --mode skip-existing \
  --batch-size 50
```

This creates the UpNote notebook hierarchy directly under the selected account. Notes without a notebook go at the account root.

### 4. Verify the result

```bash
UV_CACHE_DIR=.uv-cache uv run upnote-to-apple-notes verify \
  --export-root ./export \
  --account "nidr0x@icloud.com"

UV_CACHE_DIR=.uv-cache uv run upnote-to-apple-notes report --export-root ./export
```

`verify` checks every exported UpNote source ID against Apple Notes. `report` shows created, updated, and failed notes with retry counts.

### 5. Resume safely

```bash
UV_CACHE_DIR=.uv-cache uv run upnote-to-apple-notes resume \
  --export-root ./export \
  --account "nidr0x@icloud.com" \
  --batch-size 50
```

The importer saves state per account after every note (streaming JSONL results) with file locking to prevent concurrent runs and transient AppleEvent retries (`--timeout`, `--retries`). If Apple Notes or its scripting launcher fails mid-batch, already-imported notes keep their `destination_id` and remaining notes are marked failed. `resume` retries them without recreating completed notes.

## What Is Preserved

- Nested notebook/category hierarchy (orphan references fall back to `_Orphaned` with a preflight warning)
- Note titles and HTML bodies (heading injected when needed so Apple Notes preserves the title)
- Original UpNote creation and modification dates
- UpNote tags as Apple Notes `#tags`
- Local images embedded inline via `data:` URIs (up to 20 MB) and other files as Apple Notes attachments
- UpNote Spaces, internal note IDs, and file IDs in the manifest and capability report
- A visible `UpNote source: upnote:<id>` footer for duplicate prevention, updates, and verification

Apple Notes has no scriptable custom metadata field. The source footer is visible deliberately: Notes strips HTML comments, which would make a hidden marker unreliable.

Apple Notes may place imported attachments at the end of the note rather than preserving their original inline position. Internal UpNote links are recorded for reconciliation but are not rewritten into Apple Notes links automatically.

## Update Changed Notes

After a new export, `update-changed` imports notes whose title, body, tags, or
destination notebook path changed:

```bash
UV_CACHE_DIR=.uv-cache uv run upnote-to-apple-notes import \
  --export-root ./export \
  --account "nidr0x@icloud.com" \
  --mode update-changed
```

## Export Directory

`export/` is internal importer output, not a Finder import folder:

- `notes/`: normalized HTML note bodies
- `assets/`: copied UpNote local images and blobs
- `raw/`: raw debug records
- `manifest.json`: normalized manifest
- `state/`: resumable importer state
- `reports/`: importer reports

Asset extraction is additive. Existing files under `export/assets/` are not deleted automatically.

## Rollback

Guided and manual imports print a `Session ID: ...` and record it in account-scoped importer state. Preview the notes created by a session:

```bash
UV_CACHE_DIR=.uv-cache uv run upnote-to-apple-notes rollback \
  --export-root ./export \
  --account "nidr0x@icloud.com" \
  --session-id "SESSION_ID"
```

To apply the rollback, add `--apply`. Rollback refuses to delete a destination note when its title or modification timestamp changed after import.

## Tests

```bash
UV_CACHE_DIR=.uv-cache uv run --with pytest pytest -v
```

`UV_CACHE_DIR=.uv-cache` keeps the uv cache inside the repository. `uv run --with pytest` installs pytest only for that run.

To run the opt-in live macOS Apple Notes roundtrip test against `"On My Mac"`:

```bash
RUN_MACOS_LIVE_TESTS=1 UV_CACHE_DIR=.uv-cache uv run --with pytest pytest -m macos_live -v
```
