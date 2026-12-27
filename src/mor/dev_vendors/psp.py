"""The fake PSP: takes a payment through a hosted page or a QR, captures
it, cancels it, and reports what happens (docs/design-payments.md §2).

A made-up acquirer API, with PSP-side accounts as a path segment
(`A` = /_fake/psp/{account}):

    POST A/setup                 {"capture": sale|authorise_capture, "keyed",
                                  "webhook_url"?, "webhook_secret"?,
                                  "webhook_payload"?: full|thin,
                                  "refunds"?: at_once|pending,
                                  "partial_refunds"?: bool}
                                 what a merchant sets on the PSP's dashboard
    POST A/payments              {"reference", "amount_minor", "currency",
                                  "method": card|qr, "return_url"}
         Idempotency-Key: on a keyed account a key seen before replays the
         first answer, for good
         201 {"payment"}         status requires_action, with its action
         402 {"error": "declined", "payment"}   after a scripted `decline`
    GET  A/payments?reference=…  {"payments": [...]} (lookup)
    GET  A/payments/{id}         {"payment", "events": [...]} (poll, thin)
    POST A/payments/{id}/capture {"amount_minor"}, Idempotency-Key
         200 {"payment"} | 409 {"error": "not_capturable", "payment"}
    POST A/payments/{id}/cancel  200 {"payment"} | 409 {"error":
                                 "already_final", "payment"}
    POST A/payments/{id}/release {"outcome": paid|declined|expired,
                                  "push"?: once|twice|bad_signature}
                                 what the buyer does on the hosted page or
                                 the phone does with the QR
    POST A/refunds               {"payment_id", "reference", "amount_minor"},
                                 Idempotency-Key as for a payment
         201 {"refund"}          succeeded, or pending where the account
                                 says so; with `balance_short` scripted a
                                 card's refund waits and a QR's fails at once,
                                 as at Stripe (docs/design-refunds.md §2)
         409 {"error": "not_captured" | "amount_too_large" |
              "partial_not_supported" | "disputed"}
                                 no refund was made
    GET  A/refunds?reference=…   {"refunds": [...]} (lookup)
    GET  A/refunds/{id}          {"refund", "events": [...]} (poll, thin)
    POST A/refunds/{id}/release  {"outcome": succeeded|failed, "push"?}
                                 what the buyer's bank says: a pending refund
                                 ends, or one that succeeded fails after all
    POST A/payments/{id}/dashboard-refund   {"amount_minor"}: a person
                                 refunds on the PSP's dashboard, under a
                                 reference that is not ours
    POST A/payments/{id}/dispute {"amount_minor", "reason",
                                  "stage"?: inquiry|dispute,
                                  "debit"?: with_notice|first|later, "push"?}
                                 the buyer's bank asks, or takes the money
                                 back: its notice before, after or without the
                                 debit (docs/design-disputes.md §5)
         201 {"dispute"} | 409 {"error": "not_captured" | "amount_too_large"}
    GET  A/disputes?after=…      {"disputes": [id, ...]}, oldest first
    GET  A/disputes/{id}         {"dispute", "events": [...]} (poll, thin)
    POST A/disputes/{id}/evidence   {"explanation", ...}, Idempotency-Key as
                                 for a payment: once, and final
    POST A/disputes/{id}/accept  {}, Idempotency-Key as for a payment
         200 {"dispute"} | 409 {"error": "not_open" | "already_submitted" |
                                 "past_deadline"}
    POST A/disputes/{id}/release {"outcome": opened|debited|won|lost|closed,
                                  "debit"?, "push"?}
                                 what the buyer's bank does next: an inquiry
                                 becomes a dispute or is closed, a debit comes
                                 after its notice, a decision, and a later
                                 round that turns one around
    POST A/events/redeliver      {"all"?}: push failed webhooks again, or
                                 every event again (old ones after new)
    GET  /_fake/psp/pay/{id}     the hosted page: approve, decline, or leave
    POST /_fake/psp/pay/{id}     the buyer's choice; then back to return_url
    GET  /_fake/psp/js/fields.js the card-fields script, as Stripe's
                                 js.stripe.com: `FakePsp.mount(element,
                                 secret)` frames the card form
    GET  /_fake/psp/fields/{secret}   the card form, in that frame
    POST /_fake/psp/fields/{secret}   the card, to the PSP's top-level page:
                                 4242… approves, 4000…0002 declines,
                                 4000…3220 asks for 3-D Secure; then back to
                                 return_url (docs/design-payments.md §4)
    POST /_fake/psp/faults       {"account", "operation", "fault"}: script
                                 the next call of an operation to fail, or
                                 the next create to be declined
    POST A/settlements           {"faults"?: [...], "bank_faults"?: [...]}:
                                 cut a batch now, one per currency, of every
                                 captured payment not settled yet, every
                                 refund paid and every one that came back,
                                 and each time a dispute took or returned
                                 money (docs/design-payments.md §7); a currency
                                 that comes to less than SMALLEST_PAYOUT_MINOR
                                 waits for a later cut; each payout
                                 leaves a pending credit at the account's
                                 fake bank destination (mor.dev_vendors.bank)
    GET  A/settlement-files?after=      {"files": [...]}, oldest first
    GET  A/settlement-files/{name}      a report, as Adyen's: CSV, a row
                                        per line, then the payout's row
    GET  A/payouts?after=               {"payouts": [...]}, oldest first
    GET  A/payouts/{id}                 the payout, as Stripe's: amount,
                                        reconciliation_status
    GET  A/payouts/{id}/lines?starting_after=   {"data", "has_more"},
                                        newest first; 409 while the
                                        payout's reconciliation is in
                                        progress

Amounts are in the PSP's own minor units, ISO 4217's (IDR has 2 here),
so our client converts. Events are released by a call, never by a timer.
Its state is its own (schema `fake_vendor`, its own connections), as a
third party's would be; `psp_fake_charge` counts the money it took, and
`psp_fake_refund` holds what it gave back, `psp_fake_dispute` what banks took.
"""

import csv
import hashlib
import hmac
import io
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import parse_qsl

import httpx2
import msgspec
from conventions_core.dates import rfc3339_seconds
from html_builder import (
    Child,
    body,
    button,
    document,
    form,
    h1,
    head,
    html,
    input_,
    label,
    link,
    meta,
    p,
    title,
)
from postgresql_kit.connection import Connect, transaction
from postgresql_kit.rows import (
    fetch_all,
    fetch_one,
    has_row,
    maybe_value,
    one_row,
    one_value,
)
from psycopg.rows import class_row
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import (
    HTMLResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from starlette.routing import Route

from mor.dates import AwareDatetime
from mor.dev_vendors.answers import json_answer
from mor.dev_vendors.bank import BankFault, credit_payout
from mor.dev_vendors.connection import FakeConnection
from mor.dev_vendors.hang import Hang


type Capture = Literal["sale", "authorise_capture"]
type Status = Literal[
    "requires_action", "authorised", "captured", "declined", "expired", "cancelled"
]
type EventKind = Literal[
    "authorised",
    "captured",
    "declined",
    "expired",
    "cancelled",
    "refund_succeeded",
    "refund_failed",
    "inquiry_opened",
    "inquiry_closed",
    "dispute_opened",
    "dispute_under_review",
    "dispute_won",
    "dispute_lost",
    "dispute_accepted",
    "dispute_funds_taken",
    "dispute_funds_returned",
]
type DisputeStatus = Literal[
    "inquiry", "needs_response", "under_review", "won", "lost", "accepted", "closed"
]
type DisputeOutcome = Literal["opened", "debited", "won", "lost", "closed"]
# When the money goes, beside the notice of a dispute.
type Debit = Literal["with_notice", "first", "later"]
type RefundAnswering = Literal["at_once", "pending"]
type RefundStatus = Literal["pending", "succeeded", "failed"]
type RefundOutcome = Literal["succeeded", "failed"]
type Operation = Literal[
    "create",
    "capture",
    "cancel",
    "refund",
    "evidence",
    "accept",
    "get",
    "settlements",
]
type Fault = Literal[
    "fail_500",
    "fail_500_after_work",
    "timeout_after_work",
    "decline",  # of a create
    "balance_short",  # of a refund: more than the PSP holds for us
]
type Outcome = Literal["paid", "declined", "expired"]
type PushHow = Literal["once", "twice", "bad_signature"]
type Push = Literal["not_subscribed", "delivered", "failed"]
type Reconciliation = Literal["in_progress", "completed"]

# What a cut can be scripted to get wrong, each once, in its first batch:
# a line for a payment nobody made, a gross that is not what was captured,
# a payment settled again under a new line id, a line of a type no client
# books (an adjustment), a net that is not what the lines add up to, and
# part of the net held back for the next batch (Adyen's balance transfer).
type CutFault = Literal[
    "unknown_reference",
    "gross_differs",
    "settled_again",
    "unknown_type",
    "net_differs",
    "balance_transfer",
]
CUT_FAULTS: tuple[CutFault, ...] = (
    "unknown_reference",
    "gross_differs",
    "settled_again",
    "unknown_type",
    "net_differs",
    "balance_transfer",
)
SETTLEMENT_PAGE_SIZE = 2
# How long after a cut a payout's lines become listable (`api` mode), as
# Stripe's `reconciliation_status` goes from `in_progress` to `completed`.
RECONCILIATION_DELAY = timedelta(minutes=10)
# Refunds can take more than the payments bring in: then nothing is paid out yet.
# More than every cut fault together takes off.
SMALLEST_PAYOUT_MINOR = 1000
# What a `balance_transfer` fault holds back for the next batch.
HELD_BACK_MINOR = 300
CSV_HEADER = (
    "record",
    "batch",
    "id",
    "type",
    "payment_id",
    "reference",
    "currency",
    "gross_minor",
    "fee_minor",
    "net_minor",
    "date",
    "refund_id",
    "dispute_id",
)
FAULTS: tuple[Fault, ...] = (
    "fail_500",
    "fail_500_after_work",
    "timeout_after_work",
    "decline",
    "balance_short",
)
BALANCE_SHORT = "insufficient_balance"
BANK_REFUSED = "refused_by_the_buyers_bank"
SIGNATURE_HEADER = "Psp-Signature"
QR_LIFETIME = timedelta(minutes=15)
# How long an inquiry or a dispute can be answered, as at Xendit.
ANSWER_PERIOD = timedelta(days=7)
# Taken with the money, the first time a dispute takes it, and kept on a win.
DISPUTE_FEE_MINOR = 1500


class SetupBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    capture: Capture
    keyed: bool
    webhook_url: str | None = None
    webhook_secret: str | None = None
    webhook_payload: Literal["full", "thin"] | None = None
    refunds: RefundAnswering = "at_once"
    partial_refunds: bool = True


class PaymentBody(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    reference: str
    amount_minor: int
    currency: str
    method: Literal["card", "qr"]
    return_url: str


class CaptureBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    amount_minor: int


class ReleaseBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    outcome: Outcome
    push: PushHow = "once"


class RefundBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    payment_id: str
    reference: str
    amount_minor: Annotated[int, msgspec.Meta(gt=0)]


class DashboardRefundBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    amount_minor: Annotated[int, msgspec.Meta(gt=0)]


class RefundReleaseBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    outcome: RefundOutcome
    push: PushHow = "once"


class DisputeBody(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    amount_minor: Annotated[int, msgspec.Meta(gt=0)]
    reason: Literal[
        "product_not_received",
        "product_unacceptable",
        "fraudulent",
        "unrecognized",
        "duplicate",
        "general",
    ]
    stage: Literal["inquiry", "dispute"] = "dispute"
    debit: Debit = "with_notice"  # of a dispute; an inquiry takes no money
    push: PushHow = "once"


class DisputeReleaseBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    outcome: DisputeOutcome
    debit: Debit = "with_notice"  # where the outcome is `opened`
    push: PushHow = "once"


class EvidenceBody(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    explanation: Annotated[str, msgspec.Meta(min_length=1)]
    invoice_number: str | None
    carrier_name: str | None
    tracking_number: str | None
    delivered_at: AwareDatetime | None
    delivery_address: str | None


class RedeliverBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    all: bool = False


class CutBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    faults: list[CutFault] = []
    # What the bank gets wrong with the first batch's credit
    # (mor.dev_vendors.bank).
    bank_faults: list[BankFault] = []


class FaultBody(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    account: str
    operation: Operation
    fault: Fault


class Action(msgspec.Struct, frozen=True, kw_only=True):
    kind: Literal["redirect", "qr"]
    url: str  # the hosted page; a QR holds the same link
    expires_at: datetime | None
    # A card payment's: what `FakePsp.mount` takes to show the card form.
    fields_secret: str | None


class Payment(msgspec.Struct, frozen=True, kw_only=True):
    id: str
    reference: str
    amount_minor: int
    currency: str
    method: str
    status: Status
    action: Action | None


class Refund(msgspec.Struct, frozen=True, kw_only=True):
    id: str
    payment_id: str
    reference: str
    amount_minor: int
    currency: str
    status: RefundStatus
    failure: str | None


class Dispute(msgspec.Struct, frozen=True, kw_only=True):
    id: str
    payment_id: str
    reference: str  # the payment's
    amount_minor: int
    currency: str
    status: DisputeStatus
    reason: str
    respond_by: datetime
    evidence_submitted: bool


class Event(msgspec.Struct, frozen=True, kw_only=True, omit_defaults=True):
    id: str
    payment_id: str
    reference: str  # the refund's own on a refund's news
    kind: EventKind
    amount_minor: int
    currency: str
    occurred_at: datetime
    refund_id: str | None = None
    failure: str | None = None
    dispute_id: str | None = None
    reason: str | None = None
    respond_by: datetime | None = None


class FullWebhook(msgspec.Struct, frozen=True):
    events: list[Event]


class ThinWebhook(msgspec.Struct, frozen=True, kw_only=True, omit_defaults=True):
    """Only "this payment (or refund, or dispute) has news", with the id of the event
    behind it, so two notices are never the same bytes while a resend of one
    is."""

    id: str
    payment_id: str
    reference: str
    refund_id: str | None = None
    dispute_id: str | None = None


class PaymentAnswer(msgspec.Struct, frozen=True):
    payment: Payment


class PaymentsAnswer(msgspec.Struct, frozen=True):
    payments: list[Payment]


class PollAnswer(msgspec.Struct, frozen=True):
    payment: Payment
    events: list[Event]


class RefundAnswer(msgspec.Struct, frozen=True):
    refund: Refund


class RefundsAnswer(msgspec.Struct, frozen=True):
    refunds: list[Refund]


class RefundPollAnswer(msgspec.Struct, frozen=True):
    refund: Refund
    events: list[Event]


class DisputeAnswer(msgspec.Struct, frozen=True):
    dispute: Dispute


class DisputesAnswer(msgspec.Struct, frozen=True):
    disputes: list[str]


class DisputePollAnswer(msgspec.Struct, frozen=True):
    dispute: Dispute
    events: list[Event]


class RedeliverAnswer(msgspec.Struct, frozen=True):
    redelivered: int


class CutAnswer(msgspec.Struct, frozen=True):
    batches: list[str]


class FilesAnswer(msgspec.Struct, frozen=True):
    files: list[str]


class PayoutsAnswer(msgspec.Struct, frozen=True):
    payouts: list[str]


class PayoutAnswer(msgspec.Struct, frozen=True, kw_only=True):
    id: str
    amount_minor: int
    currency: str
    arrival_date: datetime
    reconciliation_status: Reconciliation


class PayoutLine(msgspec.Struct, frozen=True, kw_only=True):
    id: str
    type: str
    payment_id: str
    reference: str
    currency: str
    gross_minor: int
    fee_minor: int
    created: datetime
    refund_id: str | None
    dispute_id: str | None


class PayoutLinesAnswer(msgspec.Struct, frozen=True):
    data: list[PayoutLine]
    has_more: bool


class ErrorAnswer(msgspec.Struct, frozen=True, omit_defaults=True):
    """A refusal, with the payment it is about where the payment decided it."""

    error: str
    payment: Payment | None = None


def sign(secret: str, payload: bytes) -> str:
    """HMAC-SHA256 over the raw body, hex."""
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def _error(status: int, code: str, psp_payment: Payment | None = None) -> Response:
    return json_answer(ErrorAnswer(code, psp_payment), status)


async def _new_id(conn: FakeConnection, prefix: str) -> str:
    """The fake's next id (`pay_000000000042`): from a sequence, never at
    random, so ids sort in the order they were made and a fuzzer's replay
    meets the same order."""
    number = await one_value(conn, "SELECT nextval('fake_id')", {}, int)
    return f"{prefix}_{number:012d}"


async def _take_fault(
    conn: FakeConnection, account: str, operation: Operation
) -> Fault | None:
    taken = await maybe_value(
        conn,
        """
        DELETE FROM psp_fake_fault_next
        WHERE seq = (
          SELECT min(seq) FROM psp_fake_fault_next
          WHERE account = %(account)s AND operation = %(operation)s
        )
        RETURNING fault::text
        """,
        {"account": account, "operation": operation},
        str,
    )
    if taken is None:
        return None
    for fault in FAULTS:
        if taken == fault:
            return fault
    raise AssertionError(f"unknown fault {taken!r}")


@dataclass(frozen=True)
class _AccountRow:
    capture: str
    keyed: bool


@dataclass(frozen=True)
class _Account:
    capture: Capture
    keyed: bool


async def _account(conn: FakeConnection, name: str) -> _Account | None:
    async with conn.cursor(row_factory=class_row(_AccountRow)) as cur:
        await cur.execute(
            "SELECT capture::text AS capture, keyed "
            "FROM psp_fake_account WHERE name = %(account)s",
            {"account": name},
        )
        row = await cur.fetchone()
    if row is None:
        return None
    match row.capture:
        case "sale" | "authorise_capture":
            return _Account(capture=row.capture, keyed=row.keyed)
        case _:
            raise AssertionError(f"unknown capture {row.capture!r}")


PAYMENT_COLUMNS = (
    "id, reference, amount_minor, currency, method, status::text AS status, "
    "qr_expires_at"
)


@dataclass(frozen=True, kw_only=True)
class _PaymentRow:
    id: str
    reference: str
    amount_minor: int
    currency: str
    method: str
    status: str
    qr_expires_at: datetime | None


EVENT_COLUMNS = (
    "v.id, v.payment_id, coalesce(r.reference, p.reference) AS reference, "
    "v.kind::text AS kind, v.amount_minor, p.currency, v.occurred_at, "
    "v.refund_id, v.failure, v.dispute_id, d.reason, v.respond_by"
)
EVENT_TABLES = (
    "psp_fake_event v JOIN psp_fake_payment p ON p.id = v.payment_id "
    "LEFT JOIN psp_fake_refund r ON r.id = v.refund_id "
    "LEFT JOIN psp_fake_dispute d ON d.id = v.dispute_id"
)


@dataclass(frozen=True, kw_only=True)
class _EventRow:
    id: str
    payment_id: str
    reference: str
    kind: str
    amount_minor: int
    currency: str
    occurred_at: datetime
    refund_id: str | None
    failure: str | None
    dispute_id: str | None
    reason: str | None
    respond_by: datetime | None


def _payment(row: _PaymentRow, base: str) -> Payment:
    status = _status(row.status)
    action: Action | None = None
    if status == "requires_action":
        action = Action(
            kind="qr" if row.method == "qr" else "redirect",
            url=f"{base}/_fake/psp/pay/{row.id}",
            expires_at=row.qr_expires_at,
            fields_secret=None if row.method == "qr" else fields_secret(row.id),
        )
    return Payment(
        id=row.id,
        reference=row.reference,
        amount_minor=row.amount_minor,
        currency=row.currency,
        method=row.method,
        status=status,
        action=action,
    )


def _status(text: str) -> Status:
    match text:
        case (
            "requires_action"
            | "authorised"
            | "captured"
            | "declined"
            | "expired"
            | "cancelled"
        ):
            return text
        case _:
            raise AssertionError(f"unknown payment status {text!r}")


async def _read_payment(
    conn: FakeConnection, account: str, payment_id: str, base: str
) -> Payment | None:
    rows = await fetch_all(
        conn,
        f"""
        SELECT {PAYMENT_COLUMNS}
        FROM psp_fake_payment WHERE account = %(account)s AND id = %(payment_id)s
        """,
        {"account": account, "payment_id": payment_id},
        _PaymentRow,
    )
    row = rows[0] if rows else None
    return None if row is None else _payment(row, base)


async def _lock_payment(
    conn: FakeConnection, account: str, payment_id: str, base: str
) -> Payment | None:
    rows = await fetch_all(
        conn,
        f"""
        SELECT {PAYMENT_COLUMNS}
        FROM psp_fake_payment WHERE account = %(account)s AND id = %(payment_id)s
        FOR UPDATE
        """,
        {"account": account, "payment_id": payment_id},
        _PaymentRow,
    )
    row = rows[0] if rows else None
    return None if row is None else _payment(row, base)


async def _events(conn: FakeConnection, payment_id: str) -> list[Event]:
    """The payment's own news; a refund's and a dispute's are on those."""
    rows = await fetch_all(
        conn,
        f"""
        SELECT {EVENT_COLUMNS}
        FROM {EVENT_TABLES}
        WHERE v.payment_id = %(payment_id)s
          AND v.refund_id IS NULL AND v.dispute_id IS NULL
        ORDER BY v.seq
        """,
        {"payment_id": payment_id},
        _EventRow,
    )
    found: list[Event] = []
    for row in rows:
        found.append(_event(row))
    return found


def _event(row: _EventRow) -> Event:
    return Event(
        id=row.id,
        payment_id=row.payment_id,
        reference=row.reference,
        kind=_event_kind(row.kind),
        amount_minor=row.amount_minor,
        currency=row.currency,
        occurred_at=row.occurred_at,
        refund_id=row.refund_id,
        failure=row.failure,
        dispute_id=row.dispute_id,
        reason=row.reason,
        respond_by=row.respond_by,
    )


def _event_kind(text: str) -> EventKind:
    match text:
        case (
            "authorised"
            | "captured"
            | "declined"
            | "expired"
            | "cancelled"
            | "refund_succeeded"
            | "refund_failed"
            | "inquiry_opened"
            | "inquiry_closed"
            | "dispute_opened"
            | "dispute_under_review"
            | "dispute_won"
            | "dispute_lost"
            | "dispute_accepted"
            | "dispute_funds_taken"
            | "dispute_funds_returned"
        ):
            return text
        case _:
            raise AssertionError(f"unknown event kind {text!r}")


def fee_of(method: str, gross_minor: int) -> int:
    """The fake's own made-up price list, in its minor units: a card 2.9%
    plus 0.37 of a unit, a QR 0.7%. An IDR fee then has sub-rupiah parts,
    as a PSP counting IDR at 2 decimals would charge."""
    if method == "qr":
        return gross_minor * 7 // 1000
    return gross_minor * 29 // 1000 + 37


def refund_fee_of(method: str) -> int:
    """A card's refund costs 0.25 of a unit, a QR's nothing; the payment's own fee
    is kept either way."""
    return 0 if method == "qr" else 25


def payout_amount(currency: str, net_minor: int) -> int:
    """What the bank transfer carries: IDR in whole rupiah (half-even), so
    the payout differs from its lines by the PSP's rounding."""
    if currency != "IDR":
        return net_minor
    units, rest = divmod(net_minor, 100)
    if rest * 2 > 100 or (rest * 2 == 100 and units % 2 == 1):
        units += 1
    return units * 100


@dataclass(frozen=True, kw_only=True)
class _CutLine:
    type: str
    payment_id: str
    reference: str
    gross_minor: int
    fee_minor: int
    fault: CutFault | None
    settles: bool  # a payment, a refund's or a dispute's line, for the first time
    refund_id: str | None = None
    dispute_id: str | None = None
    # Of a dispute's line: the event that says the money moved.
    event_id: str | None = None


def fields_secret(payment_id: str) -> str:
    """Made from the payment's id, never at random: a fuzzer's replay meets
    the same answers. A real PSP's is a secret; the fake's guards
    nothing."""
    return f"{payment_id}_secret"


def _base(request: Request) -> str:
    return f"{request.url.scheme}://{request.url.netloc}"


@dataclass(frozen=True)
class _WebhookRow:
    webhook_url: str | None
    webhook_secret: str
    webhook_payload: str


@dataclass(frozen=True)
class _Webhook:
    url: str
    secret: str
    thin: bool


async def _webhook(conn: FakeConnection, account: str) -> _Webhook | None:
    async with conn.cursor(row_factory=class_row(_WebhookRow)) as cur:
        await cur.execute(
            """
            SELECT webhook_url, webhook_secret, webhook_payload::text AS webhook_payload
            FROM psp_fake_account WHERE name = %(account)s
            """,
            {"account": account},
        )
        row = await cur.fetchone()
    if row is None or row.webhook_url is None:
        return None
    return _Webhook(row.webhook_url, row.webhook_secret, row.webhook_payload == "thin")


async def _push(
    webhook: _Webhook, event: Event, how: PushHow, outgoing: httpx2.AsyncClient
) -> Push:
    if webhook.thin:
        payload = msgspec.json.encode(
            ThinWebhook(
                id=event.id,
                payment_id=event.payment_id,
                reference=event.reference,
                refund_id=event.refund_id,
                dispute_id=event.dispute_id,
            )
        )
    else:
        payload = msgspec.json.encode(FullWebhook([event]))
    signature = sign(webhook.secret, payload)
    if how == "bad_signature":
        signature = sign(webhook.secret + "-wrong", payload)
    delivered = True
    for _ in range(2 if how == "twice" else 1):
        try:
            response = await outgoing.post(
                webhook.url,
                content=payload,
                headers={
                    SIGNATURE_HEADER: signature,
                    "Content-Type": "application/json",
                },
            )
            if response.status_code != 200:
                delivered = False
        except httpx2.TransportError:
            delivered = False
    return "delivered" if delivered else "failed"


async def _record_event(
    conn: FakeConnection,
    account: str,
    psp_payment: Payment,
    kind: EventKind,
    clock: Callable[[], datetime],
) -> Event:
    """The news, in the transaction that made it. `_push_event` sends it once
    that is committed."""
    event = Event(
        id=await _new_id(conn, "evt"),
        payment_id=psp_payment.id,
        reference=psp_payment.reference,
        kind=kind,
        amount_minor=psp_payment.amount_minor,
        currency=psp_payment.currency,
        occurred_at=clock(),
    )
    await _store_event(conn, account, event)
    return event


async def _store_event(conn: FakeConnection, account: str, event: Event) -> None:
    webhook = await _webhook(conn, account)
    # `failed` until pushed, so a crash before the push leaves it to a
    # redelivery.
    await conn.execute(
        """
        INSERT INTO psp_fake_event
          (id, payment_id, kind, amount_minor, occurred_at, push, refund_id,
           failure, dispute_id, respond_by)
        VALUES (%(id)s, %(payment_id)s, %(kind)s, %(amount_minor)s,
                %(occurred_at)s, %(push)s, %(refund_id)s, %(failure)s,
                %(dispute_id)s, %(respond_by)s)
        """,
        {
            "id": event.id,
            "payment_id": event.payment_id,
            "kind": event.kind,
            "amount_minor": event.amount_minor,
            "occurred_at": event.occurred_at,
            "push": "not_subscribed" if webhook is None else "failed",
            "refund_id": event.refund_id,
            "failure": event.failure,
            "dispute_id": event.dispute_id,
            "respond_by": event.respond_by,
        },
    )


async def _push_event(
    conn: FakeConnection,
    account: str,
    event: Event,
    how: PushHow,
    outgoing: httpx2.AsyncClient,
) -> Push:
    """Sends a committed event, outside any transaction, so no lock is held
    while our app answers, and records how it went."""
    async with transaction(conn):
        webhook = await _webhook(conn, account)
    if webhook is None:
        return "not_subscribed"
    push = await _push(webhook, event, how, outgoing)
    async with transaction(conn):
        await conn.execute(
            "UPDATE psp_fake_event SET push = %(push)s WHERE id = %(event_id)s",
            {"push": push, "event_id": event.id},
        )
    return push


async def _set_status(
    conn: FakeConnection, psp_payment: Payment, status: Status, base: str
) -> Payment:
    rows = await fetch_all(
        conn,
        f"""
        UPDATE psp_fake_payment SET status = %(status)s WHERE id = %(payment_id)s
        RETURNING {PAYMENT_COLUMNS}
        """,
        {"status": status, "payment_id": psp_payment.id},
        _PaymentRow,
    )
    row = rows[0] if rows else None
    assert row is not None
    return _payment(row, base)


async def _charge(conn: FakeConnection, psp_payment: Payment) -> None:
    await conn.execute(
        """
        INSERT INTO psp_fake_charge (payment_id, reference, amount_minor, currency)
        VALUES (%(payment_id)s, %(reference)s, %(amount_minor)s, %(currency)s)
        """,
        {
            "payment_id": psp_payment.id,
            "reference": psp_payment.reference,
            "amount_minor": psp_payment.amount_minor,
            "currency": psp_payment.currency,
        },
    )


async def handle_setup(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    try:
        asked = msgspec.json.decode(await request.body(), type=SetupBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    async with await open_connection(database_url) as conn, transaction(conn):
        await conn.execute(
            """
            INSERT INTO psp_fake_account
              (name, capture, keyed, webhook_url, webhook_secret,
               webhook_payload, refunds, partial_refunds)
            VALUES (%(account)s, %(capture)s, %(keyed)s, %(webhook_url)s,
                    %(webhook_secret)s, %(webhook_payload)s, %(refunds)s,
                    %(partial_refunds)s)
            ON CONFLICT (name) DO UPDATE
            SET capture = excluded.capture, keyed = excluded.keyed,
                webhook_url = excluded.webhook_url,
                webhook_secret = excluded.webhook_secret,
                webhook_payload = excluded.webhook_payload,
                refunds = excluded.refunds,
                partial_refunds = excluded.partial_refunds
            """,
            {
                "account": request.path_params["account"],
                "capture": asked.capture,
                "keyed": asked.keyed,
                "webhook_url": asked.webhook_url,
                "webhook_secret": asked.webhook_secret,
                "webhook_payload": asked.webhook_payload,
                "refunds": asked.refunds,
                "partial_refunds": asked.partial_refunds,
            },
        )
    return Response(status_code=204)


async def handle_create(
    request: Request,
    database_url: str,
    open_connection: Connect,
    clock: Callable[[], datetime],
    hang: Hang,
) -> Response:
    account = request.path_params["account"]
    try:
        asked = msgspec.json.decode(await request.body(), type=PaymentBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    key = request.headers.get("idempotency-key")
    base = _base(request)
    async with await open_connection(database_url) as conn, transaction(conn):
        known = await _account(conn, account)
        if known is None:
            return _error(404, "unknown_account")
        keyed = known.keyed
        fault = await _take_fault(conn, account, "create")
        if fault == "fail_500":
            return _error(500, "internal_error")
        declined = fault == "decline"
        expires = clock() + QR_LIFETIME if asked.method == "qr" else None
        # Insert first; on a keyed account a conflict on the key means
        # it was seen before, and the first payment is the answer.
        rows = await fetch_all(
            conn,
            f"""
            INSERT INTO psp_fake_payment
              (id, account, reference, idempotency_key, amount_minor,
               currency, method, status, return_url, qr_expires_at,
               created_at)
            VALUES (%(payment_id)s, %(account)s, %(reference)s, %(key)s,
                    %(amount_minor)s, %(currency)s, %(method)s, %(status)s,
                    %(return_url)s, %(expires)s, %(created_at)s)
            ON CONFLICT (account, idempotency_key) DO NOTHING
            RETURNING {PAYMENT_COLUMNS}
            """,
            {
                "payment_id": await _new_id(conn, "pay"),
                "account": account,
                "reference": asked.reference,
                "key": key if keyed else None,
                "amount_minor": asked.amount_minor,
                "currency": asked.currency,
                "method": asked.method,
                "status": "declined" if declined else "requires_action",
                "return_url": asked.return_url,
                "expires": expires,
                "created_at": clock(),
            },
            _PaymentRow,
        )
        row = rows[0] if rows else None
        status = 201
        if row is None:
            rows = await fetch_all(
                conn,
                f"""
                SELECT {PAYMENT_COLUMNS}
                FROM psp_fake_payment
                WHERE account = %(account)s AND idempotency_key = %(key)s
                """,
                {"account": account, "key": key},
                _PaymentRow,
            )
            row = rows[0] if rows else None
            status = 200
        assert row is not None
        psp_payment = _payment(row, base)
    if fault == "fail_500_after_work":
        return _error(500, "internal_error")
    if fault == "timeout_after_work":
        await hang()
    if psp_payment.status == "declined":
        return _error(402, "declined", psp_payment)
    return json_answer(PaymentAnswer(psp_payment), status)


async def handle_find(
    request: Request, database_url: str, open_connection: Connect, hang: Hang
) -> Response:
    reference = request.query_params.get("reference")
    if reference is None:
        return _error(400, "reference_required")
    base = _base(request)
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            fault = await _take_fault(conn, request.path_params["account"], "get")
        if fault in ("fail_500", "fail_500_after_work"):
            return _error(500, "internal_error")
        rows = await fetch_all(
            conn,
            f"""
            SELECT {PAYMENT_COLUMNS}
            FROM psp_fake_payment
            WHERE account = %(account)s AND reference = %(reference)s
            ORDER BY created_at, id
            """,
            {"account": request.path_params["account"], "reference": reference},
            _PaymentRow,
        )
    if fault == "timeout_after_work":
        await hang()
    payments: list[Payment] = []
    for row in rows:
        payments.append(_payment(row, base))
    return json_answer(PaymentsAnswer(payments))


async def handle_get(
    request: Request, database_url: str, open_connection: Connect, hang: Hang
) -> Response:
    account = request.path_params["account"]
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            fault = await _take_fault(conn, account, "get")
        if fault in ("fail_500", "fail_500_after_work"):
            return _error(500, "internal_error")
        psp_payment = await _read_payment(
            conn, account, request.path_params["payment_id"], _base(request)
        )
        if psp_payment is None:
            return _error(404, "unknown_payment")
        events = await _events(conn, psp_payment.id)
    if fault == "timeout_after_work":
        await hang()
    return json_answer(PollAnswer(psp_payment, events))


async def handle_capture(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
    clock: Callable[[], datetime],
    hang: Hang,
) -> Response:
    account = request.path_params["account"]
    try:
        asked = msgspec.json.decode(await request.body(), type=CaptureBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    key = request.headers.get("idempotency-key")
    base = _base(request)
    async with await open_connection(database_url) as conn:
        event: Event | None = None
        async with transaction(conn):
            known = await _account(conn, account)
            if known is None:
                return _error(404, "unknown_account")
            keyed = known.keyed
            fault = await _take_fault(conn, account, "capture")
            if fault == "fail_500":
                return _error(500, "internal_error")
            psp_payment = await _lock_payment(
                conn, account, request.path_params["payment_id"], base
            )
            if psp_payment is None:
                return _error(404, "unknown_payment")
            replay = False
            if keyed and key is not None:
                replay = not await has_row(
                    conn,
                    """
                    INSERT INTO psp_fake_capture_key
                      (account, idempotency_key, payment_id)
                    VALUES (%(account)s, %(key)s, %(payment)s)
                    ON CONFLICT DO NOTHING RETURNING 1
                    """,
                    {"account": account, "key": key, "payment": psp_payment.id},
                )
            if replay:
                pass  # the first answer stands: the payment as it is now
            elif psp_payment.status != "authorised" or asked.amount_minor != (
                psp_payment.amount_minor
            ):
                return _error(409, "not_capturable", psp_payment)
            else:
                psp_payment = await _set_status(conn, psp_payment, "captured", base)
                await _charge(conn, psp_payment)
                event = await _record_event(
                    conn, account, psp_payment, "captured", clock
                )
        if event is not None:
            await _push_event(conn, account, event, "once", outgoing)
    if fault == "fail_500_after_work":
        return _error(500, "internal_error")
    if fault == "timeout_after_work":
        await hang()
    return json_answer(PaymentAnswer(psp_payment))


async def handle_cancel(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
    clock: Callable[[], datetime],
    hang: Hang,
) -> Response:
    account = request.path_params["account"]
    base = _base(request)
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            fault = await _take_fault(conn, account, "cancel")
            if fault == "fail_500":
                return _error(500, "internal_error")
            psp_payment = await _lock_payment(
                conn, account, request.path_params["payment_id"], base
            )
            if psp_payment is None:
                return _error(404, "unknown_payment")
            if psp_payment.status not in ("requires_action", "authorised"):
                return _error(409, "already_final", psp_payment)
            psp_payment = await _set_status(conn, psp_payment, "cancelled", base)
            event = await _record_event(conn, account, psp_payment, "cancelled", clock)
        await _push_event(conn, account, event, "once", outgoing)
    if fault == "fail_500_after_work":
        return _error(500, "internal_error")
    if fault == "timeout_after_work":
        await hang()
    return json_answer(PaymentAnswer(psp_payment))


async def _release(
    conn: FakeConnection,
    account: str,
    psp_payment: Payment,
    outcome: Outcome,
    base: str,
    clock: Callable[[], datetime],
) -> Event | None:
    """The buyer's (or the phone's) answer, once, while it is wanted: its
    event, for the caller to push once this is committed."""
    if psp_payment.status != "requires_action":
        return None
    known = await _account(conn, account)
    assert known is not None
    capture_mode = known.capture
    match outcome:
        case "paid":
            if capture_mode == "sale":
                psp_payment = await _set_status(conn, psp_payment, "captured", base)
                await _charge(conn, psp_payment)
                return await _record_event(
                    conn, account, psp_payment, "captured", clock
                )
            psp_payment = await _set_status(conn, psp_payment, "authorised", base)
            return await _record_event(conn, account, psp_payment, "authorised", clock)
        case "declined":
            psp_payment = await _set_status(conn, psp_payment, "declined", base)
            return await _record_event(conn, account, psp_payment, "declined", clock)
        case "expired":
            psp_payment = await _set_status(conn, psp_payment, "expired", base)
            return await _record_event(conn, account, psp_payment, "expired", clock)


async def handle_release(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
    clock: Callable[[], datetime],
) -> Response:
    account = request.path_params["account"]
    raw = await request.body()
    try:
        asked = msgspec.json.decode(raw, type=ReleaseBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    base = _base(request)
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            psp_payment = await _lock_payment(
                conn, account, request.path_params["payment_id"], base
            )
            if psp_payment is None:
                return _error(404, "unknown_payment")
            event = await _release(
                conn, account, psp_payment, asked.outcome, base, clock
            )
        if event is None:
            return _error(409, "not_waiting", psp_payment)
        await _push_event(conn, account, event, asked.push, outgoing)
    return json_answer(event)


REFUND_COLUMNS = (
    "r.id, r.payment_id, r.reference, r.amount_minor, p.currency, "
    "r.status::text AS status, r.failure"
)


@dataclass(frozen=True, kw_only=True)
class _RefundRow:
    id: str
    payment_id: str
    reference: str
    amount_minor: int
    currency: str
    status: str
    failure: str | None


def _refund(row: _RefundRow) -> Refund:
    return Refund(
        id=row.id,
        payment_id=row.payment_id,
        reference=row.reference,
        amount_minor=row.amount_minor,
        currency=row.currency,
        status=_refund_status(row.status),
        failure=row.failure,
    )


def _refund_status(text: str) -> RefundStatus:
    match text:
        case "pending" | "succeeded" | "failed":
            return text
        case _:
            raise AssertionError(f"unknown refund status {text!r}")


async def _read_refund(
    conn: FakeConnection, account: str, refund_id: str
) -> Refund | None:
    row = await fetch_one(
        conn,
        f"""
        SELECT {REFUND_COLUMNS}
        FROM psp_fake_refund r JOIN psp_fake_payment p ON p.id = r.payment_id
        WHERE r.account = %(account)s AND r.id = %(refund_id)s
        """,
        {"account": account, "refund_id": refund_id},
        _RefundRow,
    )
    return None if row is None else _refund(row)


async def _record_refund_event(
    conn: FakeConnection, account: str, refund: Refund, clock: Callable[[], datetime]
) -> Event | None:
    """How the refund stands now, as news for `_push_event`; None while it
    waits, which only the answer says."""
    match refund.status:
        case "pending":
            return None
        case "succeeded":
            kind: EventKind = "refund_succeeded"
        case "failed":
            kind = "refund_failed"
    event = Event(
        id=await _new_id(conn, "evt"),
        payment_id=refund.payment_id,
        reference=refund.reference,
        kind=kind,
        amount_minor=refund.amount_minor,
        currency=refund.currency,
        occurred_at=clock(),
        refund_id=refund.id,
        failure=refund.failure,
    )
    await _store_event(conn, account, event)
    return event


@dataclass(frozen=True)
class _RefundRules:
    refunds: str
    partial_refunds: bool


type RefundError = Literal[
    "not_captured", "amount_too_large", "partial_not_supported", "disputed"
]


async def _refund_error(
    conn: FakeConnection,
    rules: _RefundRules,
    psp_payment: Payment,
    amount_minor: int,
) -> RefundError | None:
    """Why the PSP makes no refund of a payment the caller locked. What
    failed counts for nothing: that money is back. What a dispute took for good
    is as gone as a refund."""
    if psp_payment.status != "captured":
        return "not_captured"
    if await has_row(
        conn,
        "SELECT 1 FROM psp_fake_dispute WHERE payment_id = %(payment_id)s"
        " AND status IN ('needs_response', 'under_review')",
        {"payment_id": psp_payment.id},
    ):
        return "disputed"
    lost = await one_value(
        conn,
        """
        SELECT coalesce(sum(amount_minor), 0)::bigint FROM psp_fake_dispute
        WHERE payment_id = %(payment_id)s AND status IN ('lost', 'accepted')
        """,
        {"payment_id": psp_payment.id},
        int,
    )
    given_back = await one_value(
        conn,
        """
        SELECT coalesce(sum(amount_minor), 0)::bigint FROM psp_fake_refund
        WHERE payment_id = %(payment_id)s AND status <> 'failed'
        """,
        {"payment_id": psp_payment.id},
        int,
    )
    if given_back + lost + amount_minor > psp_payment.amount_minor:
        return "amount_too_large"
    if not rules.partial_refunds and amount_minor != psp_payment.amount_minor:
        return "partial_not_supported"
    return None


async def _insert_refund(
    conn: FakeConnection,
    account: str,
    psp_payment: Payment,
    refund_id: str,
    reference: str,
    key: str | None,
    amount_minor: int,
    status: RefundStatus,
    failure: str | None,
    clock: Callable[[], datetime],
) -> Refund:
    await conn.execute(
        """
        INSERT INTO psp_fake_refund
          (id, account, payment_id, reference, idempotency_key, amount_minor,
           status, failure, created_at)
        VALUES (%(id)s, %(account)s, %(payment_id)s, %(reference)s, %(key)s,
                %(amount_minor)s, %(status)s, %(failure)s, %(created_at)s)
        """,
        {
            "id": refund_id,
            "account": account,
            "payment_id": psp_payment.id,
            "reference": reference,
            "key": key,
            "amount_minor": amount_minor,
            "status": status,
            "failure": failure,
            "created_at": clock(),
        },
    )
    return Refund(
        id=refund_id,
        payment_id=psp_payment.id,
        reference=reference,
        amount_minor=amount_minor,
        currency=psp_payment.currency,
        status=status,
        failure=failure,
    )


async def _refund_rules(conn: FakeConnection, account: str) -> _RefundRules:
    return await one_row(
        conn,
        "SELECT refunds::text AS refunds, partial_refunds FROM psp_fake_account"
        " WHERE name = %(account)s",
        {"account": account},
        _RefundRules,
    )


async def handle_refund(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
    clock: Callable[[], datetime],
    hang: Hang,
) -> Response:
    account = request.path_params["account"]
    try:
        asked = msgspec.json.decode(await request.body(), type=RefundBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    key = request.headers.get("idempotency-key")
    async with await open_connection(database_url) as conn:
        event: Event | None = None
        async with transaction(conn):
            known = await _account(conn, account)
            if known is None:
                return _error(404, "unknown_account")
            kept_key = key if known.keyed else None
            fault = await _take_fault(conn, account, "refund")
            if fault == "fail_500":
                return _error(500, "internal_error")
            # The payment's lock lets one refund of it in at a time: two sent
            # at once with one key meet here, and the second finds the first.
            psp_payment = await _lock_payment(
                conn, account, asked.payment_id, _base(request)
            )
            if psp_payment is None:
                return _error(404, "unknown_payment")
            seen = await maybe_value(
                conn,
                "SELECT id FROM psp_fake_refund"
                " WHERE account = %(account)s AND idempotency_key = %(key)s",
                {"account": account, "key": kept_key},
                str,
            )
            if seen is None:
                rules = await _refund_rules(conn, account)
                refused = await _refund_error(
                    conn, rules, psp_payment, asked.amount_minor
                )
                if refused is not None:
                    return _error(409, refused)
                status: RefundStatus = "succeeded"
                failure: str | None = None
                if fault == "balance_short" and psp_payment.method == "qr":
                    status = "failed"
                    failure = BALANCE_SHORT
                elif fault == "balance_short" or rules.refunds == "pending":
                    status = "pending"
                refund = await _insert_refund(
                    conn,
                    account,
                    psp_payment,
                    await _new_id(conn, "rfd"),
                    asked.reference,
                    kept_key,
                    asked.amount_minor,
                    status,
                    failure,
                    clock,
                )
                event = await _record_refund_event(conn, account, refund, clock)
            else:
                # The refund the key made, as it stands now.
                replayed = await _read_refund(conn, account, seen)
                assert replayed is not None
                refund = replayed
        if event is not None:
            await _push_event(conn, account, event, "once", outgoing)
    if fault == "fail_500_after_work":
        return _error(500, "internal_error")
    if fault == "timeout_after_work":
        await hang()
    return json_answer(RefundAnswer(refund), 201 if seen is None else 200)


async def handle_dashboard_refund(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
    clock: Callable[[], datetime],
) -> Response:
    """The PSP names such a refund itself: its reference is its own id."""
    account = request.path_params["account"]
    try:
        asked = msgspec.json.decode(await request.body(), type=DashboardRefundBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            psp_payment = await _lock_payment(
                conn, account, request.path_params["payment_id"], _base(request)
            )
            if psp_payment is None:
                return _error(404, "unknown_payment")
            rules = await _refund_rules(conn, account)
            refused = await _refund_error(conn, rules, psp_payment, asked.amount_minor)
            if refused is not None:
                return _error(409, refused)
            refund_id = await _new_id(conn, "rfd")
            refund = await _insert_refund(
                conn,
                account,
                psp_payment,
                refund_id,
                refund_id,
                None,
                asked.amount_minor,
                "pending" if rules.refunds == "pending" else "succeeded",
                None,
                clock,
            )
            event = await _record_refund_event(conn, account, refund, clock)
        if event is not None:
            await _push_event(conn, account, event, "once", outgoing)
    return json_answer(RefundAnswer(refund), 201)


async def handle_find_refunds(
    request: Request, database_url: str, open_connection: Connect, hang: Hang
) -> Response:
    account = request.path_params["account"]
    reference = request.query_params.get("reference")
    if reference is None:
        return _error(400, "reference_required")
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            fault = await _take_fault(conn, account, "get")
        if fault in ("fail_500", "fail_500_after_work"):
            return _error(500, "internal_error")
        rows = await fetch_all(
            conn,
            f"""
            SELECT {REFUND_COLUMNS}
            FROM psp_fake_refund r JOIN psp_fake_payment p ON p.id = r.payment_id
            WHERE r.account = %(account)s AND r.reference = %(reference)s
            ORDER BY r.created_at, r.id
            """,
            {"account": account, "reference": reference},
            _RefundRow,
        )
    if fault == "timeout_after_work":
        await hang()
    found: list[Refund] = []
    for row in rows:
        found.append(_refund(row))
    return json_answer(RefundsAnswer(found))


async def handle_get_refund(
    request: Request, database_url: str, open_connection: Connect, hang: Hang
) -> Response:
    account = request.path_params["account"]
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            fault = await _take_fault(conn, account, "get")
        if fault in ("fail_500", "fail_500_after_work"):
            return _error(500, "internal_error")
        refund = await _read_refund(conn, account, request.path_params["refund_id"])
        if refund is None:
            return _error(404, "unknown_refund")
        rows = await fetch_all(
            conn,
            f"""
            SELECT {EVENT_COLUMNS}
            FROM {EVENT_TABLES}
            WHERE v.refund_id = %(refund_id)s ORDER BY v.seq
            """,
            {"refund_id": refund.id},
            _EventRow,
        )
    if fault == "timeout_after_work":
        await hang()
    events: list[Event] = []
    for row in rows:
        events.append(_event(row))
    return json_answer(RefundPollAnswer(refund, events))


async def handle_release_refund(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
    clock: Callable[[], datetime],
) -> Response:
    account = request.path_params["account"]
    refund_id = request.path_params["refund_id"]
    try:
        asked = msgspec.json.decode(await request.body(), type=RefundReleaseBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            unlocked = await _read_refund(conn, account, refund_id)
            if unlocked is None:
                return _error(404, "unknown_refund")
            # A failure gives room for another refund, so it takes the
            # payment's lock, as making one does.
            await _lock_payment(conn, account, unlocked.payment_id, _base(request))
            standing = await _read_refund(conn, account, refund_id)
            assert standing is not None
            ends = standing.status == "pending"
            comes_back = standing.status == "succeeded" and asked.outcome == "failed"
            if not ends and not comes_back:
                return _error(409, "not_waiting")
            await conn.execute(
                "UPDATE psp_fake_refund SET status = %(status)s, failure = %(failure)s"
                " WHERE id = %(refund_id)s",
                {
                    "status": asked.outcome,
                    "failure": BANK_REFUSED if asked.outcome == "failed" else None,
                    "refund_id": refund_id,
                },
            )
            refund = await _read_refund(conn, account, refund_id)
            assert refund is not None
            event = await _record_refund_event(conn, account, refund, clock)
            assert event is not None, "a released refund has ended"
        await _push_event(conn, account, event, asked.push, outgoing)
    return json_answer(event)


DISPUTE_COLUMNS = (
    "d.id, d.payment_id, p.reference, d.amount_minor, p.currency, "
    "d.status::text AS status, d.reason, d.respond_by, d.evidence_submitted, "
    "d.holds_funds"
)


@dataclass(frozen=True, kw_only=True)
class _DisputeRow:
    id: str
    payment_id: str
    reference: str
    amount_minor: int
    currency: str
    status: str
    reason: str
    respond_by: datetime
    evidence_submitted: bool
    holds_funds: bool


def _dispute_status(text: str) -> DisputeStatus:
    match text:
        case (
            "inquiry"
            | "needs_response"
            | "under_review"
            | "won"
            | "lost"
            | "accepted"
            | "closed"
        ):
            return text
        case _:
            raise AssertionError(f"unknown dispute status {text!r}")


def _dispute(row: _DisputeRow) -> Dispute:
    return Dispute(
        id=row.id,
        payment_id=row.payment_id,
        reference=row.reference,
        amount_minor=row.amount_minor,
        currency=row.currency,
        status=_dispute_status(row.status),
        reason=row.reason,
        respond_by=row.respond_by,
        evidence_submitted=row.evidence_submitted,
    )


async def _read_dispute(
    conn: FakeConnection, account: str, dispute_id: str
) -> _DisputeRow | None:
    return await fetch_one(
        conn,
        f"""
        SELECT {DISPUTE_COLUMNS}
        FROM psp_fake_dispute d JOIN psp_fake_payment p ON p.id = d.payment_id
        WHERE d.account = %(account)s AND d.id = %(dispute_id)s
        """,
        {"account": account, "dispute_id": dispute_id},
        _DisputeRow,
    )


async def _lock_dispute(
    conn: FakeConnection, account: str, dispute_id: str, base: str
) -> _DisputeRow | None:
    """Under its payment's lock, which a refund of the payment takes too."""
    unlocked = await _read_dispute(conn, account, dispute_id)
    if unlocked is None:
        return None
    await _lock_payment(conn, account, unlocked.payment_id, base)
    return await _read_dispute(conn, account, dispute_id)


@dataclass(frozen=True)
class _DisputeMove:
    """Where a dispute goes, whether we are without its money then, and the news
    of it, in the order it is sent."""

    status: DisputeStatus
    holds_funds: bool
    news: tuple[EventKind, ...]


def _opening(debit: Debit) -> _DisputeMove:
    match debit:
        case "with_notice":
            return _DisputeMove(
                "needs_response", True, ("dispute_opened", "dispute_funds_taken")
            )
        case "first":
            return _DisputeMove(
                "needs_response", True, ("dispute_funds_taken", "dispute_opened")
            )
        case "later":
            return _DisputeMove("needs_response", False, ("dispute_opened",))


def _gone(
    status: Literal["lost", "accepted"], news: EventKind, holds_funds: bool
) -> _DisputeMove:
    """A dispute that ends against us takes its money now, if it had not."""
    if holds_funds:
        return _DisputeMove(status, True, (news,))
    return _DisputeMove(status, True, (news, "dispute_funds_taken"))


def _dispute_move(
    standing: _DisputeRow, outcome: DisputeOutcome, debit: Debit
) -> _DisputeMove | None:
    """What the buyer's bank does, or None where it cannot."""
    status = _dispute_status(standing.status)
    being_decided = status in ("needs_response", "under_review")
    match outcome:
        case "opened":
            return _opening(debit) if status == "inquiry" else None
        case "closed":
            if status != "inquiry":
                return None
            return _DisputeMove("closed", False, ("inquiry_closed",))
        case "debited":
            if not being_decided or standing.holds_funds:
                return None
            return _DisputeMove(status, True, ("dispute_funds_taken",))
        case "won":
            if not being_decided and status != "lost":
                return None
            if standing.holds_funds:
                return _DisputeMove(
                    "won", False, ("dispute_won", "dispute_funds_returned")
                )
            return _DisputeMove("won", False, ("dispute_won",))
        case "lost":
            if not being_decided and status != "won":
                return None
            return _gone("lost", "dispute_lost", standing.holds_funds)


async def _record_dispute_events(
    conn: FakeConnection,
    account: str,
    dispute: Dispute,
    kinds: tuple[EventKind, ...],
    clock: Callable[[], datetime],
) -> list[Event]:
    """News for `_push_event`, in this order."""
    events: list[Event] = []
    for kind in kinds:
        event = Event(
            id=await _new_id(conn, "evt"),
            payment_id=dispute.payment_id,
            reference=dispute.reference,
            kind=kind,
            amount_minor=dispute.amount_minor,
            currency=dispute.currency,
            occurred_at=clock(),
            dispute_id=dispute.id,
            reason=dispute.reason,
            respond_by=dispute.respond_by,
        )
        await _store_event(conn, account, event)
        events.append(event)
    return events


async def _move_dispute(
    conn: FakeConnection,
    account: str,
    standing: _DisputeRow,
    move: _DisputeMove,
    clock: Callable[[], datetime],
) -> list[Event]:
    """An inquiry that becomes a dispute can be answered anew."""
    anew = standing.status == "inquiry" and move.status == "needs_response"
    await conn.execute(
        """
        UPDATE psp_fake_dispute
        SET status = %(status)s, holds_funds = %(holds_funds)s,
            respond_by = %(respond_by)s, evidence_submitted = %(evidence_submitted)s
        WHERE id = %(dispute_id)s
        """,
        {
            "status": move.status,
            "holds_funds": move.holds_funds,
            "respond_by": clock() + ANSWER_PERIOD if anew else standing.respond_by,
            "evidence_submitted": standing.evidence_submitted and not anew,
            "dispute_id": standing.id,
        },
    )
    moved = await _read_dispute(conn, account, standing.id)
    assert moved is not None
    return await _record_dispute_events(
        conn, account, _dispute(moved), move.news, clock
    )


async def _room_to_dispute(
    conn: FakeConnection, psp_payment: Payment, amount_minor: int
) -> bool:
    """Disputes together ask for no more than the payment, whatever was refunded:
    a buyer can get money back both ways."""
    disputed = await one_value(
        conn,
        """
        SELECT coalesce(sum(amount_minor), 0)::bigint FROM psp_fake_dispute
        WHERE payment_id = %(payment_id)s AND status NOT IN ('won', 'closed')
        """,
        {"payment_id": psp_payment.id},
        int,
    )
    return disputed + amount_minor <= psp_payment.amount_minor


async def handle_open_dispute(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
    clock: Callable[[], datetime],
) -> Response:
    account = request.path_params["account"]
    try:
        asked = msgspec.json.decode(await request.body(), type=DisputeBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    match asked.stage:
        case "inquiry":
            move = _DisputeMove("inquiry", False, ("inquiry_opened",))
        case "dispute":
            move = _opening(asked.debit)
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            # One opening at a time, so ids are committed in their order and a
            # reader of the list misses none; before the payment, as a cut does.
            await conn.execute(
                "SELECT 1 FROM psp_fake_account WHERE name = %(account)s"
                " FOR NO KEY UPDATE",
                {"account": account},
            )
            psp_payment = await _lock_payment(
                conn, account, request.path_params["payment_id"], _base(request)
            )
            if psp_payment is None:
                return _error(404, "unknown_payment")
            if psp_payment.status != "captured":
                return _error(409, "not_captured")
            if not await _room_to_dispute(conn, psp_payment, asked.amount_minor):
                return _error(409, "amount_too_large")
            dispute = Dispute(
                id=await _new_id(conn, "dsp"),
                payment_id=psp_payment.id,
                reference=psp_payment.reference,
                amount_minor=asked.amount_minor,
                currency=psp_payment.currency,
                status=move.status,
                reason=asked.reason,
                respond_by=clock() + ANSWER_PERIOD,
                evidence_submitted=False,
            )
            await conn.execute(
                """
                INSERT INTO psp_fake_dispute
                  (id, account, payment_id, amount_minor, reason, status,
                   holds_funds, evidence_submitted, respond_by, created_at)
                VALUES (%(id)s, %(account)s, %(payment_id)s, %(amount_minor)s,
                        %(reason)s, %(status)s, %(holds_funds)s, false,
                        %(respond_by)s, %(created_at)s)
                """,
                {
                    "id": dispute.id,
                    "account": account,
                    "payment_id": dispute.payment_id,
                    "amount_minor": dispute.amount_minor,
                    "reason": dispute.reason,
                    "status": dispute.status,
                    "holds_funds": move.holds_funds,
                    "respond_by": dispute.respond_by,
                    "created_at": clock(),
                },
            )
            events = await _record_dispute_events(
                conn, account, dispute, move.news, clock
            )
        for event in events:
            await _push_event(conn, account, event, asked.push, outgoing)
    return json_answer(DisputeAnswer(dispute), 201)


async def handle_release_dispute(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
    clock: Callable[[], datetime],
) -> Response:
    account = request.path_params["account"]
    dispute_id = request.path_params["dispute_id"]
    base = _base(request)
    try:
        asked = msgspec.json.decode(await request.body(), type=DisputeReleaseBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            standing = await _lock_dispute(conn, account, dispute_id, base)
            if standing is None:
                return _error(404, "unknown_dispute")
            move = _dispute_move(standing, asked.outcome, asked.debit)
            if move is None:
                return _error(409, "not_waiting")
            if standing.status == "won":
                # While it was won, another dispute may have taken its place.
                psp_payment = await _read_payment(
                    conn, account, standing.payment_id, base
                )
                assert psp_payment is not None
                if not await _room_to_dispute(conn, psp_payment, standing.amount_minor):
                    return _error(409, "amount_too_large")
            events = await _move_dispute(conn, account, standing, move, clock)
            moved = await _read_dispute(conn, account, dispute_id)
            assert moved is not None
        for event in events:
            await _push_event(conn, account, event, asked.push, outgoing)
    return json_answer(DisputeAnswer(_dispute(moved)))


async def handle_list_disputes(
    request: Request, database_url: str, open_connection: Connect, hang: Hang
) -> Response:
    account = request.path_params["account"]
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            fault = await _take_fault(conn, account, "get")
        if fault in ("fail_500", "fail_500_after_work"):
            return _error(500, "internal_error")
        rows = await fetch_all(
            conn,
            "SELECT id FROM psp_fake_dispute"
            " WHERE account = %(account)s AND id > %(after)s ORDER BY id",
            {"account": account, "after": request.query_params.get("after", "")},
            _DisputeIdRow,
        )
    if fault == "timeout_after_work":
        await hang()
    found: list[str] = []
    for row in rows:
        found.append(row.id)
    return json_answer(DisputesAnswer(found))


@dataclass(frozen=True)
class _DisputeIdRow:
    id: str


async def handle_get_dispute(
    request: Request, database_url: str, open_connection: Connect, hang: Hang
) -> Response:
    account = request.path_params["account"]
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            fault = await _take_fault(conn, account, "get")
        if fault in ("fail_500", "fail_500_after_work"):
            return _error(500, "internal_error")
        standing = await _read_dispute(conn, account, request.path_params["dispute_id"])
        if standing is None:
            return _error(404, "unknown_dispute")
        rows = await fetch_all(
            conn,
            f"""
            SELECT {EVENT_COLUMNS}
            FROM {EVENT_TABLES}
            WHERE v.dispute_id = %(dispute_id)s ORDER BY v.seq
            """,
            {"dispute_id": standing.id},
            _EventRow,
        )
    if fault == "timeout_after_work":
        await hang()
    events: list[Event] = []
    for row in rows:
        events.append(_event(row))
    return json_answer(DisputePollAnswer(_dispute(standing), events))


type DisputeAnswerError = Literal["not_open", "already_submitted", "past_deadline"]


def _evidence_error(standing: _DisputeRow, now: datetime) -> DisputeAnswerError | None:
    if standing.status not in ("inquiry", "needs_response", "under_review"):
        return "not_open"
    if standing.evidence_submitted:
        return "already_submitted"
    if now >= standing.respond_by:
        return "past_deadline"
    return None


def _accept_error(standing: _DisputeRow, now: datetime) -> DisputeAnswerError | None:
    """An inquiry has nothing to accept: it took no money."""
    if standing.status == "inquiry":
        return "not_open"
    return _evidence_error(standing, now)


async def _store_evidence(
    conn: FakeConnection, standing: _DisputeRow, evidence: EvidenceBody
) -> None:
    await conn.execute(
        """
        INSERT INTO psp_fake_dispute_evidence
          (dispute_id, of_inquiry, explanation, invoice_number, carrier_name,
           tracking_number, delivered_at, delivery_address)
        VALUES (%(dispute_id)s, %(of_inquiry)s, %(explanation)s,
                %(invoice_number)s, %(carrier_name)s, %(tracking_number)s,
                %(delivered_at)s, %(delivery_address)s)
        """,
        {
            "dispute_id": standing.id,
            "of_inquiry": standing.status == "inquiry",
            "explanation": evidence.explanation,
            "invoice_number": evidence.invoice_number,
            "carrier_name": evidence.carrier_name,
            "tracking_number": evidence.tracking_number,
            "delivered_at": evidence.delivered_at,
            "delivery_address": evidence.delivery_address,
        },
    )
    await conn.execute(
        "UPDATE psp_fake_dispute SET evidence_submitted = true"
        " WHERE id = %(dispute_id)s",
        {"dispute_id": standing.id},
    )


async def _answer_dispute(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
    clock: Callable[[], datetime],
    hang: Hang,
    evidence: EvidenceBody | None,
) -> Response:
    """Our answer to a dispute: evidence, or None to accept it."""
    account = request.path_params["account"]
    dispute_id = request.path_params["dispute_id"]
    key = request.headers.get("idempotency-key")
    async with await open_connection(database_url) as conn:
        events: list[Event] = []
        async with transaction(conn):
            known = await _account(conn, account)
            if known is None:
                return _error(404, "unknown_account")
            kept_key = key if known.keyed else None
            fault = await _take_fault(
                conn, account, "accept" if evidence is None else "evidence"
            )
            if fault == "fail_500":
                return _error(500, "internal_error")
            standing = await _lock_dispute(conn, account, dispute_id, _base(request))
            if standing is None:
                return _error(404, "unknown_dispute")
            seen = await has_row(
                conn,
                "SELECT 1 FROM psp_fake_dispute_key"
                " WHERE account = %(account)s AND idempotency_key = %(key)s",
                {"account": account, "key": kept_key},
            )
            if not seen:
                now = clock()
                move: _DisputeMove | None = None
                if evidence is None:
                    refused = _accept_error(standing, now)
                    if refused is not None:
                        return _error(409, refused)
                    move = _gone("accepted", "dispute_accepted", standing.holds_funds)
                else:
                    refused = _evidence_error(standing, now)
                    if refused is not None:
                        return _error(409, refused)
                    await _store_evidence(conn, standing, evidence)
                    standing = replace(standing, evidence_submitted=True)
                    if standing.status == "needs_response":
                        move = _DisputeMove(
                            "under_review",
                            standing.holds_funds,
                            ("dispute_under_review",),
                        )
                if move is not None:
                    events = await _move_dispute(conn, account, standing, move, clock)
                if kept_key is not None:
                    await conn.execute(
                        "INSERT INTO psp_fake_dispute_key"
                        " (account, idempotency_key, dispute_id)"
                        " VALUES (%(account)s, %(key)s, %(dispute_id)s)",
                        {"account": account, "key": kept_key, "dispute_id": dispute_id},
                    )
            # On a key seen before: the dispute as it stands now.
            answered = await _read_dispute(conn, account, dispute_id)
            assert answered is not None
        for event in events:
            await _push_event(conn, account, event, "once", outgoing)
    if fault == "fail_500_after_work":
        return _error(500, "internal_error")
    if fault == "timeout_after_work":
        await hang()
    return json_answer(DisputeAnswer(_dispute(answered)))


async def handle_evidence(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
    clock: Callable[[], datetime],
    hang: Hang,
) -> Response:
    try:
        evidence = msgspec.json.decode(await request.body(), type=EvidenceBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    return await _answer_dispute(
        request, database_url, open_connection, outgoing, clock, hang, evidence
    )


async def handle_redeliver(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
) -> Response:
    account = request.path_params["account"]
    raw = await request.body()
    try:
        asked = msgspec.json.decode(raw or b"{}", type=RedeliverBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    async with await open_connection(database_url) as conn:
        rows = await fetch_all(
            conn,
            f"""
            SELECT {EVENT_COLUMNS}
            FROM {EVENT_TABLES}
            WHERE p.account = %(account)s AND (%(all_events)s OR v.push = 'failed')
            ORDER BY v.seq DESC
            """,
            {"account": account, "all_events": asked.all},
            _EventRow,
        )
        delivered = 0
        # Newest first: an older event arrives after a newer one.
        for row in rows:
            event = _event(row)
            push = await _push_event(conn, account, event, "once", outgoing)
            if push == "delivered":
                delivered += 1
    return json_answer(RedeliverAnswer(delivered))


@dataclass(frozen=True, kw_only=True)
class _HostedPaymentRow:
    amount_minor: int
    currency: str
    method: str
    status: str


async def handle_hosted_page(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    payment_id = request.path_params["payment_id"]
    async with (
        await open_connection(database_url) as conn,
        conn.cursor(row_factory=class_row(_HostedPaymentRow)) as cur,
    ):
        await cur.execute(
            "SELECT amount_minor, currency, method, status::text AS status"
            " FROM psp_fake_payment WHERE id = %(payment_id)s",
            {"payment_id": payment_id},
        )
        hosted = await cur.fetchone()
    if hosted is None:
        return PlainTextResponse("No such payment.", status_code=404)
    amount = hosted.amount_minor
    currency = hosted.currency
    method = hosted.method
    status = hosted.status
    choices: Child = p({}, f"This payment is {status}.")
    if status == "requires_action":
        choices = form(
            {"method": "post"},
            button(
                {"type": "submit", "name": "outcome", "value": "paid"},
                "Approve" if method == "card" else "Pay from the app",
            ),
            " ",
            button(
                {"type": "submit", "name": "outcome", "value": "declined"}, "Decline"
            ),
            " ",
            button(
                {"type": "submit", "name": "outcome", "value": "expired"},
                "Let it expire",
            ),
        )
    page = html(
        {"lang": "en"},
        head(
            {},
            meta({"charset": "utf-8"}),
            meta(
                {"name": "viewport", "content": "width=device-width, initial-scale=1"}
            ),
            link({"rel": "icon", "href": "data:,"}),
            title({}, "Fake PSP"),
        ),
        body(
            {},
            h1({}, "Fake PSP"),
            p({}, f"Pay {amount} {currency} (minor units) by {method}."),
            choices,
        ),
    )
    return HTMLResponse(document(page).markup)


@dataclass(frozen=True)
class _HostedRow:
    account: str
    return_url: str


# Stripe's test card numbers, and what each does here.
CARD_APPROVES = "4242424242424242"
CARD_DECLINES = "4000000000000002"
CARD_ASKS_3DS = "4000000000003220"
FIELDS_SCRIPT = Path(__file__).resolve().parents[3] / "static/js/fake_psp_fields.js"


def _fake_page(page_title: str, *content: Child) -> HTMLResponse:
    page = html(
        {"lang": "en"},
        head(
            {},
            meta({"charset": "utf-8"}),
            meta(
                {"name": "viewport", "content": "width=device-width, initial-scale=1"}
            ),
            title({}, page_title),
        ),
        body({}, content),
    )
    return HTMLResponse(document(page).markup)


async def handle_fields_script() -> Response:
    """The PSP's script; built from ts/fake_psp_fields.ts by `npx tsc`."""
    return Response(FIELDS_SCRIPT.read_bytes(), media_type="text/javascript")


def _payment_of_secret(secret: str) -> str | None:
    payment_id = secret.removesuffix("_secret")
    if fields_secret(payment_id) != secret:
        return None
    return payment_id


async def handle_fields_form(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    """The card form in the PSP's frame. It posts to the PSP's top-level
    page: the merchant's page never sees the card."""
    payment_id = _payment_of_secret(request.path_params["secret"])
    if payment_id is None:
        return PlainTextResponse("No such payment.", status_code=404)
    async with await open_connection(database_url) as conn:
        card_payment = await has_row(
            conn,
            "SELECT 1 FROM psp_fake_payment WHERE id = %(payment)s AND method = 'card'",
            {"payment": payment_id},
        )
        if not card_payment:
            return PlainTextResponse("No such payment.", status_code=404)
    return _fake_page(
        "Card details",
        form(
            {"method": "post", "target": "_top"},
            p(
                {},
                label(
                    {},
                    "Card number ",
                    input_(
                        {
                            "type": "text",
                            "name": "number",
                            "inputmode": "numeric",
                            "autocomplete": "cc-number",
                            "required": True,
                        }
                    ),
                ),
            ),
            p(
                {},
                label(
                    {},
                    "Expiry (MM/YY) ",
                    input_(
                        {"type": "text", "name": "expiry", "autocomplete": "cc-exp"}
                    ),
                ),
            ),
            p(
                {},
                label(
                    {},
                    "CVC ",
                    input_({"type": "text", "name": "cvc", "autocomplete": "cc-csc"}),
                ),
            ),
            button({"type": "submit"}, "Pay"),
        ),
    )


async def handle_fields_answer(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
    clock: Callable[[], datetime],
) -> Response:
    """The card typed in the frame: approved or declined at once, or a 3-D
    Secure challenge first, whose answer the hosted page takes."""
    payment_id = _payment_of_secret(request.path_params["secret"])
    if payment_id is None:
        return PlainTextResponse("No such payment.", status_code=404)
    try:
        fields = dict(parse_qsl((await request.body()).decode("utf-8")))
    except UnicodeDecodeError:
        fields = {}
    number = "".join(fields.get("number", "").split())
    outcome: Outcome
    if number == CARD_APPROVES:
        outcome = "paid"
    elif number == CARD_DECLINES:
        outcome = "declined"
    elif number == CARD_ASKS_3DS:
        return _fake_page(
            "3-D Secure",
            h1({}, "Your bank checks it's you"),
            form(
                {"method": "post", "action": f"/_fake/psp/pay/{payment_id}"},
                button(
                    {"type": "submit", "name": "outcome", "value": "paid"},
                    "Complete authentication",
                ),
                " ",
                button(
                    {"type": "submit", "name": "outcome", "value": "declined"},
                    "Fail authentication",
                ),
            ),
        )
    else:
        return PlainTextResponse(
            "Use a test card: 4242 4242 4242 4242, 4000 0000 0000 0002 or"
            " 4000 0000 0000 3220.",
            status_code=400,
        )
    return await _answer(
        database_url,
        open_connection,
        payment_id,
        outcome,
        _base(request),
        outgoing,
        clock,
    )


async def handle_hosted_answer(
    request: Request,
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
    clock: Callable[[], datetime],
) -> Response:
    payment_id = request.path_params["payment_id"]
    try:
        fields = dict(parse_qsl((await request.body()).decode("utf-8")))
    except UnicodeDecodeError:
        fields = {}
    outcome: Outcome | None = None
    for candidate in ("paid", "declined", "expired"):
        if fields.get("outcome") == candidate:
            outcome = candidate
    if outcome is None:
        return PlainTextResponse("Pick an outcome.", status_code=400)
    return await _answer(
        database_url,
        open_connection,
        payment_id,
        outcome,
        _base(request),
        outgoing,
        clock,
    )


async def _answer(
    database_url: str,
    open_connection: Connect,
    payment_id: str,
    outcome: Outcome,
    base: str,
    outgoing: httpx2.AsyncClient,
    clock: Callable[[], datetime],
) -> Response:
    """The buyer's choice, released as the PSP's news; then back to the
    merchant's return_url."""
    async with await open_connection(database_url) as conn:
        async with transaction(conn):
            async with conn.cursor(row_factory=class_row(_HostedRow)) as cur:
                await cur.execute(
                    "SELECT account, return_url FROM psp_fake_payment WHERE id = "
                    "%(payment_id)s",
                    {"payment_id": payment_id},
                )
                hosted = await cur.fetchone()
            if hosted is None:
                return PlainTextResponse("No such payment.", status_code=404)
            account = hosted.account
            return_url = hosted.return_url
            psp_payment = await _lock_payment(conn, account, payment_id, base)
            assert psp_payment is not None
            event = await _release(conn, account, psp_payment, outcome, base, clock)
        if event is not None:
            await _push_event(conn, account, event, "once", outgoing)
    return RedirectResponse(return_url, status_code=303)


SETTLEABLE_COLUMNS = "p.id, p.reference, p.amount_minor, p.currency, p.method"


@dataclass(frozen=True, kw_only=True)
class _SettleableRow:
    id: str
    reference: str
    amount_minor: int
    currency: str
    method: str


type RefundLineType = Literal["refund", "refund_returned"]


@dataclass(frozen=True, kw_only=True)
class _SettleableRefundRow:
    id: str
    payment_id: str
    reference: str
    amount_minor: int
    currency: str
    method: str


async def _refund_lines(
    conn: FakeConnection, account: str, line_type: RefundLineType
) -> list[_SettleableRefundRow]:
    """The refunds whose line of this type no batch has yet. One that paid and came
    back has both lines, in one batch or two; one that never paid has none."""
    return await fetch_all(
        conn,
        """
        SELECT r.id, r.payment_id, r.reference, r.amount_minor, p.currency, p.method
        FROM psp_fake_refund r JOIN psp_fake_payment p ON p.id = r.payment_id
        WHERE r.account = %(account)s
          AND EXISTS (SELECT 1 FROM psp_fake_event v
                      WHERE v.refund_id = r.id AND v.kind = 'refund_succeeded')
          AND (%(type)s = 'refund' OR r.status = 'failed')
          AND NOT EXISTS (SELECT 1 FROM psp_fake_refund_settled s
                          WHERE s.refund_id = r.id AND s.type::text = %(type)s)
        ORDER BY r.created_at, r.id
        """,
        {"account": account, "type": line_type},
        _SettleableRefundRow,
    )


type DisputeLineType = Literal["dispute", "dispute_returned"]


@dataclass(frozen=True, kw_only=True)
class _SettleableDisputeRow:
    event_id: str
    dispute_id: str
    payment_id: str
    reference: str
    amount_minor: int
    currency: str
    taken: bool
    first: bool


async def _dispute_lines(
    conn: FakeConnection, account: str
) -> list[_SettleableDisputeRow]:
    """Each time a dispute took money or gave it back that no batch has yet, in
    the order it happened; `first`, the time that costs the fee."""
    return await fetch_all(
        conn,
        """
        SELECT v.id AS event_id, d.id AS dispute_id, d.payment_id, p.reference,
               v.amount_minor, p.currency,
               v.kind = 'dispute_funds_taken' AS taken,
               NOT EXISTS (SELECT 1 FROM psp_fake_event e
                           WHERE e.dispute_id = d.id AND e.seq < v.seq
                             AND e.kind = 'dispute_funds_taken') AS first
        FROM psp_fake_event v
        JOIN psp_fake_dispute d ON d.id = v.dispute_id
        JOIN psp_fake_payment p ON p.id = d.payment_id
        WHERE d.account = %(account)s
          AND v.kind IN ('dispute_funds_taken', 'dispute_funds_returned')
          AND NOT EXISTS (SELECT 1 FROM psp_fake_dispute_settled s
                          WHERE s.event_id = v.id)
        ORDER BY v.seq
        """,
        {"account": account},
        _SettleableDisputeRow,
    )


@dataclass(frozen=True)
class _CarryRow:
    currency: str
    amount_minor: int


async def handle_cut_settlement(
    request: Request,
    database_url: str,
    open_connection: Connect,
    clock: Callable[[], datetime],
) -> Response:
    account = request.path_params["account"]
    try:
        asked = msgspec.json.decode(await request.body() or b"{}", type=CutBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    faults = set(asked.faults)
    async with await open_connection(database_url) as conn, transaction(conn):
        # One cut at a time. NO KEY: a refund that holds its payment, which a cut waits
        # for, names the account too.
        known = await has_row(
            conn,
            "SELECT 1 FROM psp_fake_account WHERE name = %(account)s FOR NO KEY UPDATE",
            {"account": account},
        )
        if not known:
            return _error(404, "unknown_account")
        async with conn.cursor(row_factory=class_row(_SettleableRow)) as rows:
            await rows.execute(
                f"""
                SELECT {SETTLEABLE_COLUMNS}
                FROM psp_fake_payment p
                WHERE p.account = %(account)s AND p.status = 'captured'
                  AND NOT EXISTS (SELECT 1 FROM psp_fake_settled s
                                  WHERE s.payment_id = p.id)
                ORDER BY p.created_at, p.id
                """,
                {"account": account},
            )
            unsettled = await rows.fetchall()
        # Ties on the test clock are broken by our own id, which numbers the
        # payments as they are made, never by the caller's reference: a
        # fuzzer's replay must meet the same lines in the same order.
        groups: dict[str, list[_CutLine]] = {}
        for settleable in unsettled:
            groups.setdefault(settleable.currency, []).append(
                _CutLine(
                    type="capture",
                    payment_id=settleable.id,
                    reference=settleable.reference,
                    gross_minor=settleable.amount_minor,
                    fee_minor=fee_of(settleable.method, settleable.amount_minor),
                    fault=None,
                    settles=True,
                )
            )
        for refunded in await _refund_lines(conn, account, "refund"):
            groups.setdefault(refunded.currency, []).append(
                _CutLine(
                    type="refund",
                    payment_id=refunded.payment_id,
                    reference=refunded.reference,
                    gross_minor=-refunded.amount_minor,
                    fee_minor=refund_fee_of(refunded.method),
                    fault=None,
                    settles=True,
                    refund_id=refunded.id,
                )
            )
        for returned in await _refund_lines(conn, account, "refund_returned"):
            groups.setdefault(returned.currency, []).append(
                _CutLine(
                    type="refund_returned",
                    payment_id=returned.payment_id,
                    reference=returned.reference,
                    gross_minor=returned.amount_minor,
                    fee_minor=0,
                    fault=None,
                    settles=True,
                    refund_id=returned.id,
                )
            )
        for moved in await _dispute_lines(conn, account):
            line_type: DisputeLineType = (
                "dispute" if moved.taken else "dispute_returned"
            )
            groups.setdefault(moved.currency, []).append(
                _CutLine(
                    type=line_type,
                    payment_id=moved.payment_id,
                    reference=moved.reference,
                    gross_minor=(
                        -moved.amount_minor if moved.taken else moved.amount_minor
                    ),
                    fee_minor=DISPUTE_FEE_MINOR if moved.taken and moved.first else 0,
                    fault=None,
                    settles=True,
                    dispute_id=moved.dispute_id,
                    event_id=moved.event_id,
                )
            )
        # Settled again: a payment whose first settlement was clean.
        if "settled_again" in faults:
            async with conn.cursor(row_factory=class_row(_SettleableRow)) as rows:
                await rows.execute(
                    f"""
                    SELECT {SETTLEABLE_COLUMNS}
                    FROM psp_fake_settled s
                    JOIN psp_fake_payment p ON p.id = s.payment_id
                    JOIN psp_fake_settlement_line l
                      ON l.payment_id = p.id AND l.fault IS NULL
                      AND l.type = 'capture'
                    WHERE p.account = %(account)s
                    ORDER BY p.created_at, p.id LIMIT 1
                    """,
                    {"account": account},
                )
                again = await rows.fetchone()
            if again is not None:
                groups.setdefault(again.currency, []).append(
                    _CutLine(
                        type="capture",
                        payment_id=again.id,
                        reference=again.reference,
                        gross_minor=again.amount_minor,
                        fee_minor=fee_of(again.method, again.amount_minor),
                        fault="settled_again",
                        settles=False,
                    )
                )
        async with conn.cursor(row_factory=class_row(_CarryRow)) as rows:
            await rows.execute(
                "SELECT currency, amount_minor FROM psp_fake_carry"
                " WHERE account = %(account)s ORDER BY currency",
                {"account": account},
            )
            carries = await rows.fetchall()
        carried: dict[str, int] = {}
        for carry in carries:
            carried[carry.currency] = carry.amount_minor
        made: list[str] = []
        for currency in sorted(groups):
            lines = groups[currency]
            earned = carried.get(currency, 0)
            for line in lines:
                earned += line.gross_minor - line.fee_minor
            if earned < SMALLEST_PAYOUT_MINOR:
                continue
            first = not made
            if currency in carried:
                # What an earlier batch held back is paid with this one.
                lines.append(
                    _CutLine(
                        type="balance_transfer",
                        payment_id="-",
                        reference="-",
                        gross_minor=carried[currency],
                        fee_minor=0,
                        fault=None,
                        settles=False,
                    )
                )
                await conn.execute(
                    "DELETE FROM psp_fake_carry WHERE account = %(account)s AND "
                    "currency = %(currency)s",
                    {"account": account, "currency": currency},
                )
            if first and "balance_transfer" in faults:
                lines.append(
                    _CutLine(
                        type="balance_transfer",
                        payment_id="-",
                        reference="-",
                        gross_minor=-HELD_BACK_MINOR,
                        fee_minor=0,
                        fault="balance_transfer",
                        settles=False,
                    )
                )
                await conn.execute(
                    """
                    INSERT INTO psp_fake_carry (account, currency, amount_minor)
                    VALUES (%(account)s, %(currency)s, %(amount_minor)s)
                    """,
                    {
                        "account": account,
                        "currency": currency,
                        "amount_minor": HELD_BACK_MINOR,
                    },
                )
            if first and "gross_differs" in faults:
                for index, line in enumerate(lines):
                    if line.settles:
                        lines[index] = replace(
                            line,
                            gross_minor=line.gross_minor + 100,
                            fault="gross_differs",
                        )
                        break
            if first and "unknown_reference" in faults:
                lines.append(
                    _CutLine(
                        type="capture",
                        payment_id=await _new_id(conn, "pay"),
                        # A uuid from the sequence: never one of our attempts.
                        reference=str(
                            uuid.UUID(
                                int=await one_value(
                                    conn, "SELECT nextval('fake_id')", {}, int
                                )
                            )
                        ),
                        gross_minor=1000,
                        fee_minor=fee_of("card", 1000),
                        fault="unknown_reference",
                        settles=False,
                    )
                )
            if first and "unknown_type" in faults:
                lines.append(
                    _CutLine(
                        type="adjustment",
                        payment_id="-",
                        reference="-",
                        gross_minor=-500,
                        fee_minor=0,
                        fault="unknown_type",
                        settles=False,
                    )
                )
            net = 0
            for line in lines:
                net += line.gross_minor - line.fee_minor
            net = payout_amount(currency, net)
            batch_fault: CutFault | None = None
            if first and "net_differs" in faults:
                net -= 100
                batch_fault = "net_differs"
            batch_id = await _new_id(conn, "stl")
            await conn.execute(
                """
                INSERT INTO psp_fake_settlement_batch
                  (id, account, currency, net_minor, paid_out_at, fault,
                   reconciled_at)
                VALUES (%(id)s, %(account)s, %(currency)s,
                        %(net_minor)s, %(paid_out_at)s, %(fault)s, %(reconciled_at)s)
                """,
                {
                    "id": batch_id,
                    "account": account,
                    "currency": currency,
                    "net_minor": net,
                    "paid_out_at": clock(),
                    "fault": batch_fault,
                    "reconciled_at": clock() + RECONCILIATION_DELAY,
                },
            )
            for number, line in enumerate(lines, start=1):
                await conn.execute(
                    """
                    INSERT INTO psp_fake_settlement_line
                      (id, batch_id, type, payment_id, reference, gross_minor,
                       fee_minor, fault, refund_id, dispute_id)
                    VALUES (%(id)s, %(batch_id)s, %(type)s,
                            %(payment_id)s, %(reference)s, %(gross_minor)s,
                            %(fee_minor)s, %(fault)s, %(refund_id)s,
                            %(dispute_id)s)
                    """,
                    {
                        "id": f"{batch_id}-{number}",
                        "batch_id": batch_id,
                        "type": line.type,
                        "payment_id": line.payment_id,
                        "reference": line.reference,
                        "gross_minor": line.gross_minor,
                        "fee_minor": line.fee_minor,
                        "fault": line.fault,
                        "refund_id": line.refund_id,
                        "dispute_id": line.dispute_id,
                    },
                )
                if line.settles and line.refund_id is not None:
                    await conn.execute(
                        "INSERT INTO psp_fake_refund_settled"
                        " (refund_id, type, batch_id)"
                        " VALUES (%(refund_id)s, %(type)s, %(batch_id)s)",
                        {
                            "refund_id": line.refund_id,
                            "type": line.type,
                            "batch_id": batch_id,
                        },
                    )
                elif line.settles and line.event_id is not None:
                    await conn.execute(
                        "INSERT INTO psp_fake_dispute_settled (event_id, batch_id)"
                        " VALUES (%(event_id)s, %(batch_id)s)",
                        {"event_id": line.event_id, "batch_id": batch_id},
                    )
                elif line.settles:
                    await conn.execute(
                        "INSERT INTO psp_fake_settled (payment_id, batch_id)"
                        " VALUES (%(payment_id)s, %(batch_id)s)",
                        {"payment_id": line.payment_id, "batch_id": batch_id},
                    )
            bank_faults: frozenset[BankFault] = frozenset()
            if first:
                bank_faults = frozenset(asked.bank_faults)
            await credit_payout(conn, account, currency, batch_id, net, bank_faults)
            made.append(batch_id)
    return json_answer(CutAnswer(made))


async def _batches_after(conn: FakeConnection, account: str, after: str) -> list[str]:
    batches = await fetch_all(
        conn,
        """
        SELECT id FROM psp_fake_settlement_batch
        WHERE account = %(account)s
          AND seq > coalesce((SELECT seq FROM psp_fake_settlement_batch
                              WHERE account = %(account)s AND id = %(after)s), 0)
        ORDER BY seq
        """,
        {"account": account, "after": after},
        _BatchIdRow,
    )
    found: list[str] = []
    for batch in batches:
        found.append(batch.id)
    return found


@dataclass(frozen=True)
class _BatchIdRow:
    id: str


@dataclass(frozen=True, kw_only=True)
class _BatchRow:
    currency: str
    net_minor: int
    paid_out_at: datetime
    reconciled_at: datetime


async def _batch(conn: FakeConnection, account: str, batch_id: str) -> _BatchRow | None:
    async with conn.cursor(row_factory=class_row(_BatchRow)) as cur:
        await cur.execute(
            """
            SELECT currency, net_minor, paid_out_at, reconciled_at
            FROM psp_fake_settlement_batch
            WHERE account = %(account)s AND id = %(batch_id)s
            """,
            {"account": account, "batch_id": batch_id},
        )
        return await cur.fetchone()


@dataclass(frozen=True, kw_only=True)
class _BatchLineRow:
    id: str
    type: str
    payment_id: str
    reference: str
    gross_minor: int
    fee_minor: int
    refund_id: str | None
    dispute_id: str | None


async def _batch_lines(conn: FakeConnection, batch_id: str) -> list[_BatchLineRow]:
    async with conn.cursor(row_factory=class_row(_BatchLineRow)) as cur:
        await cur.execute(
            """
            SELECT id, type, payment_id, reference, gross_minor, fee_minor,
                   refund_id, dispute_id
            FROM psp_fake_settlement_line WHERE batch_id = %(batch_id)s ORDER BY seq
            """,
            {"batch_id": batch_id},
        )
        return await cur.fetchall()


async def _read_fault(conn: FakeConnection, account: str) -> Fault | None:
    async with transaction(conn):
        return await _take_fault(conn, account, "settlements")


async def handle_list_files(
    request: Request, database_url: str, open_connection: Connect, hang: Hang
) -> Response:
    account = request.path_params["account"]
    async with await open_connection(database_url) as conn:
        fault = await _read_fault(conn, account)
        if fault in ("fail_500", "fail_500_after_work"):
            return _error(500, "internal_error")
        names: list[str] = []
        for batch_id in await _batches_after(
            conn,
            account,
            request.query_params.get("after", "").removesuffix(".csv"),
        ):
            names.append(f"{batch_id}.csv")
    if fault == "timeout_after_work":
        await hang()
    return json_answer(FilesAnswer(names))


async def handle_get_file(
    request: Request, database_url: str, open_connection: Connect, hang: Hang
) -> Response:
    account = request.path_params["account"]
    batch_id = str(request.path_params["name"]).removesuffix(".csv")
    async with await open_connection(database_url) as conn:
        fault = await _read_fault(conn, account)
        if fault in ("fail_500", "fail_500_after_work"):
            return _error(500, "internal_error")
        batch = await _batch(conn, account, batch_id)
        if batch is None:
            return _error(404, "unknown_file")
        lines = await _batch_lines(conn, batch_id)
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(CSV_HEADER)
    for line in lines:
        writer.writerow(
            [
                "line",
                batch_id,
                line.id,
                line.type,
                line.payment_id,
                line.reference,
                batch.currency,
                line.gross_minor,
                line.fee_minor,
                line.gross_minor - line.fee_minor,
                rfc3339_seconds(batch.paid_out_at),
                line.refund_id or "",
                line.dispute_id or "",
            ]
        )
    # The payout last, as Adyen's MerchantPayout row.
    writer.writerow(
        [
            "merchant_payout",
            batch_id,
            f"{batch_id}-payout",
            "",
            "",
            "",
            batch.currency,
            "",
            "",
            batch.net_minor,
            rfc3339_seconds(batch.paid_out_at),
            "",
            "",
        ]
    )
    if fault == "timeout_after_work":
        await hang()
    return Response(out.getvalue().encode("utf-8"), media_type="text/csv")


async def handle_list_payouts(
    request: Request, database_url: str, open_connection: Connect, hang: Hang
) -> Response:
    account = request.path_params["account"]
    async with await open_connection(database_url) as conn:
        fault = await _read_fault(conn, account)
        if fault in ("fail_500", "fail_500_after_work"):
            return _error(500, "internal_error")
        found = await _batches_after(
            conn, account, request.query_params.get("after", "")
        )
    if fault == "timeout_after_work":
        await hang()
    return json_answer(PayoutsAnswer(found))


def _reconciliation(batch: _BatchRow, now: datetime) -> Reconciliation:
    return "completed" if now >= batch.reconciled_at else "in_progress"


async def handle_get_payout(
    request: Request,
    database_url: str,
    open_connection: Connect,
    hang: Hang,
    clock: Callable[[], datetime],
) -> Response:
    """The payout alone, as Stripe's object: no lines, no count."""
    account = request.path_params["account"]
    payout_id = request.path_params["payout_id"]
    async with await open_connection(database_url) as conn:
        fault = await _read_fault(conn, account)
        if fault in ("fail_500", "fail_500_after_work"):
            return _error(500, "internal_error")
        batch = await _batch(conn, account, payout_id)
    if batch is None:
        return _error(404, "unknown_payout")
    if fault == "timeout_after_work":
        await hang()
    return json_answer(
        PayoutAnswer(
            id=payout_id,
            amount_minor=batch.net_minor,
            currency=batch.currency,
            arrival_date=batch.paid_out_at,
            reconciliation_status=_reconciliation(batch, clock()),
        )
    )


async def handle_payout_lines(
    request: Request,
    database_url: str,
    open_connection: Connect,
    hang: Hang,
    clock: Callable[[], datetime],
) -> Response:
    """A payout's lines, newest first, after the cursor, as Stripe's
    balance transactions filtered by payout. The page does not name the
    payout: the caller asked for it."""
    account = request.path_params["account"]
    payout_id = request.path_params["payout_id"]
    after = request.query_params.get("starting_after")
    async with await open_connection(database_url) as conn:
        fault = await _read_fault(conn, account)
        if fault in ("fail_500", "fail_500_after_work"):
            return _error(500, "internal_error")
        batch = await _batch(conn, account, payout_id)
        if batch is None:
            return _error(404, "unknown_payout")
        lines = await _batch_lines(conn, payout_id)
    if _reconciliation(batch, clock()) != "completed":
        return _error(409, "reconciliation_in_progress")
    newest_first = list(reversed(lines))
    if after is not None:
        start = None
        for index, line in enumerate(newest_first):
            if line.id == after:
                start = index + 1
        if start is None:
            return _error(400, "unknown_cursor")
        newest_first = newest_first[start:]
    shown = newest_first[:SETTLEMENT_PAGE_SIZE]
    data: list[PayoutLine] = []
    for line in shown:
        data.append(
            PayoutLine(
                id=line.id,
                type=line.type,
                payment_id=line.payment_id,
                reference=line.reference,
                currency=batch.currency,
                gross_minor=line.gross_minor,
                fee_minor=line.fee_minor,
                created=batch.paid_out_at,
                refund_id=line.refund_id,
                dispute_id=line.dispute_id,
            )
        )
    if fault == "timeout_after_work":
        await hang()
    return json_answer(
        PayoutLinesAnswer(data, has_more=len(newest_first) > SETTLEMENT_PAGE_SIZE)
    )


async def handle_script_fault(
    request: Request, database_url: str, open_connection: Connect
) -> Response:
    try:
        asked = msgspec.json.decode(await request.body(), type=FaultBody)
    except msgspec.DecodeError:
        return _error(400, "invalid_body")
    async with await open_connection(database_url) as conn, transaction(conn):
        await conn.execute(
            "INSERT INTO psp_fake_fault_next (account, operation, fault)"
            " VALUES (%(account)s, %(operation)s, %(fault)s)",
            {
                "account": asked.account,
                "operation": asked.operation,
                "fault": asked.fault,
            },
        )
    return Response(status_code=204)


def make_app(
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
    clock: Callable[[], datetime],
    hang: Hang,
) -> Starlette:
    """`outgoing` carries the webhooks: a real client in dev, our app
    in-process in tests. `clock` is the PSP's own clock (a QR's expiry);
    tests share theirs with it."""

    async def setup(request: Request) -> Response:
        return await handle_setup(request, database_url, open_connection)

    async def create(request: Request) -> Response:
        return await handle_create(request, database_url, open_connection, clock, hang)

    async def find(request: Request) -> Response:
        return await handle_find(request, database_url, open_connection, hang)

    async def get(request: Request) -> Response:
        return await handle_get(request, database_url, open_connection, hang)

    async def capture(request: Request) -> Response:
        return await handle_capture(
            request, database_url, open_connection, outgoing, clock, hang
        )

    async def cancel(request: Request) -> Response:
        return await handle_cancel(
            request, database_url, open_connection, outgoing, clock, hang
        )

    async def release(request: Request) -> Response:
        return await handle_release(
            request, database_url, open_connection, outgoing, clock
        )

    async def refund(request: Request) -> Response:
        return await handle_refund(
            request, database_url, open_connection, outgoing, clock, hang
        )

    async def find_refunds(request: Request) -> Response:
        return await handle_find_refunds(request, database_url, open_connection, hang)

    async def get_refund(request: Request) -> Response:
        return await handle_get_refund(request, database_url, open_connection, hang)

    async def release_refund(request: Request) -> Response:
        return await handle_release_refund(
            request, database_url, open_connection, outgoing, clock
        )

    async def dashboard_refund(request: Request) -> Response:
        return await handle_dashboard_refund(
            request, database_url, open_connection, outgoing, clock
        )

    async def open_dispute(request: Request) -> Response:
        return await handle_open_dispute(
            request, database_url, open_connection, outgoing, clock
        )

    async def release_dispute(request: Request) -> Response:
        return await handle_release_dispute(
            request, database_url, open_connection, outgoing, clock
        )

    async def list_disputes(request: Request) -> Response:
        return await handle_list_disputes(request, database_url, open_connection, hang)

    async def get_dispute(request: Request) -> Response:
        return await handle_get_dispute(request, database_url, open_connection, hang)

    async def evidence(request: Request) -> Response:
        return await handle_evidence(
            request, database_url, open_connection, outgoing, clock, hang
        )

    async def accept(request: Request) -> Response:
        return await _answer_dispute(
            request, database_url, open_connection, outgoing, clock, hang, None
        )

    async def redeliver(request: Request) -> Response:
        return await handle_redeliver(request, database_url, open_connection, outgoing)

    async def hosted_page(request: Request) -> Response:
        return await handle_hosted_page(request, database_url, open_connection)

    async def hosted_answer(request: Request) -> Response:
        return await handle_hosted_answer(
            request, database_url, open_connection, outgoing, clock
        )

    async def cut_settlement(request: Request) -> Response:
        return await handle_cut_settlement(
            request, database_url, open_connection, clock
        )

    async def fields_script(request: Request) -> Response:
        return await handle_fields_script()

    async def fields_form(request: Request) -> Response:
        return await handle_fields_form(request, database_url, open_connection)

    async def fields_answer(request: Request) -> Response:
        return await handle_fields_answer(
            request, database_url, open_connection, outgoing, clock
        )

    async def list_files(request: Request) -> Response:
        return await handle_list_files(request, database_url, open_connection, hang)

    async def get_file(request: Request) -> Response:
        return await handle_get_file(request, database_url, open_connection, hang)

    async def list_payouts(request: Request) -> Response:
        return await handle_list_payouts(request, database_url, open_connection, hang)

    async def get_payout(request: Request) -> Response:
        return await handle_get_payout(
            request, database_url, open_connection, hang, clock
        )

    async def payout_lines(request: Request) -> Response:
        return await handle_payout_lines(
            request, database_url, open_connection, hang, clock
        )

    async def script_fault(request: Request) -> Response:
        return await handle_script_fault(request, database_url, open_connection)

    account_path = "/_fake/psp/{account}"
    return Starlette(
        routes=[
            Route("/_fake/psp/faults", script_fault, methods=["POST"]),
            Route("/_fake/psp/pay/{payment_id}", hosted_page, methods=["GET"]),
            Route("/_fake/psp/pay/{payment_id}", hosted_answer, methods=["POST"]),
            Route("/_fake/psp/js/fields.js", fields_script, methods=["GET"]),
            Route("/_fake/psp/fields/{secret}", fields_form, methods=["GET"]),
            Route("/_fake/psp/fields/{secret}", fields_answer, methods=["POST"]),
            Route(f"{account_path}/setup", setup, methods=["POST"]),
            Route(f"{account_path}/payments", create, methods=["POST"]),
            Route(f"{account_path}/payments", find, methods=["GET"]),
            Route(f"{account_path}/payments/{{payment_id}}", get, methods=["GET"]),
            Route(
                f"{account_path}/payments/{{payment_id}}/capture",
                capture,
                methods=["POST"],
            ),
            Route(
                f"{account_path}/payments/{{payment_id}}/cancel",
                cancel,
                methods=["POST"],
            ),
            Route(
                f"{account_path}/payments/{{payment_id}}/release",
                release,
                methods=["POST"],
            ),
            Route(
                f"{account_path}/payments/{{payment_id}}/dashboard-refund",
                dashboard_refund,
                methods=["POST"],
            ),
            Route(f"{account_path}/refunds", refund, methods=["POST"]),
            Route(f"{account_path}/refunds", find_refunds, methods=["GET"]),
            Route(f"{account_path}/refunds/{{refund_id}}", get_refund, methods=["GET"]),
            Route(
                f"{account_path}/refunds/{{refund_id}}/release",
                release_refund,
                methods=["POST"],
            ),
            Route(
                f"{account_path}/payments/{{payment_id}}/dispute",
                open_dispute,
                methods=["POST"],
            ),
            Route(f"{account_path}/disputes", list_disputes, methods=["GET"]),
            Route(
                f"{account_path}/disputes/{{dispute_id}}", get_dispute, methods=["GET"]
            ),
            Route(
                f"{account_path}/disputes/{{dispute_id}}/evidence",
                evidence,
                methods=["POST"],
            ),
            Route(
                f"{account_path}/disputes/{{dispute_id}}/accept",
                accept,
                methods=["POST"],
            ),
            Route(
                f"{account_path}/disputes/{{dispute_id}}/release",
                release_dispute,
                methods=["POST"],
            ),
            Route(f"{account_path}/events/redeliver", redeliver, methods=["POST"]),
            Route(f"{account_path}/settlements", cut_settlement, methods=["POST"]),
            Route(f"{account_path}/payouts", list_payouts, methods=["GET"]),
            Route(f"{account_path}/payouts/{{payout_id}}", get_payout, methods=["GET"]),
            Route(
                f"{account_path}/payouts/{{payout_id}}/lines",
                payout_lines,
                methods=["GET"],
            ),
            Route(f"{account_path}/settlement-files", list_files, methods=["GET"]),
            Route(
                f"{account_path}/settlement-files/{{name}}", get_file, methods=["GET"]
            ),
        ]
    )
