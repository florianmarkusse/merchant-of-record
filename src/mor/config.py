import ipaddress
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urlsplit

from email_kit.smtp import SmtpSettings

from mor.sealed import SecretKeys, parse_secret_keys


class Environment(StrEnum):
    """Which provider accounts may be used: fakes in `dev`, fakes and a
    vendor's sandbox in `test`, live accounts in `prod`
    (design-architecture.md §6, `mor.provider_accounts`)."""

    DEV = "dev"
    TEST = "test"
    PROD = "prod"


# Where a storefront's slug stands in the pattern of their addresses.
SLUG_PLACE = "{slug}"
DEFAULT_SELF_URL = "http://127.0.0.1:8741"


@dataclass(frozen=True, kw_only=True)
class Settings:
    environment: Environment
    database_url: str
    # Our own address as seen from this machine: where the server listens,
    # where seeded accounts reach the fakes, and where the fakes send their
    # webhooks (docs/design-test-setup.md §2).
    self_url: str
    # Where a browser reaches the fake PSP's card fields: the same server
    # under another origin, so the CSP must allow it as it would a real
    # PSP's (docs/design-payments.md §4, card fields). Unused in prod.
    fake_psp_origin: str
    # The address of a storefront, with `{slug}` for its name: a host of its own, apart
    # from ours (docs/design-storefront.md §6).
    storefront_origin: str
    # What the secrets in our database are encrypted with (`mor.sealed`).
    secret_keys: SecretKeys
    # Public IPs or CIDRs our outbound vendor calls leave from (Shopify's IP allowlist,
    # docs/design-storefront.md §12).
    egress_ips: tuple[str, ...] = ()
    # The mail server: required in prod, optional in test (falls back to
    # logs/emails.log when unset), never used in dev (docs/design-sign-in.md §4).
    smtp: SmtpSettings | None = None
    # Whether `/staff/*` and the `/_fake/` control panel require a staff session:
    # always True in prod and test, False in dev unless STAFF_SIGN_IN=1.
    staff_sign_in_required: bool = False


# In dev only: no secret stored there is a real one.
DEV_SECRET_KEYS = "1:" + "00" * 32


def fake_origin_for(self_url: str) -> str:
    """`127.0.0.1` beside `localhost`: two origins, one server. Another
    host has no such twin, and the fake then shares our origin."""
    return self_url.replace("//127.0.0.1", "//localhost", 1)


def storefronts_beside(self_url: str) -> str:
    """Under `localhost`, whose names all lead a browser to this machine."""
    port = urlsplit(self_url).port
    return f"http://{SLUG_PLACE}.localhost" + ("" if port is None else f":{port}")


def _storefront_origin(
    env: Mapping[str, str], environment: Environment, self_url: str
) -> str:
    origin = env.get("STOREFRONT_ORIGIN")
    if origin is None:
        if environment == Environment.PROD:
            raise ValueError("STOREFRONT_ORIGIN must be set in prod")
        return storefronts_beside(self_url)
    parts = urlsplit(origin)
    if (
        parts.scheme not in ("http", "https")
        or not parts.netloc.startswith(f"{SLUG_PLACE}.")
        or origin != f"{parts.scheme}://{parts.netloc}"
    ):
        raise ValueError(
            f"STOREFRONT_ORIGIN must be like https://{SLUG_PLACE}.shops.example,"
            f" got {origin!r}"
        )
    return origin


def _egress_ips(env: Mapping[str, str]) -> tuple[str, ...]:
    raw = env.get("EGRESS_IPS", "").strip()
    if raw == "":
        return ()
    parsed: list[str] = []
    for item in raw.split(","):
        part = item.strip()
        if part == "":
            raise ValueError(f"EGRESS_IPS has an empty entry: {raw!r}")
        try:
            if "/" in part:
                parsed.append(str(ipaddress.ip_network(part, strict=False)))
            else:
                parsed.append(str(ipaddress.ip_address(part)))
        except ValueError:
            raise ValueError(
                f"EGRESS_IPS must be comma-separated IPs or CIDRs, got {part!r}"
            ) from None
    return tuple(parsed)


SMTP_FIELDS = ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "EMAIL_FROM")


def _smtp(
    env: Mapping[str, str], environment: Environment, self_url: str
) -> SmtpSettings | None:
    """Required in prod and on any https:// test server; optional on local http://
    test (if any SMTP_* var is set, all are required; if none are set, falls back to
    logs/emails.log); never used in dev."""
    if environment == Environment.DEV:
        return None
    given: dict[str, str] = {}
    for name in SMTP_FIELDS:
        value = env.get(name, "")
        if value != "":
            given[name] = value
    if (
        environment == Environment.TEST
        and not self_url.startswith("https://")
        and not given
    ):
        return None
    for name in SMTP_FIELDS:
        if name not in given:
            raise ValueError(
                f"{name} must be set in {environment.value}: docs/design-sign-in.md §4"
            )
    if not (given["SMTP_PORT"].isascii() and given["SMTP_PORT"].isdigit()):
        raise ValueError(f"SMTP_PORT must be a number, got {given['SMTP_PORT']!r}")
    return SmtpSettings(
        host=given["SMTP_HOST"],
        port=int(given["SMTP_PORT"]),
        user=given["SMTP_USER"],
        password=given["SMTP_PASSWORD"],
        sender=given["EMAIL_FROM"],
    )


def _staff_sign_in_required(env: Mapping[str, str], environment: Environment) -> bool:
    """Always required in test and prod; off in dev unless STAFF_SIGN_IN=1."""
    raw = env.get("STAFF_SIGN_IN", "").strip()
    if environment != Environment.DEV:
        if raw in ("0", "false", "no"):
            raise ValueError(f"STAFF_SIGN_IN cannot be disabled in {environment.value}")
        if raw not in ("", "1", "true", "yes"):
            raise ValueError(f"STAFF_SIGN_IN must be 0 or 1, got {raw!r}")
        return True
    if raw in ("", "0", "false", "no"):
        return False
    if raw in ("1", "true", "yes"):
        return True
    raise ValueError(f"STAFF_SIGN_IN must be 0 or 1, got {raw!r}")


def load_settings(env: Mapping[str, str]) -> Settings:
    """Read settings once at startup, from the environment the caller passes
    (`os.environ`). No module reads the environment on import. A bad value is
    an operator mistake at startup, so it raises with the reason."""
    raw_environment = env.get("ENVIRONMENT", "dev")
    try:
        environment = Environment(raw_environment)
    except ValueError:
        raise ValueError(
            f"ENVIRONMENT must be one of {[e.value for e in Environment]},"
            f" got {raw_environment!r}"
        ) from None
    database_url = env.get("DATABASE_URL", "postgresql:///mor_dev")
    self_url = env.get("SELF_URL", DEFAULT_SELF_URL).rstrip("/")
    fake_psp_origin = env.get(
        "FAKE_PSP_BROWSER_ORIGIN", fake_origin_for(self_url)
    ).rstrip("/")
    raw_keys = env.get("SECRET_KEYS")
    if raw_keys is None:
        if environment != Environment.DEV:
            raise ValueError(
                "SECRET_KEYS must be set outside dev: docs/design-test-setup.md §2"
            )
        raw_keys = DEV_SECRET_KEYS
    return Settings(
        environment=environment,
        database_url=database_url,
        self_url=self_url,
        fake_psp_origin=fake_psp_origin,
        storefront_origin=_storefront_origin(env, environment, self_url),
        secret_keys=parse_secret_keys(raw_keys),
        egress_ips=_egress_ips(env),
        smtp=_smtp(env, environment, self_url),
        staff_sign_in_required=_staff_sign_in_required(env, environment),
    )
