"""Enroll, list and revoke staff people from the command line
(docs/design-sign-in.md §6).

    uv run python -m mor.staff enroll staff@example.com [--rotate-totp]
    uv run python -m mor.staff revoke staff@example.com
    uv run python -m mor.staff list

Enrollment seals a new TOTP secret with `SECRET_KEYS` and prints the Base32 secret,
`otpauth://` URI (labelled by environment: BorderTabby / BorderTabby Sandbox /
BorderTabby Dev) and a QR code to scan into an authenticator app.
"""

import argparse
import asyncio
import os
import random
import sys
from datetime import UTC, datetime

import segno
from conventions_core.dates import nato_minute
from email_kit.address import parse_address
from postgresql_kit.connection import transaction

from mor.audit import Actor, ActorKind
from mor.config import load_settings
from mor.db.connect import connect
from mor.ids import ActorId
from mor.staff.access import (
    AccessRestored,
    AlreadyEnrolled,
    NotStaff,
    StaffEnrolled,
    StaffRevoked,
    enroll_staff,
    revoke_staff,
    staff_members,
)
from mor.staff.totp import provisioning_uri


OPERATOR = Actor(ActorKind.STAFF, ActorId("cli"))


def _terminal_qr(uri: str) -> str:
    """Compact half-block Unicode QR code for the terminal."""
    matrix = segno.make(uri, error="m").matrix
    border = 2
    size = len(matrix) + 2 * border
    padded: list[list[bool]] = []
    for y in range(size):
        row: list[bool] = []
        for x in range(size):
            my = y - border
            mx = x - border
            dark = (
                0 <= my < len(matrix) and 0 <= mx < len(matrix) and bool(matrix[my][mx])
            )
            row.append(dark)
        padded.append(row)
    lines: list[str] = []
    for y in range(0, size, 2):
        chars: list[str] = []
        top = padded[y]
        bottom = padded[y + 1] if y + 1 < size else [False] * size
        for upper, lower in zip(top, bottom, strict=True):
            if upper and lower:
                chars.append("█")
            elif upper:
                chars.append("▀")
            elif lower:
                chars.append("▄")
            else:
                chars.append(" ")
        lines.append("".join(chars))
    return "\n".join(lines)


async def _main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m mor.staff")
    commands = parser.add_subparsers(dest="command", required=True)

    enroll = commands.add_parser("enroll", help="enroll a staff person with TOTP")
    enroll.add_argument("email")
    enroll.add_argument(
        "--rotate-totp",
        action="store_true",
        help="replace an existing TOTP secret",
    )

    revoke = commands.add_parser("revoke", help="revoke a staff person's access")
    revoke.add_argument("email")

    commands.add_parser("list", help="list active staff people")

    args = parser.parse_args(argv)
    settings = load_settings(os.environ)
    now = datetime.now(UTC)
    rng = random.SystemRandom()

    match args.command:
        case "enroll":
            email = parse_address(args.email)
            if email is None:
                print(f"not one email address: {args.email}", file=sys.stderr)
                return 1
            async with await connect(settings.database_url) as conn, transaction(conn):
                outcome = await enroll_staff(
                    conn,
                    email,
                    settings.secret_keys,
                    OPERATOR,
                    now,
                    rng,
                    rotate_totp=bool(args.rotate_totp),
                )
            match outcome:
                case AlreadyEnrolled():
                    print(
                        f"{email} is already enrolled. Pass --rotate-totp to replace"
                        " the authenticator secret.",
                        file=sys.stderr,
                    )
                    return 1
                case AccessRestored():
                    print(
                        f"Restored staff access for {email} (existing authenticator"
                        " secret kept)."
                    )
                    return 0
                case StaffEnrolled(secret_b32=secret_b32):
                    uri = provisioning_uri(secret_b32, email, settings.environment)
                    print(f"Enrolled staff: {email}")
                    print(f"TOTP secret (shown once): {secret_b32}")
                    print(f"URI: {uri}")
                    print(_terminal_qr(uri))
                    return 0
        case "revoke":
            email = parse_address(args.email)
            if email is None:
                print(f"not one email address: {args.email}", file=sys.stderr)
                return 1
            async with await connect(settings.database_url) as conn, transaction(conn):
                revoked = await revoke_staff(conn, email, OPERATOR, now)
            match revoked:
                case NotStaff():
                    print(f"{email} does not have staff access", file=sys.stderr)
                    return 1
                case StaffRevoked():
                    print(f"Revoked staff access for {email}")
                    return 0
        case "list":
            async with await connect(settings.database_url) as conn:
                members = await staff_members(conn)
            if not members:
                print("No staff enrolled.")
                return 0
            for member in members:
                totp = (
                    nato_minute(member.totp_enrolled_at)
                    if member.totp_enrolled_at is not None
                    else "none"
                )
                print(f"{member.email}\tsince {nato_minute(member.since)}\ttotp {totp}")
            return 0
        case _:
            raise AssertionError(f"unknown command: {args.command}")


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main(sys.argv[1:])))
