"""RFC 6238 TOTP authenticator codes for staff sign-in (docs/design-sign-in.md §6).

Uses SHA-1, 6 digits, 30-second steps and a ±1 step (±30 s) clock-skew window, which
matches every standard authenticator app (Google Authenticator, 1Password, Bitwarden,
Authy). Each environment gets its own issuer name so sandbox and prod entries are
easy to tell apart."""

import base64
import hmac
import random
from datetime import datetime

from cryptography.hazmat.primitives.hashes import SHA1
from cryptography.hazmat.primitives.twofactor.totp import TOTP
from email_kit.address import EmailAddress

from mor.config import Environment


SECRET_BYTES = 20
DIGITS = 6
PERIOD_SECONDS = 30
WINDOW_STEPS = 1


def issuer_for(environment: Environment) -> str:
    """Distinct authenticator label per environment."""
    match environment:
        case Environment.PROD:
            return "BorderTabby"
        case Environment.TEST:
            return "BorderTabby Sandbox"
        case Environment.DEV:
            return "BorderTabby Dev"


def new_secret(rng: random.Random) -> str:
    """20 random bytes as unpadded uppercase Base32."""
    return base64.b32encode(rng.randbytes(SECRET_BYTES)).decode("ascii").rstrip("=")


def _decode_secret(secret_b32: str) -> bytes:
    padding = "=" * ((8 - len(secret_b32) % 8) % 8)
    return base64.b32decode(secret_b32 + padding, casefold=True)


def _totp(secret_b32: str) -> TOTP:
    return TOTP(_decode_secret(secret_b32), DIGITS, SHA1(), PERIOD_SECONDS)


def provisioning_uri(
    secret_b32: str, email: EmailAddress, environment: Environment
) -> str:
    return _totp(secret_b32).get_provisioning_uri(str(email), issuer_for(environment))


def step_of(now: datetime) -> int:
    return int(now.timestamp()) // PERIOD_SECONDS


def code_at(secret_b32: str, step: int) -> str:
    return _totp(secret_b32).generate(step * PERIOD_SECONDS).decode("ascii")


def matching_step(
    secret_b32: str, typed: str, now: datetime, last_used_step: int | None
) -> int | None:
    """The matched TOTP time step, or None if invalid or replayed."""
    if not (len(typed) == DIGITS and typed.isascii() and typed.isdigit()):
        return None
    current = step_of(now)
    for offset in range(-WINDOW_STEPS, WINDOW_STEPS + 1):
        step = current + offset
        if last_used_step is not None and step <= last_used_step:
            continue
        if hmac.compare_digest(typed, code_at(secret_b32, step)):
            return step
    return None
