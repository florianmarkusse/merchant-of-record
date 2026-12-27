"""The PSP port: our records and result unions, no provider words
(docs/design-payments.md §3).

A provider module translates these to and from its API, converts amounts
to and from its own minor units, and never touches our database. Every
call ends in a value: the answer, a documented refusal, `Unavailable`
(provably never left), `OutcomeUnknown` (may have done the work) or
`UndecodableBody` (an answer its API does not document).
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from fractions import Fraction

from mor.ids import (
    PspAccountId,
    PspDisputeId,
    PspEventId,
    PspIdempotencyKey,
    PspLineId,
    PspPaymentId,
    PspPayoutId,
    PspRefundId,
    TrackingNumber,
)
from mor.messaging.guard import DuplicateGuard
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.provider_accounts import ProviderAccountKind
from mor.vendor_failures import (
    CallFailure,
    OutcomeUnknown,
    Unavailable,
)


class PspProvider(StrEnum):
    """The module that speaks to a PSP; matches `psp_provider`."""

    FAKE = "fake"


class StatusMode(StrEnum):
    """How a payment's news reaches us; matches `psp_status_mode`."""

    PUSH_FAT = "push_fat"  # a signed webhook carrying the event
    PUSH_THIN = "push_thin"  # a signed webhook saying only "news": we fetch
    POLL = "poll"  # we ask, on a schedule


class SettlementMode(StrEnum):
    """How settlement reaches us; matches `psp_settlement_mode`
    (docs/design-payments.md §7). Both are reads."""

    FILE = "file"  # a report file per batch, its payout a row (Adyen)
    API = "api"  # a payout object, then its lines by cursor (Stripe)


class InboundMode(StrEnum):
    """What stored bytes are; matches `psp_inbound_mode`. The first three
    are the status modes' own."""

    PUSH_FAT = "push_fat"
    PUSH_THIN = "push_thin"
    POLL = "poll"
    SETTLEMENT_FILE = "settlement_file"
    SETTLEMENT_PAGE = "settlement_page"  # a page of one payout's lines
    SETTLEMENT_PAYOUT = "settlement_payout"  # a payout object


class CaptureMode(StrEnum):
    """Matches `psp_capture_mode`. On `sale` the buyer's approval takes the
    money; on `authorise_capture` we capture at once after (answer 3 of
    19-Nov-2026)."""

    SALE = "sale"
    AUTHORISE_CAPTURE = "authorise_capture"


class PaymentMethod(StrEnum):
    """Matches `payment_method`."""

    CARD = "card"  # through the PSP's hosted page
    QR = "qr"


@dataclass(frozen=True, kw_only=True)
class PspAccount:
    id: PspAccountId
    name: str
    provider: PspProvider
    kind: ProviderAccountKind
    base_url: str
    timeout: timedelta
    status_mode: StatusMode
    capture_mode: CaptureMode
    create_guard: DuplicateGuard
    capture_guard: DuplicateGuard
    refund_guard: DuplicateGuard
    evidence_guard: DuplicateGuard  # of any answer to a dispute, accepting it too
    methods: tuple[PaymentMethod, ...]
    poll_interval: timedelta
    webhook_secret: str
    settlement_mode: SettlementMode
    settlement_interval: timedelta
    partial_refunds: bool  # a part of a capture, or only the whole


@dataclass(frozen=True, kw_only=True)
class PaymentRequest:
    reference: str  # our attempt id: lookups and settlement match on it
    amount: Money
    method: PaymentMethod
    return_url: str  # where the PSP's page sends the buyer back
    idempotency_key: PspIdempotencyKey


class PaymentStatus(StrEnum):
    REQUIRES_ACTION = "requires_action"
    AUTHORISED = "authorised"
    CAPTURED = "captured"
    DECLINED = "declined"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class ActionKind(StrEnum):
    """Matches the `payment_action_kind` enum type: what the buyer does
    next at the PSP."""

    REDIRECT = "redirect"
    QR = "qr"


@dataclass(frozen=True, kw_only=True)
class BuyerAction:
    kind: ActionKind
    url: str  # the PSP's page; a QR holds what the buyer's app opens
    expires_at: datetime | None
    # What the PSP's script mounts its card form with on our page; None for
    # a QR, or a PSP without card fields (docs/design-payments.md §4).
    fields_secret: str | None


@dataclass(frozen=True)
class CardFields:
    """A PSP's card form on our page: its script, and the origins its script
    and frames come from, which the CSP must allow. `glue` is our own
    script under static/js/ that mounts it."""

    script_url: str
    glue: str
    origins: tuple[str, ...]


@dataclass(frozen=True, kw_only=True)
class ProviderPayment:
    provider_payment_id: PspPaymentId
    reference: str
    amount: Money
    status: PaymentStatus
    action: BuyerAction | None


@dataclass(frozen=True)
class Declined:
    """A documented refusal: the PSP made no charge."""

    payment: ProviderPayment
    reason: str


@dataclass(frozen=True)
class Found:
    payments: tuple[ProviderPayment, ...]


@dataclass(frozen=True)
class NotCapturable:
    """The PSP refused the capture; the payment as it stands."""

    payment: ProviderPayment


@dataclass(frozen=True)
class AlreadyFinal:
    """Nothing left to cancel; the payment as it ended."""

    payment: ProviderPayment


@dataclass(frozen=True)
class Page:
    """A fetched page of a payment's events, stored raw like a webhook."""

    body: bytes


type CreateResult = ProviderPayment | Declined | CallFailure
type FindResult = Found | CallFailure
type CaptureResult = ProviderPayment | NotCapturable | CallFailure
type CancelResult = ProviderPayment | AlreadyFinal | CallFailure
type FetchResult = Page | Unavailable | OutcomeUnknown


# --- refunds (docs/design-refunds.md §3) ---------------------------


@dataclass(frozen=True, kw_only=True)
class RefundRequest:
    reference: str  # our refund id, the same on every try of it
    provider_payment_id: PspPaymentId
    amount: Money
    idempotency_key: PspIdempotencyKey


class RefundStatus(StrEnum):
    """A refund at the PSP. `succeeded` is not the end: the money can still
    come back, days later, and it is `failed` then."""

    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


@dataclass(frozen=True, kw_only=True)
class ProviderRefund:
    provider_refund_id: PspRefundId
    provider_payment_id: PspPaymentId
    reference: str
    amount: Money
    status: RefundStatus
    failure: str | None  # the PSP's word for it, on a failed one


class RefundRefusal(StrEnum):
    NOT_CAPTURED = "not_captured"
    AMOUNT_TOO_LARGE = "amount_too_large"  # more than is left of the capture
    PARTIAL_NOT_SUPPORTED = "partial_not_supported"  # whole or not at all
    DISPUTED = "disputed"  # none while a dispute of the payment is open


@dataclass(frozen=True)
class RefundRefused:
    """A documented refusal: the PSP made no refund."""

    reason: RefundRefusal


@dataclass(frozen=True)
class FoundRefunds:
    """Every refund under one reference of ours, oldest first: a refund tried
    again has one for each try."""

    refunds: tuple[ProviderRefund, ...]


type RefundResult = ProviderRefund | RefundRefused | CallFailure
type FindRefundsResult = FoundRefunds | CallFailure


class PspEventKind(StrEnum):
    """Matches the `psp_event_kind` enum type: what a PSP event says
    happened to a payment."""

    AUTHORISED = "authorised"
    CAPTURED = "captured"
    DECLINED = "declined"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


@dataclass(frozen=True, kw_only=True)
class PspEvent:
    vendor_event_id: PspEventId
    provider_payment_id: PspPaymentId
    reference: str
    kind: PspEventKind
    amount: Money
    occurred_at: datetime


@dataclass(frozen=True)
class ThinNotice:
    """A thin webhook: which of our payments has news, and the id of the
    event it announces."""

    vendor_event_id: PspEventId
    reference: str


class RefundEventKind(StrEnum):
    """Matches the `refund_event_kind` enum type: what a PSP event says
    happened to a refund. A failure is the same
    news before a success and after it; where the refund stood tells which."""

    SUCCEEDED = "succeeded"
    FAILED = "failed"


@dataclass(frozen=True, kw_only=True)
class RefundEvent:
    vendor_event_id: PspEventId
    provider_refund_id: PspRefundId
    provider_payment_id: PspPaymentId
    reference: str
    kind: RefundEventKind
    amount: Money
    failure: str | None
    occurred_at: datetime


@dataclass(frozen=True)
class RefundNotice:
    """A thin webhook about a refund: its news is on the refund, not on the
    payment."""

    vendor_event_id: PspEventId
    provider_refund_id: PspRefundId
    reference: str


# --- disputes (docs/design-disputes.md §5) -------------------------


class DisputeStatus(StrEnum):
    """A dispute at the PSP, and ours; matches `dispute_state`. Where its money
    is, is not said here: only its events and its settlement lines tell. `won` and
    `lost` can still change places in a later round."""

    INQUIRY = "inquiry"  # the bank only asks: no money moves
    NEEDS_RESPONSE = "needs_response"
    UNDER_REVIEW = "under_review"  # we answered, and the bank decides
    WON = "won"
    LOST = "lost"
    ACCEPTED = "accepted"  # we let it go
    CLOSED = "closed"  # an inquiry that never became a dispute


class DisputeReason(StrEnum):
    """Matches `dispute_reason`: why the buyer's bank says it is there, from the PSP's
    longer list. Not the cause a person decides on once it is lost."""

    NOT_RECEIVED = "not_received"
    NOT_AS_DESCRIBED = "not_as_described"
    FRAUD = "fraud"
    UNRECOGNISED = "unrecognised"
    OTHER = "other"


@dataclass(frozen=True, kw_only=True)
class ProviderDispute:
    provider_dispute_id: PspDisputeId
    provider_payment_id: PspPaymentId
    reference: str  # the payment's: our attempt id
    amount: Money
    status: DisputeStatus
    reason: DisputeReason
    vendor_reason: str
    respond_by: datetime  # after this the PSP takes no answer
    evidence_submitted: bool  # at this stage: of the inquiry, or of the dispute


@dataclass(frozen=True, kw_only=True)
class DisputeEvidence:
    """What the buyer's bank reads. Only `explanation` is always there; a refund
    already made is told in it."""

    explanation: str
    invoice_number: str | None
    carrier_name: str | None
    tracking_number: TrackingNumber | None
    delivered_at: datetime | None
    delivery_address: str | None


@dataclass(frozen=True, kw_only=True)
class EvidenceRequest:
    provider_dispute_id: PspDisputeId
    evidence: DisputeEvidence
    idempotency_key: PspIdempotencyKey


class DisputeRefusal(StrEnum):
    NOT_OPEN = "not_open"  # it ended, or it is an inquiry, which nobody accepts
    ALREADY_SUBMITTED = "already_submitted"  # evidence goes once, and is final
    PAST_DEADLINE = "past_deadline"


@dataclass(frozen=True)
class DisputeRefused:
    """A documented refusal: the PSP did not take this answer."""

    reason: DisputeRefusal


@dataclass(frozen=True)
class DisputeList:
    """The account's disputes after the one named, oldest first."""

    disputes: tuple[PspDisputeId, ...]


type DisputeResult = ProviderDispute | DisputeRefused | CallFailure
type ListDisputesResult = DisputeList | CallFailure


class DisputeEventKind(StrEnum):
    """Matches `dispute_event_kind`: what a PSP event says of a dispute. The
    first seven say where it stands, the last two where its money is; they come apart,
    in any order."""

    INQUIRY_OPENED = "inquiry_opened"
    INQUIRY_CLOSED = "inquiry_closed"
    OPENED = "opened"  # at once, or out of an inquiry
    UNDER_REVIEW = "under_review"
    WON = "won"
    LOST = "lost"
    ACCEPTED = "accepted"
    FUNDS_TAKEN = "funds_taken"
    FUNDS_RETURNED = "funds_returned"


@dataclass(frozen=True, kw_only=True)
class DisputeEvent:
    """Each carries all that opens a dispute, as any may be the first we hear."""

    vendor_event_id: PspEventId
    provider_dispute_id: PspDisputeId
    provider_payment_id: PspPaymentId
    reference: str  # the payment's: our attempt id
    kind: DisputeEventKind
    amount: Money  # the dispute's, without the PSP's fee
    reason: DisputeReason
    vendor_reason: str
    respond_by: datetime
    occurred_at: datetime


@dataclass(frozen=True)
class DisputeNotice:
    """A thin webhook about a dispute: its news is on the dispute, not on the
    payment."""

    vendor_event_id: PspEventId
    provider_dispute_id: PspDisputeId
    reference: str


type PspNews = PspEvent | RefundEvent | DisputeEvent
type PspNotice = ThinNotice | RefundNotice | DisputeNotice


# --- settlement (docs/design-payments.md §7) ----------------------


@dataclass(frozen=True)
class SettlementList:
    """Reports (file) or payouts (api) after the one named, oldest first."""

    names: tuple[str, ...]


@dataclass(frozen=True)
class SettlementFile:
    """A report whole, raw: stored before decoding."""

    body: bytes


@dataclass(frozen=True)
class PayoutObject:
    """A payout, raw. `lines_ready`: the PSP lists all of its lines now
    (Stripe's `reconciliation_status` is `completed`)."""

    body: bytes
    lines_ready: bool


@dataclass(frozen=True)
class LinesPage:
    """A page of one payout's lines, raw. `last_line_id` is the cursor for
    the next page, None on an empty page; `has_more` says one follows."""

    body: bytes
    last_line_id: PspLineId | None
    has_more: bool


type SettlementListResult = SettlementList | Unavailable | OutcomeUnknown
type SettlementFileResult = SettlementFile | Unavailable | OutcomeUnknown
type PayoutResult = PayoutObject | Unavailable | OutcomeUnknown
type LinesResult = LinesPage | Unavailable | OutcomeUnknown


class LineType(StrEnum):
    """Matches `settlement_line_type`. A type we do not book (a
    PSP's own charges) is `unknown`, with the
    PSP's word kept beside it. A balance transfer moves money between a
    PSP's batches: it books nothing and counts towards its payout."""

    CAPTURE = "capture"
    REFUND = "refund"  # its gross is negative
    REFUND_RETURNED = "refund_returned"  # a refund's money that came back
    DISPUTE = "dispute"  # what one took: its gross is negative, its fee beside it
    DISPUTE_RETURNED = "dispute_returned"
    UNKNOWN = "unknown"
    BALANCE_TRANSFER = "balance_transfer"


@dataclass(frozen=True, kw_only=True)
class SettlementPayout:
    """One transfer to our bank, as the PSP reports it. Amounts are exact in
    our minor units: a PSP may count finer than we do (IDR at 2 decimals)."""

    vendor_payout_id: PspPayoutId
    currency: Currency
    net: Fraction
    paid_out_at: datetime


@dataclass(frozen=True, kw_only=True)
class SettledLine:
    vendor_line_id: PspLineId
    vendor_payout_id: PspPayoutId
    line_type: LineType
    vendor_type: str
    provider_payment_id: PspPaymentId
    # Of a refund line: one refund of ours has a line for each try that paid.
    provider_refund_id: PspRefundId | None
    provider_dispute_id: PspDisputeId | None  # of a dispute's line
    reference: str
    currency: Currency
    gross: Fraction
    fee: Fraction
    settled_at: datetime


@dataclass(frozen=True)
class SettlementDocument:
    """What one stored document holds: a report has its lines and its payout,
    a payout object its payout only, a page of lines its lines only."""

    payout: SettlementPayout | None
    lines: tuple[SettledLine, ...]
