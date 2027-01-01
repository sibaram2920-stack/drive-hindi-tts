"""Local one-time OAuth 2.0 token generator for Google Drive API.

Run once on your Windows PC with `credentials.json` (Desktop App OAuth 2.0)
in the same folder to produce a permanent `token.json` containing a
`refresh_token` with full Google Drive scope.

IMPORTANT:
Set your Google Cloud OAuth Consent Screen to "In Production" so the
refresh token does not expire after 7 days.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/drive"]
BASE_DIR = Path(__file__).resolve().parent
CREDENTIALS_FILE = BASE_DIR / "credentials.json"
TOKEN_FILE = BASE_DIR / "token.json"


def find_credentials_file() -> Path:
    if CREDENTIALS_FILE.exists():
        return CREDENTIALS_FILE

    matches = sorted(BASE_DIR.glob("client_secret*.json"))
    if matches:
        return matches[0]

    print(
        f"[ERROR] Could not find '{CREDENTIALS_FILE.name}' (or client_secret*.json) "
        f"in {BASE_DIR}.\n"
        "Download your Desktop App OAuth 2.0 JSON from Google Cloud Console and "
        "save it as 'credentials.json' in this folder."
    )
    sys.exit(1)


def main() -> None:
    cred_path = find_credentials_file()
    print(f"[INFO] Using OAuth client file: {cred_path.name}")

    creds: Credentials | None = None
    if TOKEN_FILE.exists():
        try:
            creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)
        except Exception as exc:
            print(f"[WARN] Existing token.json could not be loaded ({exc}). Regenerating...")
            creds = None

    if creds and creds.valid and creds.refresh_token:
        print(f"[OK] Valid token with refresh_token already exists at: {TOKEN_FILE}")
        return

    if creds and creds.expired and creds.refresh_token:
        try:
            print("[INFO] Refreshing expired token...")
            creds.refresh(Request())
        except Exception as exc:
            print(f"[WARN] Token refresh failed ({exc}). Starting fresh browser login...")
            creds = None

    if not creds or not creds.refresh_token:
        flow = InstalledAppFlow.from_client_secrets_file(str(cred_path), SCOPES)
        # prompt='consent' and access_type='offline' guarantee a refresh_token is issued.
        creds = flow.run_local_server(
            port=0,
            access_type="offline",
            prompt="consent",
            open_browser=True,
        )

    token_json = creds.to_json()
    parsed = json.loads(token_json)
    if not parsed.get("refresh_token"):
        print(
            "[ERROR] Google did not return a refresh_token.\n"
            "Go to https://myaccount.google.com/permissions, revoke access for this app, "
            "and re-run generate_token.py."
        )
        sys.exit(1)

    TOKEN_FILE.write_text(token_json, encoding="utf-8")
    print(f"[OK] Saved permanent token to: {TOKEN_FILE}")
    print("[OK] Next step: copy the ENTIRE contents of token.json into your GitHub secret 'DRIVE_TOKEN_JSON'.")
    print("[REMINDER] Make sure your Google Cloud OAuth Consent Screen is set to 'In Production'!")


if __name__ == "__main__":
    main()
