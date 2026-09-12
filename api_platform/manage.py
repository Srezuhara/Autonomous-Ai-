"""
api_platform/manage.py — operator commands (Phase 28)
=====================================================

    venv/Scripts/python.exe -m api_platform.manage create-admin --email you@example.com
    venv/Scripts/python.exe -m api_platform.manage create-admin --email you@example.com --claim-legacy
    venv/Scripts/python.exe -m api_platform.manage promote --email someone@example.com

Admins are made here and nowhere else. There is deliberately no API endpoint
that grants the admin role: anything reachable over HTTP is reachable by the
public, and the first person to find such an endpoint would own the platform.

The password is read with getpass (or from stdin with --password-stdin, for
scripts), never from a command-line argument, where it would land in shell
history and the process list.
"""

from __future__ import annotations

import argparse
import getpass
import sys

from api_platform import database as db
from api_platform.security import PasswordPolicyError, hash_password


def _read_password(from_stdin: bool) -> str:
    if from_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    first = getpass.getpass("Password: ")
    if getpass.getpass("Repeat password: ") != first:
        raise SystemExit("Passwords did not match.")
    return first


def create_admin(email: str, password: str, claim_legacy: bool) -> str:
    db.initialize_db()
    existing = db.get_user_by_email(email)
    if existing:
        db.update_user(existing["id"], role="admin",
                       email_verified_at=existing["email_verified_at"]
                       or db.utcnow().isoformat())
        user_id = existing["id"]
        message = f"Existing user {email} is now an admin."
    else:
        user = db.create_user(email, hash_password(password), role="admin")
        # The operator is at the keyboard; there is no inbox to prove.
        db.update_user(user["id"], email_verified_at=db.utcnow().isoformat())
        user_id = user["id"]
        message = f"Created admin {email}."
    if claim_legacy:
        n = db.claim_legacy_projects(user_id)
        message += f" Claimed {n} build(s) that predate accounts."
    return message


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m api_platform.manage")
    sub = ap.add_subparsers(dest="command", required=True)

    ca = sub.add_parser("create-admin", help="create an admin, or promote an existing user")
    ca.add_argument("--email", required=True)
    ca.add_argument("--password-stdin", action="store_true",
                    help="read the password from the first line of stdin")
    ca.add_argument("--claim-legacy", action="store_true",
                    help="assign every build that predates accounts to this admin")

    pr = sub.add_parser("promote", help="give an existing user the admin role")
    pr.add_argument("--email", required=True)

    args = ap.parse_args(argv)

    # Before ANY query. The first version looked the email up first and
    # migrated later, so on a fresh or pre-0003 database — exactly where an
    # operator runs this for the first time — it died with "no such table:
    # users". Found by running it against a new database, not by the tests.
    db.initialize_db()

    if args.command == "create-admin":
        password = ""
        if not db.get_user_by_email(args.email):
            password = _read_password(args.password_stdin)
        try:
            print(create_admin(args.email, password, args.claim_legacy))
        except PasswordPolicyError as e:
            print(f"Refused: {e}", file=sys.stderr)
            return 2
        return 0

    if args.command == "promote":
        db.initialize_db()
        user = db.get_user_by_email(args.email)
        if not user:
            print(f"No user with email {args.email}.", file=sys.stderr)
            return 1
        db.update_user(user["id"], role="admin")
        print(f"{args.email} is now an admin.")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
