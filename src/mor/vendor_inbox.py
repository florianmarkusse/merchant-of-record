"""What every vendor inbox shares (docs/design-messaging.md §7): the PSP's,
the bank's, the carrier's and that of the carrier's invoices.

Each inbox keeps a vendor's raw bytes before anything decodes them, unique
per account and body hash, with the fact that starts its decoding. The
hash only means "these bytes are stored already" (a webhook resent, a page
fetched again); the guard against a duplicate event is the vendor's own
id, where the decoded event is recorded. The tables, their facts and what
decoding does differ per inbox, so each inbox module writes its own
`store_inbox` and decoder; the results, the failure and the signature
check are here.
"""

import base64
import hashlib
import hmac
from dataclasses import dataclass
from enum import StrEnum


@dataclass(frozen=True)
class Stored[InboxId]:
    """The bytes are new: stored, with the fact that decodes them."""

    inbox_id: InboxId


@dataclass(frozen=True)
class AlreadyStored:
    """The same bytes arrived before: nothing new was written."""


class UndecodableKind(StrEnum):
    """Whose inbox the bytes are in, and what they should have held."""

    PSP_SETTLEMENT = "psp_settlement"  # a report, a payout or a page of lines
    PSP_NOTICE = "psp_notice"
    PSP_EVENTS = "psp_events"
    CARRIER_NOTICE = "carrier_notice"
    CARRIER_EVENTS = "carrier_events"
    BANK_TRANSACTIONS = "bank_transactions"
    CARRIER_INVOICES = "carrier_invoices"
    SHOP_NOTICE = "shop_notice"
    RAIL_EVENTS = "rail_events"


@dataclass(eq=False)
class UndecodableInbox[InboxId](Exception):
    """Stored bytes the decoder cannot read. The raw row stays; the delivery
    fails visibly and is retried, so a fixed decoder handles it later.
    Raised, not returned, so that the worker's net rolls back what the step
    wrote before it; `detail` is the decoder's own words, for a person."""

    kind: UndecodableKind
    inbox_id: InboxId
    detail: str


def body_sha256(body: bytes) -> str:
    """The inbox key's hash of the raw bytes, hex."""
    return hashlib.sha256(body).hexdigest()


def _mac(secret: str, body: bytes) -> hmac.HMAC:
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256)


def hmac_sha256_signed(secret: str, body: bytes, signature: str | None) -> bool:
    """Whether `signature` is the HMAC-SHA256 of the raw body under the
    account's secret, hex, as the fakes sign their webhooks. Compared in
    constant time; no secret or no signature is never signed. A provider
    module whose vendor signs this way calls it."""
    if signature is None or secret == "":
        return False
    # As bytes: `compare_digest` raises on text that is not ASCII.
    expected = _mac(secret, body).hexdigest()
    return hmac.compare_digest(expected.encode("ascii"), signature.encode("utf-8"))


def hmac_sha256_signed_base64(secret: str, body: bytes, signature: str | None) -> bool:
    """The same, the signature in base64, as Shopify signs."""
    if signature is None or secret == "":
        return False
    expected = base64.b64encode(_mac(secret, body).digest())
    return hmac.compare_digest(expected, signature.encode("utf-8"))
