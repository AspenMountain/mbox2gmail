#!/usr/bin/env python3
"""
Extract emails from an MBOX file within a date range and insert them
into a Gmail account's All Mail archive via the Gmail API.

Dependencies:
    pip install google-auth-oauthlib google-api-python-client

One-time Google Cloud setup (needed before first run):
    1. Go to https://console.cloud.google.com/ → create or select a project
    2. APIs & Services → Enable APIs → enable "Gmail API"
    3. APIs & Services → Credentials → Create Credentials → OAuth client ID
       → Application type: Desktop app → download JSON → save as credentials.json
    4. APIs & Services → OAuth consent screen → add your Gmail address as a test user

Usage:
    # Preview matching messages without uploading
    python mbox_to_gmail.py --mbox archive.mbox --dry-run

    # Upload to Gmail (opens browser for OAuth on first run)
    python mbox_to_gmail.py --mbox archive.mbox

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
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

# Minimal scope: insert messages without reading existing mail
SCOPES = ["https://www.googleapis.com/auth/gmail.insert"]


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


def insert_message(service, raw_bytes: bytes) -> str:
    encoded = base64.urlsafe_b64encode(raw_bytes).decode()
    result = (
        service.users()
        .messages()
        .insert(
            userId="me",
            body={"raw": encoded},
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

    after_dt = datetime.fromisoformat(args.after).replace(tzinfo=timezone.utc)
    before_dt = datetime.fromisoformat(args.before).replace(tzinfo=timezone.utc)

    print(f"Date range: {after_dt.date()} < date < {before_dt.date()}")
    print(f"Opening {args.mbox} …")

    try:
        mbox = mailbox.mbox(args.mbox, create=False)
    except FileNotFoundError:
        sys.exit(f"ERROR: file not found: {args.mbox}")

    # Scan and collect matching messages
    matched: list[tuple[mailbox.mboxMessage, datetime]] = []
    skipped_no_date = 0
    for msg in mbox:
        dt = parse_date(msg)
        if dt is None:
            skipped_no_date += 1
            continue
        if in_range(dt, after_dt, before_dt):
            matched.append((msg, dt))

    total = len(list(mbox.keys())) if not matched else None  # avoid double iteration cost
    print(
        f"Found {len(matched)} messages in range"
        + (f"  ({skipped_no_date} skipped — no parseable Date header)" if skipped_no_date else "")
    )

    if not matched:
        return

    # Always show a preview table
    col = "{:<12}  {:<45}  {}"
    print()
    print(col.format("Date", "From", "Subject"))
    print("-" * 100)
    for msg, dt in matched:
        frm  = (msg.get("From",    "") or "")[:45]
        subj = (msg.get("Subject", "") or "")[:60]
        print(col.format(str(dt.date()), frm, subj))
    print()

    if args.dry_run:
        print("Dry run — nothing uploaded.")
        return

    creds = get_credentials(args.credentials, args.token)
    service = build("gmail", "v1", credentials=creds)

    ok = err = 0
    for i, (msg, dt) in enumerate(matched, 1):
        raw = msg.as_bytes()
        try:
            msg_id = insert_message(service, raw)
            print(f"[{i:>{len(str(len(matched)))}}/{len(matched)}] {dt.date()}  inserted → {msg_id}")
            ok += 1
        except HttpError as e:
            subj = msg.get("Subject", "")
            print(f"[{i}/{len(matched)}] ERROR ({e.status_code}): {e.reason}  subject={subj!r}", file=sys.stderr)
            err += 1
        if args.delay > 0 and i < len(matched):
            time.sleep(args.delay)

    print(f"\nDone. {ok} inserted, {err} errors.")


if __name__ == "__main__":
    main()
