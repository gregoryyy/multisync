#!/usr/bin/env python3
import argparse
import io
import json
import os
import pathlib
import sys
import time
from typing import Dict, Optional, Tuple

import yaml
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type
from tqdm import tqdm

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseDownload
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]

ROOT = pathlib.Path(__file__).resolve().parent
TOKENS_DIR = ROOT / "tokens"
STATE_DIR = ROOT / "state"

TOKENS_DIR.mkdir(exist_ok=True)
STATE_DIR.mkdir(exist_ok=True)

EXPORT_MAP = {
    "application/vnd.google-apps.document": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", ".docx"),
    "application/vnd.google-apps.spreadsheet": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", ".xlsx"),
    "application/vnd.google-apps.presentation": ("application/vnd.openxmlformats-officedocument.presentationml.presentation", ".pptx"),
    "application/vnd.google-apps.drawing": ("image/png", ".png"),
    # fallback for unsupported google-apps types
}

def load_config() -> Dict:
    cfg_path = ROOT / "config.yaml"
    if not cfg_path.exists():
        print("Missing config.yaml", file=sys.stderr)
        sys.exit(1)
    with open(cfg_path, "r") as f:
        return yaml.safe_load(f)

def token_path(name: str) -> pathlib.Path:
    return TOKENS_DIR / f"{name}.json"

def state_path(name: str) -> pathlib.Path:
    return STATE_DIR / f"{name}.json"

def ensure_local_dir(path: pathlib.Path):
    path.mkdir(parents=True, exist_ok=True)

def load_state(name: str) -> Dict:
    p = state_path(name)
    if p.exists():
        with open(p, "r") as f:
            return json.load(f)
    return {}

def save_state(name: str, state: Dict):
    with open(state_path(name), "w") as f:
        json.dump(state, f, indent=2)

def auth(name: str):
    creds = None
    tokenfile = token_path(name)
    if tokenfile.exists():
        creds = Credentials.from_authorized_user_file(tokenfile, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(ROOT / "credentials.json", SCOPES)
            creds = flow.run_local_server(port=0)
        with open(tokenfile, "w") as token:
            token.write(creds.to_json())
    print(f"Auth complete for '{name}'. Token stored at {tokenfile}")

def get_service(name: str):
    tokenfile = token_path(name)
    if not tokenfile.exists():
        print(f"No token for '{name}'. Run: python sync.py auth {name}", file=sys.stderr)
        sys.exit(1)
    creds = Credentials.from_authorized_user_file(tokenfile, SCOPES)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        with open(tokenfile, "w") as token:
            token.write(creds.to_json())
    return build("drive", "v3", credentials=creds, cache_discovery=False)

def account_config(cfg, name: str) -> Dict:
    for a in cfg.get("accounts", []):
        if a["name"] == name:
            return a
    print(f"Account '{name}' not found in config.yaml", file=sys.stderr)
    sys.exit(1)

def drive_path_for_item(service, item_id: str, cache: Dict[str, str]) -> Optional[str]:
    # reconstruct full path by walking parents; cache to reduce API calls
    if item_id in cache:
        return cache[item_id]
    try:
        item = service.files().get(fileId=item_id, fields="id, name, mimeType, parents").execute()
    except HttpError as e:
        if e.resp.status in (404, 403):
            return None
        raise
    name = item.get("name")
    parents = item.get("parents", [])
    if not parents:
        cache[item_id] = name  # root-level item
        return name
    parent_id = parents[0]
    parent_path = drive_path_for_item(service, parent_id, cache)
    if parent_path is None:
        return None
    full = f"{parent_path}/{name}"
    cache[item_id] = full
    return full

@retry(reraise=True, wait=wait_exponential(multiplier=1, min=1, max=60), stop=stop_after_attempt(7), retry=retry_if_exception_type(HttpError))
def download_file(service, file_id: str, dest_path: pathlib.Path, mimeType: str, export_google_docs: bool):
    ensure_local_dir(dest_path.parent)

    if mimeType.startswith("application/vnd.google-apps."):
        if not export_google_docs:
            return  # skip exporting google docs
        export = EXPORT_MAP.get(mimeType)
        if not export:
            return
        export_mime, ext = export
        request = service.files().export_media(fileId=file_id, mimeType=export_mime)
        dest_path = dest_path.with_suffix(ext)
    else:
        request = service.files().get_media(fileId=file_id)

    fh = io.FileIO(dest_path, "wb")
    downloader = MediaIoBaseDownload(fh, request, chunksize=1024 * 1024)
    done = False
    while not done:
        status, done = downloader.next_chunk()
    fh.close()

def remove_local(path: pathlib.Path):
    try:
        if path.is_file():
            path.unlink()
        elif path.is_dir():
            # remove empty dir only (simple)
            path.rmdir()
    except FileNotFoundError:
        pass
    except OSError:
        # directory not empty; leave it
        pass

def initial_full_sync(service, local_root: pathlib.Path, export_google_docs: bool) -> str:
    # list all files (paginated)
    page_token = None
    id_to_path_cache = {}
    query = "trashed = false"
    total = 0
    while True:
        resp = service.files().list(
            q=query,
            fields="nextPageToken, files(id, name, mimeType, parents)",
            pageSize=1000,
            pageToken=page_token,
            includeItemsFromAllDrives=False,
            supportsAllDrives=False,
        ).execute()
        files = resp.get("files", [])
        for f in files:
            rel = drive_path_for_item(service, f["id"], id_to_path_cache)
            if not rel:
                continue
            dest = local_root / rel
            if f["mimeType"] == "application/vnd.google-apps.folder":
                ensure_local_dir(dest)
            else:
                download_file(service, f["id"], dest, f["mimeType"], export_google_docs)
            total += 1
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    # capture startPageToken for incremental sync
    token = service.changes().getStartPageToken().execute().get("startPageToken")
    return token

def apply_changes(service, local_root: pathlib.Path, since_token: str, export_google_docs: bool) -> str:
    new_token = since_token
    page_token = since_token
    id_to_path_cache = {}
    while True:
        resp = service.changes().list(
            pageToken=page_token,
            fields="nextPageToken, newStartPageToken, changes(fileId, file(id, name, mimeType, parents, trashed))",
            pageSize=1000,
            includeItemsFromAllDrives=False,
            supportsAllDrives=False,
            spaces="drive",
        ).execute()

        for ch in resp.get("changes", []):
            fid = ch.get("fileId")
            fobj = ch.get("file")
            if not fobj:
                # file removed permanently; try to remove locally
                # we can't compute path now; skip
                continue
            if fobj.get("trashed"):
                # delete locally
                rel = drive_path_for_item(service, fid, id_to_path_cache)
                if rel:
                    remove_local(local_root / rel)
                continue
            # added/modified/moved
            rel = drive_path_for_item(service, fid, id_to_path_cache)
            if not rel:
                continue
            dest = local_root / rel
            if fobj["mimeType"] == "application/vnd.google-apps.folder":
                ensure_local_dir(dest)
            else:
                download_file(service, fid, dest, fobj["mimeType"], export_google_docs)

        page_token = resp.get("nextPageToken")
        if "newStartPageToken" in resp:
            new_token = resp["newStartPageToken"]
        if not page_token:
            break
    return new_token

def cmd_auth(args):
    cfg = load_config()
    names = [a["name"] for a in cfg.get("accounts", [])]
    targets = names if args.name == "--all" else [args.name]
    for n in targets:
        auth(n)

def cmd_sync(args):
    cfg = load_config()
    if args.all:
        accounts = cfg.get("accounts", [])
    else:
        accounts = [account_config(cfg, args.name)]
    for acc in accounts:
        name = acc["name"]
        local_path = pathlib.Path(acc["local_path"]).expanduser()
        export_google_docs = bool(acc.get("export_google_docs", True))
        ensure_local_dir(local_path)
        print(f"\n=== Syncing account '{name}' to '{local_path}' ===")
        service = get_service(name)
        st = load_state(name)
        token = st.get("startPageToken")
        if not token:
            print("Performing initial full sync...")
            token = initial_full_sync(service, local_path, export_google_docs)
            st["startPageToken"] = token
            save_state(name, st)
            print(f"Initial sync done. startPageToken={token}")
        else:
            print(f"Incremental sync from token {token} ...")
            new_token = apply_changes(service, local_path, token, export_google_docs)
            if new_token != token:
                st["startPageToken"] = new_token
                save_state(name, st)
            print(f"Sync complete. New token={st['startPageToken']}")

def cmd_status(args):
    cfg = load_config()
    acc = account_config(cfg, args.name)
    st = load_state(acc["name"])
    print(json.dumps(st or {"info": "no state yet"}, indent=2))

def parse_args():
    p = argparse.ArgumentParser(description="Sync multiple Google Drives to local folders (one-way mirror).")
    sub = p.add_subparsers(dest="cmd", required=True)

    pa = sub.add_parser("auth", help="Authorize an account")
    pa.add_argument("name", help="Account name in config.yaml, or --all")
    pa.set_defaults(func=cmd_auth)

    ps = sub.add_parser("sync", help="Sync accounts")
    g = ps.add_mutually_exclusive_group(required=True)
    g.add_argument("name", nargs="?", help="Account name")
    g.add_argument("--all", action="store_true", help="Sync all configured accounts")
    ps.set_defaults(func=cmd_sync)

    pt = sub.add_parser("status", help="Show account sync state")
    pt.add_argument("name", help="Account name")
    pt.set_defaults(func=cmd_status)

    return p.parse_args()

if __name__ == "__main__":
    args = parse_args()
    args.func(args)
