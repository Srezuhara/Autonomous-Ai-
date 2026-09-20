"""
tools/gmail_refresh_token.py — get the one refresh token the mailer needs
========================================================================

Run this ONCE, on a machine with a browser, to turn a Google OAuth client into
the `GMAIL_REFRESH_TOKEN` that `api_platform/mailer.py` exchanges for access
tokens. The refresh token is the only long-lived secret involved, and it can be
revoked from the Google account page without touching this code.

    venv/Scripts/python.exe tools/gmail_refresh_token.py

It reads GMAIL_CLIENT_ID and GMAIL_CLIENT_SECRET from the environment (or asks
for them), opens Google's consent screen, catches the redirect on a loopback
port, and prints the refresh token. Nothing is written to disk: paste the token
into `.env` yourself, so it never lands somewhere you did not choose.

Prerequisites are in `docs/EMAIL_SETUP.md`. The one that bites: while the
consent screen is in "Testing", Google expires refresh tokens after seven days.
Publish it before relying on this.
"""

from __future__ import annotations

import os
import secrets
import socket
import sys
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
#: Full SMTP access. Gmail's narrower `gmail.send` scope does not cover the
#: SMTP endpoint, only the REST API, and the mailer speaks SMTP.
SCOPE = "https://mail.google.com/"

_result: dict[str, str] = {}


class _Catch(BaseHTTPRequestHandler):
    """Catches exactly one redirect and says so in the browser."""

    def do_GET(self):                                    # noqa: N802
        query = urllib.parse.urlparse(self.path).query
        _result.update({k: v[0] for k, v in urllib.parse.parse_qs(query).items()})
        ok = "code" in _result
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(
            b"<h1>Done. You can close this tab.</h1>" if ok else
            b"<h1>No code came back. Check the terminal.</h1>")

    def log_message(self, *args):                        # keep the console clean
        pass


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _ask(name: str) -> str:
    value = os.getenv(name, "").strip()
    if value:
        return value
    value = input(f"{name}: ").strip()
    if not value:
        sys.exit(f"{name} is required.")
    return value


def main() -> int:
    client_id = _ask("GMAIL_CLIENT_ID")
    client_secret = _ask("GMAIL_CLIENT_SECRET")

    port = _free_port()
    redirect_uri = f"http://localhost:{port}/"
    state = secrets.token_urlsafe(16)

    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPE,
        # `offline` is what asks for a refresh token at all, and `consent`
        # forces a fresh one — without it Google returns none on a second
        # authorisation of the same client, and the script appears to fail.
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    })

    print(f"\nThis redirect URI must be registered on the OAuth client:\n"
          f"    {redirect_uri}\n"
          f"(Add it under 'Authorized redirect URIs' if the consent screen "
          f"refuses.)\n")
    print("Opening the consent screen. If nothing opens, visit:\n")
    print(url + "\n")
    try:
        webbrowser.open(url)
    except Exception:
        pass

    server = HTTPServer(("127.0.0.1", port), _Catch)
    server.timeout = 300
    server.handle_request()
    server.server_close()

    if _result.get("state") != state:
        return _fail("The redirect did not carry back the state this script "
                     "sent. Nothing was exchanged.")
    if "code" not in _result:
        return _fail(f"No authorization code: {_result.get('error', 'no answer')}")

    import httpx

    response = httpx.post(TOKEN_URL, timeout=30, data={
        "code": _result["code"],
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    })
    body = response.json() if response.content else {}
    if response.status_code != 200 or "refresh_token" not in body:
        return _fail(f"Google did not return a refresh token "
                     f"({body.get('error', response.status_code)}). "
                     f"If this says 'invalid_grant', the code expired — run it "
                     f"again and finish the consent screen promptly.")

    print("\n" + "=" * 68)
    print("Put this in .env (and nowhere else):\n")
    print(f"GMAIL_REFRESH_TOKEN={body['refresh_token']}")
    print("=" * 68)
    print("\nIt does not expire on its own once the consent screen is "
          "published, but revoking the app's access in the Google account "
          "page invalidates it immediately.")
    return 0


def _fail(message: str) -> int:
    print(f"\n{message}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
