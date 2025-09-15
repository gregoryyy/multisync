# gdrive_multi_sync

Sync multiple Google Drive accounts to a Mac (or any desktop) using Python.
This MVP performs a **one-way mirror (cloud → local)** for each account, incrementally via the Drive **Changes API**.

## What you get
- Multiple accounts supported (separate OAuth tokens per account).
- Incremental sync using `changes().list` and `startPageToken`.
- Resumable downloads with retry/backoff.
- Basic handling of deletions and renames (using change records).
- Optional export of Google Docs formats (Docs/Sheets/Slides) to local files.
- Simple YAML config.

> Note: This is an MVP. It does **not** yet do two-way sync or conflict resolution for local edits. Treat the local folder as a mirror/backup of each Drive.

## Setup

1. **Create a Google Cloud OAuth client (Desktop app)** at https://console.cloud.google.com/apis/credentials  
   - Enable the **Google Drive API** for your project.
   - Download the OAuth client file (`credentials.json`). Place it in the project root next to `sync.py`.

2. **Install dependencies** (recommend a virtualenv):
   ```bash
   python3 -m venv .venv && source .venv/bin/activate
   pip install -r requirements.txt
   ```

3. **Configure accounts** in `config.yaml`:
   ```yaml
   accounts:
     - name: personal
       local_path: "/Users/yourname/Drive-Personal"
       export_google_docs: true
     - name: work
       local_path: "/Users/yourname/Drive-Work"
       export_google_docs: false
   ```

4. **First run (authorize each account)**:
   ```bash
   python sync.py auth personal
   python sync.py auth work
   ```
   A browser window will open for each; sign into the correct Google account.  
   Tokens are stored in `tokens/<name>.json`.

5. **Sync all accounts**:
   ```bash
   python sync.py sync --all
   ```
   Or a single account:
   ```bash
   python sync.py sync personal
   ```

## How it works (brief)
- For each account, we maintain a `state/<name>.json` with the Drive `startPageToken`.
- On the first sync, we do a full listing to build the local mirror.
- On subsequent runs, we ask the **Changes API** for deltas since the last token and apply:
  - file new/modified → download (resumable)
  - file moved/renamed → reflect locally
  - file trashed/deleted → remove locally
- Google Docs (native MIME types) can be exported (Docs→.docx, Sheets→.xlsx, Slides→.pptx, Drawings→.png, etc.) if `export_google_docs: true`.

## Limitations / TODO
- No two-way sync; local edits are ignored/overwritten.
- Shared drives are not included by default (can be added).
- Sparse folder perms may cause path reconstruction gaps.
- Advanced conflict policy and checksum verification are minimal.
- Rate limits are handled with simple exponential backoff.

## Safety
Test on a non-critical local folder first. The script may delete files locally if they were deleted in Drive.

## Commands
- `auth <name>` – run OAuth for an account.
- `sync <name>` or `sync --all` – sync account(s).
- `status <name>` – basic stats.

---

MIT License.
