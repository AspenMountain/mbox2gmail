# mbox_to_gmail

Extracts a date-bounded slice of an MBOX archive and inserts the messages directly
into a Gmail account's All Mail via the Gmail API — no sending, no threading side-effects,
original timestamps preserved.

## Requirements

Python 3.10+ and two Google client libraries:

```bash
pip install google-auth-oauthlib google-api-python-client
# or
pip install -r requirements.txt
```

## Setup

### Option A — Personal / OAuth (single user, any Gmail account)

1. Open [console.cloud.google.com](https://console.cloud.google.com) and create or select a project.
2. **APIs & Services → Enable APIs** → enable **Gmail API**.
3. **APIs & Services → Credentials → Create Credentials → OAuth client ID**
   - Application type: **Desktop app**
   - Download the JSON and save it as `credentials.json` beside the script.
4. **APIs & Services → OAuth consent screen → Test users** — add the Gmail address
   you'll be importing into.

The OAuth flow opens a browser window on the first run and caches the token in
`token.json` for subsequent runs. To import for a second user, pass a different
`--token` path so each user has their own cached token.

### Option B — Workspace admin / Service Account + Domain-Wide Delegation

Use this when you are a Google Workspace admin and need to import mail on behalf of
users in your domain — no browser flow required for any user.

**Google Cloud Console:**

1. Create or select a project and enable the **Gmail API** (same as above).
2. **IAM & Admin → Service Accounts → Create Service Account**.
   - After creation, open the SA → **Keys → Add Key → JSON** → save as `sa-key.json`.
   - Note the **OAuth2 Client ID** shown on the SA detail page (a long integer).

**Google Workspace Admin Console** (`admin.google.com`):

3. **Security → Access and data controls → API controls → Manage Domain-Wide Delegation → Add new**.
   - Client ID: paste the numeric OAuth2 client ID from step 2.
   - OAuth scopes (one per line):
     ```
     https://www.googleapis.com/auth/gmail.insert
     https://www.googleapis.com/auth/gmail.labels
     ```
4. Save. Propagation can take a few minutes.

## Usage

```bash
# Preview matched messages without uploading (safe to run first)
python mbox_to_gmail.py --mbox archive.mbox --dry-run

# Upload using OAuth (opens browser on first run)
python mbox_to_gmail.py --mbox archive.mbox

# Upload as Workspace admin acting on behalf of another user
python mbox_to_gmail.py --mbox archive.mbox \
    --service-account sa-key.json --impersonate user@yourdomain.com

# Custom date range
python mbox_to_gmail.py --mbox archive.mbox --after 2025-01-01 --before 2025-06-01

# Preserve Gmail labels from the MBOX (see section below)
python mbox_to_gmail.py --mbox archive.mbox --apply-labels
```

## Gmail labels and X-Gmail-Labels

**By default, labels are not applied.** Every inserted message lands in All Mail and
nowhere else, regardless of any `X-Gmail-Labels` header in the raw message.

`X-Gmail-Labels` is a non-standard header that Gmail Takeout writes into exported MBOX
files purely for human reference. The Gmail API (`users.messages.insert`) does not parse
or honour it — labels must be supplied explicitly via the `labelIds` request parameter.

Pass `--apply-labels` to opt in. The script will:

1. Parse the `X-Gmail-Labels` header on each message (comma-separated names).
2. Map well-known system labels by name (see table below).
3. Fetch your account's user-defined labels once and cache them for the run.
4. Apply all resolved IDs to the `insert` call.
5. Print a warning for any label name it cannot resolve, then skip it.

**Trash warning:** if a message carries the `Trash` label and you pass `--apply-labels`,
it will be inserted into Trash — that is usually not what you want for an archive
operation. Check the dry-run preview table first.

### System label name → Gmail label ID

| Name in X-Gmail-Labels  | Gmail label ID       |
|-------------------------|----------------------|
| Inbox                   | INBOX                |
| Starred                 | STARRED              |
| Important               | IMPORTANT            |
| Sent / Sent Mail        | SENT                 |
| Trash                   | TRASH                |
| Spam                    | SPAM                 |
| Draft                   | DRAFT                |
| Unread                  | UNREAD               |
| Category Personal       | CATEGORY_PERSONAL    |
| Category Social         | CATEGORY_SOCIAL      |
| Category Promotions     | CATEGORY_PROMOTIONS  |
| Category Updates        | CATEGORY_UPDATES     |
| Category Forums         | CATEGORY_FORUMS      |

User-defined labels are resolved by exact name (case-insensitive) via a live API call.

## Authentication

| Situation | Flags to use | Browser flow? |
|---|---|---|
| Your own Gmail / single user | *(none — OAuth default)* | Once per user |
| Workspace admin, any domain user | `--service-account` + `--impersonate` | Never |

`--service-account` and `--impersonate` must always be used together.

### OAuth scopes required

| Scope | Purpose |
|---|---|
| `gmail.insert` | Write messages into the mailbox |
| `gmail.labels` | Read label list to resolve `X-Gmail-Labels` names |

These are the minimum required scopes. The script cannot read, modify, or delete
existing messages.

If you previously ran the script before `gmail.labels` was added, delete `token.json`
and re-authenticate.

## Options

| Flag                | Default            | Description                                                      |
|---------------------|--------------------|------------------------------------------------------------------|
| `--mbox`            | *(required)*       | Path to the `.mbox` file                                         |
| `--after`           | `2026-03-30`       | Exclusive lower date bound (`YYYY-MM-DD`)                        |
| `--before`          | `2026-05-14`       | Exclusive upper date bound (`YYYY-MM-DD`)                        |
| `--service-account` | —                  | Service account key JSON for Workspace DWD                       |
| `--impersonate`     | —                  | Workspace user email to act on behalf of                         |
| `--credentials`     | `credentials.json` | OAuth client secrets (OAuth path only)                           |
| `--token`           | `token.json`       | Cached OAuth token, created on first run (OAuth path only)       |
| `--apply-labels`    | off                | Parse and apply `X-Gmail-Labels` from each message               |
| `--dry-run`         | off                | Print the match table without uploading anything                 |
| `--delay`           | `0.1`              | Seconds to sleep between API calls (rate-limit headroom)         |

## How it works

1. Opens the MBOX with Python's built-in `mailbox.mbox`.
2. Parses the `Date:` header of every message using `email.utils.parsedate_to_datetime`
   (handles all RFC 2822 timezone variants).
3. Filters to messages strictly between `--after` and `--before` (both bounds exclusive).
4. Prints a preview table (Date / From / Subject / X-Gmail-Labels).
5. On upload: encodes each raw message as base64url and calls
   `users.messages.insert` with `internalDateSource=dateHeader` so Gmail records
   the original send time rather than the import time.
