#!/usr/bin/env python3
"""
Extract emails from an MBOX file within a date range and insert them
into a Gmail account's All Mail archive via the Gmail API.

Dependencies:
    pip install google-auth-oauthlib google-api-python-client

── Personal / OAuth flow ──────────────────────────────────────────────────────
One-time Google Cloud setup:
    1. Go to https://console.cloud.google.com/ → create or select a project
    2. APIs & Services → Enable APIs → enable "Gmail API"
    3. APIs & Services → Credentials → Create Credentials → OAuth client ID
       → Application type: Desktop app → download JSON → save as credentials.json
    4. APIs & Services → OAuth consent screen → add your Gmail address as a test user

── Workspace admin / Service Account + DWD ────────────────────────────────────
One-time setup (no browser flow ever needed):
    1. Google Cloud Console → IAM & Admin → Service Accounts → create one
       → Keys → Add Key → JSON → save as sa-key.json
    2. Note the service account's OAuth2 client ID (numeric, on the SA detail page)
    3. Google Workspace Admin Console → Security → Access and data controls
       → API controls → Manage domain-wide delegation → Add new
       → paste the client ID, add scopes:
           https://www.googleapis.com/auth/gmail.insert
           https://www.googleapis.com/auth/gmail.labels

Usage:
    # Preview matching messages without uploading
    python mbox_to_gmail.py --mbox archive.mbox --dry-run

    # Upload using OAuth (opens browser on first run)
    python mbox_to_gmail.py --mbox archive.mbox

    # Upload as Workspace admin acting on behalf of another user (no browser flow)
    python mbox_to_gmail.py --mbox archive.mbox \\
        --service-account sa-key.json --impersonate user@yourdomain.com

    # Preserve X-Gmail-Labels from the MBOX (e.g. Starred, Category Updates)
    python mbox_to_gmail.py --mbox archive.mbox --apply-labels

    # Adjust date range or credentials path
    python mbox_to_gmail.py --mbox archive.mbox \\
        --after 2026-03-30 --before 2026-05-14 \\
        --credentials /path/to/credentials.json
"""

import argparse
import base64
import mailbox
import sys
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2 import service_account as _sa
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

# gmail.insert  – write messages without reading existing mail
# gmail.labels  – read label list (needed to resolve X-Gmail-Labels names → IDs)
SCOPES = [
    "https://www.googleapis.com/auth/gmail.insert",
    "https://www.googleapis.com/auth/gmail.labels",
]

# Gmail system-label names as they appear in X-Gmail-Labels → stable API label IDs.
# "All Mail" is implicit for every message and is not a passable labelId.
_SYSTEM_LABELS: dict[str, str] = {
    "inbox":               "INBOX",
    "starred":             "STARRED",
    "important":           "IMPORTANT",
    "sent":                "SENT",
    "sent mail":           "SENT",
    "trash":               "TRASH",
    "spam":                "SPAM",
    "draft":               "DRAFT",
    "unread":              "UNREAD",
    "category personal":   "CATEGORY_PERSONAL",
    "category social":     "CATEGORY_SOCIAL",
    "category promotions": "CATEGORY_PROMOTIONS",
    "category updates":    "CATEGORY_UPDATES",
    "category forums":     "CATEGORY_FORUMS",
}


class LabelCache:
    """Lazy-loads user label name→ID and ID set from the Gmail API."""

    def __init__(self, service):
        self._service = service
        self._name_to_id: dict[str, str] | None = None
        self._valid_ids: set[str] | None = None

    def _ensure_loaded(self):
        if self._name_to_id is not None:
            return
        resp = self._service.users().labels().list(userId="me").execute()
        labels = resp.get("labels", [])
        self._name_to_id = {lbl["name"].lower(): lbl["id"] for lbl in labels}
        self._valid_ids  = {lbl["id"] for lbl in labels}

    def resolve(self, name: str) -> str | None:
        # IMAP-exported MBOXes prefix nested labels with [Gmail]/ — strip it.
        name = name.strip()
        if name.startswith("[Gmail]/"):
            name = name[len("[Gmail]/"):]
        key = name.lower()

        if key in _SYSTEM_LABELS:
            return _SYSTEM_LABELS[key]

        self._ensure_loaded()

        # Try display name first.
        if key in self._name_to_id:
            return self._name_to_id[key]

        # Takeout sometimes writes the raw label ID (e.g. "Label_33") instead of
        # the display name.  If it's a valid ID, pass it through directly.
        if name in self._valid_ids:
            return name

        return None


def parse_gmail_labels(msg) -> list[str]:
    """Return the comma-separated values from X-Gmail-Labels, stripped."""
    raw = msg.get("X-Gmail-Labels", "")
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def get_credentials(credentials_file: str, token_file: str) -> Credentials:
    creds = None
    token_path = Path(token_file)
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(token_file, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(credentials_file, SCOPES)
            creds = flow.run_local_server(port=0)
        token_path.write_text(creds.to_json())
    return creds


def get_service_account_credentials(key_file: str, impersonate: str):
    # subject= is what activates domain-wide delegation; without it the SA
    # would try to act as itself, which has no Gmail mailbox.
    return _sa.Credentials.from_service_account_file(
        key_file,
        scopes=SCOPES,
        subject=impersonate,
    )


def parse_date(msg) -> datetime | None:
    date_str = msg.get("Date")
    if not date_str:
        return None
    try:
        dt = parsedate_to_datetime(date_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def in_range(dt: datetime | None, after: datetime, before: datetime) -> bool:
    return dt is not None and after < dt < before


def insert_message(service, raw_bytes: bytes, label_ids: list[str]) -> str:
    encoded = base64.urlsafe_b64encode(raw_bytes).decode()
    body: dict = {"raw": encoded}
    if label_ids:
        body["labelIds"] = label_ids
    result = (
        service.users()
        .messages()
        .insert(
            userId="me",
            body=body,
            # Preserve original send date rather than import timestamp
            internalDateSource="dateHeader",
        )
        .execute()
    )
    return result["id"]


def main():
    parser = argparse.ArgumentParser(
        description="Import a date-filtered slice of an MBOX file into Gmail All Mail."
    )
    parser.add_argument("--mbox", required=True, help="Path to the .mbox file")
    parser.add_argument(
        "--after",
        default="2026-03-30",
        metavar="YYYY-MM-DD",
        help="Exclusive lower bound (default: 2026-03-30)",
    )
    parser.add_argument(
        "--before",
        default="2026-05-14",
        metavar="YYYY-MM-DD",
        help="Exclusive upper bound (default: 2026-05-14)",
    )
    parser.add_argument(
        "--service-account",
        metavar="KEY_FILE",
        help="Service account key JSON for Workspace domain-wide delegation (requires --impersonate)",
    )
    parser.add_argument(
        "--impersonate",
        metavar="USER_EMAIL",
        help="Workspace user to act on behalf of (requires --service-account)",
    )
    parser.add_argument(
        "--credentials",
        default="credentials.json",
        help="OAuth client secrets JSON (default: credentials.json)",
    )
    parser.add_argument(
        "--token",
        default="token.json",
        help="Cached OAuth token file (default: token.json, created on first run)",
    )
    parser.add_argument(
        "--apply-labels",
        action="store_true",
        help=(
            "Parse X-Gmail-Labels headers and apply them as Gmail labels. "
            "NOTE: messages labelled Trash will be inserted into Trash."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List matching messages without uploading anything",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.1,
        metavar="SECONDS",
        help="Pause between API calls to stay under rate limits (default: 0.1s)",
    )
    args = parser.parse_args()

    if bool(args.service_account) != bool(args.impersonate):
        parser.error("--service-account and --impersonate must be used together")

    after_dt = datetime.fromisoformat(args.after).replace(tzinfo=timezone.utc)
    before_dt = datetime.fromisoformat(args.before).replace(tzinfo=timezone.utc)

    print(f"Date range: {after_dt.date()} < date < {before_dt.date()}")
    print(f"Opening {args.mbox} …")

    try:
        mbox = mailbox.mbox(args.mbox, create=False)
    except FileNotFoundError:
        sys.exit(f"ERROR: file not found: {args.mbox}")

    matched: list[tuple[mailbox.mboxMessage, datetime]] = []
    skipped_no_date = 0
    for msg in mbox:
        dt = parse_date(msg)
        if dt is None:
            skipped_no_date += 1
            continue
        if in_range(dt, after_dt, before_dt):
            matched.append((msg, dt))

    print(
        f"Found {len(matched)} messages in range"
        + (f"  ({skipped_no_date} skipped — no parseable Date header)" if skipped_no_date else "")
    )

    if not matched:
        return

    col = "{:<12}  {:<45}  {:<50}  {}"
    print()
    print(col.format("Date", "From", "Subject", "X-Gmail-Labels"))
    print("-" * 120)
    for msg, dt in matched:
        frm    = (msg.get("From",           "") or "")[:45]
        subj   = (msg.get("Subject",        "") or "")[:50]
        labels = (msg.get("X-Gmail-Labels", "") or "")[:40]
        print(col.format(str(dt.date()), frm, subj, labels))
    print()

    if args.dry_run:
        print("Dry run — nothing uploaded.")
        return

    if args.service_account:
        print(f"Auth: service account → impersonating {args.impersonate}")
        creds = get_service_account_credentials(args.service_account, args.impersonate)
    else:
        creds = get_credentials(args.credentials, args.token)
    service = build("gmail", "v1", credentials=creds)
    label_cache = LabelCache(service) if args.apply_labels else None

    ok = err = 0
    unresolved_warned: set[str] = set()

    for i, (msg, dt) in enumerate(matched, 1):
        label_ids: list[str] = []
        if label_cache is not None:
            for name in parse_gmail_labels(msg):
                lid = label_cache.resolve(name)
                if lid:
                    label_ids.append(lid)
                elif name not in unresolved_warned:
                    print(f"  WARNING: label {name!r} not found in Gmail — skipped", file=sys.stderr)
                    unresolved_warned.add(name)

        raw = msg.as_bytes()
        try:
            msg_id = insert_message(service, raw, label_ids)
            label_note = f"  labels={label_ids}" if label_ids else ""
            print(f"[{i:>{len(str(len(matched)))}}/{len(matched)}] {dt.date()}  inserted → {msg_id}{label_note}")
            ok += 1
        except HttpError as e:
            subj = msg.get("Subject", "")
            print(
                f"[{i}/{len(matched)}] ERROR ({e.status_code}): {e.reason}  subject={subj!r}",
                file=sys.stderr,
            )
            err += 1
        if args.delay > 0 and i < len(matched):
            time.sleep(args.delay)

    print(f"\nDone. {ok} inserted, {err} errors.")


if __name__ == "__main__":
    main()
