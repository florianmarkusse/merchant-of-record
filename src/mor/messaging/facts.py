"""Facts: immutable records of what happened, one per type and version.

A shape change is a new version (`ProbeStartedV2`), even an additive one,
and the old one stays decodable while prod holds undelivered messages of it.
Each record names its own `message_type` and `schema_version` (class
constants, not encoded); `decode` is the one table from those back to the
record, and `tests/messaging/test_facts.py` checks the two agree.
Each version's shape is recorded in `tests/messaging/fact_schemas.json`;
`tests/messaging/test_fact_schemas.py` fails when an existing version's
shape changes, and `uv run python -m tests.messaging.fact_schemas`
records a new version's.
"""

from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import ClassVar

import msgspec
from messaging_kit.codec import UndecodableFact, decode_payload

from mor.bank.port import BankSide
from mor.carriers.port import ShipmentEventKind
from mor.ids import (
    BankAccountId,
    BankEntryId,
    BankInboxId,
    CarrierAccountId,
    CarrierEventId,
    CarrierInboxId,
    CarrierInvoiceInboxId,
    CarrierInvoiceLineId,
    CartId,
    CatalogRunId,
    CheckoutAddressId,
    CheckoutSessionId,
    CreditNoteId,
    DisputeAnswerId,
    DisputeId,
    DutyLookupId,
    InvoiceId,
    MerchantHostId,
    MerchantId,
    MerchantPayoutId,
    OrderCopyId,
    OrderId,
    PaymentAttemptId,
    PayoutConversionId,
    PayoutInstructionId,
    ProbeId,
    ProductId,
    PspAccountId,
    PspDisputeId,
    PspEventId,
    PspInboxId,
    PspPaymentId,
    PspRefundId,
    QuoteId,
    RailAccountId,
    RailEventId,
    RailInboxId,
    RailTransferId,
    RefundId,
    ReturnRequestId,
    SettlementLineId,
    SettlementPayoutId,
    ShipmentId,
    ShippingPriceLookupId,
    ShopAppId,
    ShopConnectionId,
    ShopDomain,
    ShopInboxId,
    ShopItemId,
    TrackingNumber,
)
from mor.money.currency import Currency
from mor.payouts.records import WithdrawnReason
from mor.payouts.transfers import TransferState
from mor.psp.port import (
    DisputeEventKind,
    DisputeReason,
    PspEventKind,
    RefundEventKind,
)
from mor.rails.port import RailEventKind
from mor.shipments.records import ShipmentFailure


class AggregateType(StrEnum):
    """Matches the `aggregate_type` enum type."""

    PROBE = "probe"
    DUTY_LOOKUP = "duty_lookup"
    SHIPPING_PRICE_LOOKUP = "shipping_price_lookup"
    CHECKOUT_SESSION = "checkout_session"
    PAYMENT_ATTEMPT = "payment_attempt"
    PSP_ACCOUNT = "psp_account"
    ORDER = "order"
    SETTLEMENT_LINE = "settlement_line"
    SETTLEMENT_PAYOUT = "settlement_payout"
    BANK_ACCOUNT = "bank_account"
    SHIPMENT = "shipment"
    CARRIER_ACCOUNT = "carrier_account"
    REFUND = "refund"
    RETURN_REQUEST = "return_request"
    SHOP_APP = "shop_app"
    SHOP_CONNECTION = "shop_connection"
    PRODUCT = "product"
    CATALOG_RUN = "catalog_run"
    CART = "cart"
    DISPUTE = "dispute"
    MERCHANT = "merchant"
    RAIL_ACCOUNT = "rail_account"
    MERCHANT_PAYOUT = "merchant_payout"
    ORDER_COPY = "order_copy"
    MERCHANT_HOST = "merchant_host"


class MessageType(StrEnum):
    """Matches the `message_type` enum type. Past tense."""

    PROBE_STARTED = "probe_started"
    PROBE_ECHOED = "probe_echoed"
    DUTY_RATE_NEEDED = "duty_rate_needed"
    DUTY_RATE_FOUND = "duty_rate_found"
    DUTY_RATE_UNKNOWN_CODE = "duty_rate_unknown_code"
    DUTY_RATE_NEEDS_PERSON = "duty_rate_needs_person"
    DUTY_RATE_DISAGREED = "duty_rate_disagreed"
    SHIPPING_PRICE_NEEDED = "shipping_price_needed"
    SHIPPING_PRICE_FOUND = "shipping_price_found"
    SHIPPING_PRICE_NOT_SERVED = "shipping_price_not_served"
    SHIPPING_PRICE_NEEDS_PERSON = "shipping_price_needs_person"
    CHECKOUT_SESSION_CREATED = "checkout_session_created"
    QUOTE_REQUESTED = "quote_requested"
    QUOTE_MADE = "quote_made"
    QUOTE_REFUSED = "quote_refused"
    QUOTE_INPUTS_ARRIVED = "quote_inputs_arrived"
    CHECKOUT_SESSION_EXPIRY_DUE = "checkout_session_expiry_due"
    CHECKOUT_SESSION_EXPIRED = "checkout_session_expired"
    CHECKOUT_DETAILS_ERASURE_DUE = "checkout_details_erasure_due"
    PAYMENT_ATTEMPT_CREATED = "payment_attempt_created"
    PAYMENT_ACTION_REQUIRED = "payment_action_required"
    PAYMENT_AUTHORISED = "payment_authorised"
    PAYMENT_CAPTURED = "payment_captured"
    PAYMENT_DECLINED = "payment_declined"
    PAYMENT_EXPIRED = "payment_expired"
    PAYMENT_CANCELLED = "payment_cancelled"
    PAYMENT_NEEDS_PERSON = "payment_needs_person"
    PAYMENT_CANCEL_WANTED = "payment_cancel_wanted"
    PAYMENT_POLL_DUE = "payment_poll_due"
    PAYMENT_ABANDON_DUE = "payment_abandon_due"
    PAYMENT_EVENTS_WANTED = "payment_events_wanted"
    PSP_INBOX_STORED = "psp_inbox_stored"
    PSP_EVENT_RECEIVED = "psp_event_received"
    CHECKOUT_SESSION_COMPLETED = "checkout_session_completed"
    ORDER_PAID = "order_paid"
    ORDER_CONFIRMATION_DUE = "order_confirmation_due"
    ORDER_CONFIRMATION_CONFIRMED = "order_confirmation_confirmed"
    ORDER_NOT_SENT = "order_not_sent"
    ORDER_COPY_ASKED = "order_copy_asked"
    ORDER_COPY_CANCEL_WANTED = "order_copy_cancel_wanted"
    ORDER_COPY_MADE = "order_copy_made"
    INVOICE_ISSUED = "invoice_issued"
    PSP_SETTLEMENT_DUE = "psp_settlement_due"
    SETTLEMENT_LINE_RECEIVED = "settlement_line_received"
    SETTLEMENT_PAYOUT_REPORTED = "settlement_payout_reported"
    BANK_STATEMENT_DUE = "bank_statement_due"
    BANK_INBOX_STORED = "bank_inbox_stored"
    BANK_ENTRY_RECEIVED = "bank_entry_received"
    SHIPMENT_CREATED = "shipment_created"
    SHIPMENT_LABEL_BOOKED = "shipment_label_booked"
    SHIPMENT_LABEL_FAILED = "shipment_label_failed"
    SHIPMENT_NEEDS_PERSON = "shipment_needs_person"
    SHIPMENT_BOOKING_RETRIED = "shipment_booking_retried"
    SHIPMENT_CANCEL_WANTED = "shipment_cancel_wanted"
    SHIPMENT_CANCELLED = "shipment_cancelled"
    SHIPMENT_CANCEL_REFUSED = "shipment_cancel_refused"
    CARRIER_INBOX_STORED = "carrier_inbox_stored"
    CARRIER_EVENT_RECEIVED = "carrier_event_received"
    CARRIER_EVENT_UNMATCHED = "carrier_event_unmatched"
    SHIPMENT_EVENTS_WANTED = "shipment_events_wanted"
    SHIPMENT_POLL_DUE = "shipment_poll_due"
    SHIPMENT_PICKED_UP = "shipment_picked_up"
    SHIPMENT_HELD_AT_CUSTOMS = "shipment_held_at_customs"
    SHIPMENT_DELIVERED = "shipment_delivered"
    SHIPMENT_DELIVERY_WITHDRAWN = "shipment_delivery_withdrawn"
    SHIPMENT_RETURNING = "shipment_returning"
    SHIPMENT_RETURNED = "shipment_returned"
    SHIPMENT_LOST = "shipment_lost"
    SHIPMENT_DESTROYED = "shipment_destroyed"
    SHIPMENT_RETURN_WITHDRAWN = "shipment_return_withdrawn"
    CARRIER_INVOICE_INBOX_STORED = "carrier_invoice_inbox_stored"
    CARRIER_INVOICE_LINE_RECEIVED = "carrier_invoice_line_received"
    CARRIER_INVOICE_LINE_MATCHED = "carrier_invoice_line_matched"
    PAYMENT_CAPTURED_AGAIN = "payment_captured_again"
    REFUND_REQUESTED = "refund_requested"
    REFUND_RETRIED = "refund_retried"
    REFUND_EVENT_RECEIVED = "refund_event_received"
    REFUND_EVENTS_WANTED = "refund_events_wanted"
    REFUND_POLL_DUE = "refund_poll_due"
    REFUND_SUCCEEDED = "refund_succeeded"
    REFUND_FAILED = "refund_failed"
    REFUND_NEEDS_PERSON = "refund_needs_person"
    REFUND_TRY_ENDED = "refund_try_ended"
    CREDIT_NOTE_ISSUED = "credit_note_issued"
    RETURN_REQUESTED = "return_requested"
    RETURN_APPROVED = "return_approved"
    RETURN_REJECTED = "return_rejected"
    RETURN_SENT = "return_sent"
    RETURN_REFUND_DUE = "return_refund_due"
    RETURN_CLOSE_DUE = "return_close_due"
    RETURN_CLOSED = "return_closed"
    RETURN_REOPENED = "return_reopened"
    SHOP_INBOX_STORED = "shop_inbox_stored"
    SHOP_NOTICE_UNMATCHED = "shop_notice_unmatched"
    SHOP_UNINSTALLED = "shop_uninstalled"
    SHOP_REDACTION_ASKED = "shop_redaction_asked"
    SHOP_CONNECTED = "shop_connected"
    SHOP_ACCESS_DUE = "shop_access_due"
    SHOP_ACCESS_DOUBTED = "shop_access_doubted"
    PRODUCT_DOUBTED = "product_doubted"
    PRODUCT_VARIANTS_ADDED = "product_variants_added"
    SHOP_STOCK_UNMATCHED = "shop_stock_unmatched"
    CATALOG_PAGE_DUE = "catalog_page_due"
    CATALOG_RUN_DUE = "catalog_run_due"
    CART_EXPIRY_DUE = "cart_expiry_due"
    HOST_LOOK_DUE = "host_look_due"
    HOST_DOUBTED = "host_doubted"
    PSP_DISPUTES_DUE = "psp_disputes_due"
    DISPUTE_EVENT_RECEIVED = "dispute_event_received"
    DISPUTE_EVENTS_WANTED = "dispute_events_wanted"
    DISPUTE_POLL_DUE = "dispute_poll_due"
    DISPUTE_OPENED = "dispute_opened"
    DISPUTE_FUNDS_MOVED = "dispute_funds_moved"
    DISPUTE_ENDED = "dispute_ended"
    DISPUTE_ANSWER_DECIDED = "dispute_answer_decided"
    MERCHANT_PAYOUT_DUE = "merchant_payout_due"
    MERCHANT_PAYOUT_WITHDRAWN = "merchant_payout_withdrawn"
    MERCHANT_PAYOUT_APPROVED = "merchant_payout_approved"
    PAYOUT_FUNDING_DUE = "payout_funding_due"
    PAYOUT_CONVERSION_WANTED = "payout_conversion_wanted"
    PAYOUT_CONVERSION_DOUBTED = "payout_conversion_doubted"
    PAYOUT_CONVERSION_POLL_DUE = "payout_conversion_poll_due"
    PAYOUT_CONVERSION_ENDED = "payout_conversion_ended"
    MERCHANT_PAYOUT_PAID = "merchant_payout_paid"
    MERCHANT_PAYOUT_FAILED = "merchant_payout_failed"
    MERCHANT_PAYOUT_RETURNED = "merchant_payout_returned"
    PAYOUT_INSTRUCTION_MADE = "payout_instruction_made"
    PAYOUT_INSTRUCTION_DOUBTED = "payout_instruction_doubted"
    PAYOUT_POLL_DUE = "payout_poll_due"
    RAIL_INBOX_STORED = "rail_inbox_stored"
    RAIL_EVENT_RECEIVED = "rail_event_received"
    RAIL_MOVEMENT_NAMED = "rail_movement_named"
    BANK_SHOWED_TRANSFER = "bank_showed_transfer"
    BANK_SHOWED_CONVERSION = "bank_showed_conversion"


type AggregateId = (
    ProbeId
    | CartId
    | MerchantHostId
    | DutyLookupId
    | ShippingPriceLookupId
    | CheckoutSessionId
    | PaymentAttemptId
    | PspAccountId
    | SettlementLineId
    | SettlementPayoutId
    | OrderId
    | OrderCopyId
    | BankAccountId
    | ShipmentId
    | CarrierAccountId
    | RefundId
    | DisputeId
    | ReturnRequestId
    | ShopAppId
    | ShopConnectionId
    | ProductId
    | CatalogRunId
    | MerchantId
    | RailAccountId
    | MerchantPayoutId
)


@dataclass(frozen=True)
class Aggregate:
    type: AggregateType
    id: AggregateId


class ProbeStartedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    message_type: ClassVar[MessageType] = MessageType.PROBE_STARTED
    schema_version: ClassVar[int] = 1

    probe_id: ProbeId


class ProbeEchoedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    message_type: ClassVar[MessageType] = MessageType.PROBE_ECHOED
    schema_version: ClassVar[int] = 1

    probe_id: ProbeId


class DutyRateNeededV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A combination (vendor, destination, origin, HS code) was seen for
    the first time: ask the vendor once."""

    message_type: ClassVar[MessageType] = MessageType.DUTY_RATE_NEEDED
    schema_version: ClassVar[int] = 1

    duty_lookup_id: DutyLookupId


class DutyRateFoundV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    message_type: ClassVar[MessageType] = MessageType.DUTY_RATE_FOUND
    schema_version: ClassVar[int] = 1

    duty_lookup_id: DutyLookupId


class DutyRateUnknownCodeV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The vendor does not know the HS code."""

    message_type: ClassVar[MessageType] = MessageType.DUTY_RATE_UNKNOWN_CODE
    schema_version: ClassVar[int] = 1

    duty_lookup_id: DutyLookupId


class DutyRateNeedsPersonV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The vendor's answer could not be read."""

    message_type: ClassVar[MessageType] = MessageType.DUTY_RATE_NEEDS_PERSON
    schema_version: ClassVar[int] = 1

    duty_lookup_id: DutyLookupId
    detail: str


class DutyRateDisagreedV1(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    """The vendor's rate for a charge differs from our own row's. Rates are
    exact fractions written as "numerator/denominator"."""

    message_type: ClassVar[MessageType] = MessageType.DUTY_RATE_DISAGREED
    schema_version: ClassVar[int] = 1

    duty_lookup_id: DutyLookupId
    charge: str
    vendor_rate: str
    own_rate: str
    own_line_no: int


class ShippingPriceNeededV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """No usable price is held for a (carrier, service, lane, parcel) and
    none is being asked: ask the carrier."""

    message_type: ClassVar[MessageType] = MessageType.SHIPPING_PRICE_NEEDED
    schema_version: ClassVar[int] = 1

    shipping_price_lookup_id: ShippingPriceLookupId


class ShippingPriceFoundV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    message_type: ClassVar[MessageType] = MessageType.SHIPPING_PRICE_FOUND
    schema_version: ClassVar[int] = 1

    shipping_price_lookup_id: ShippingPriceLookupId


class ShippingPriceNotServedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The carrier does not carry this service, lane or parcel."""

    message_type: ClassVar[MessageType] = MessageType.SHIPPING_PRICE_NOT_SERVED
    schema_version: ClassVar[int] = 1

    shipping_price_lookup_id: ShippingPriceLookupId
    detail: str


class ShippingPriceNeedsPersonV1(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True
):
    """The carrier's answer could not be read."""

    message_type: ClassVar[MessageType] = MessageType.SHIPPING_PRICE_NEEDS_PERSON
    schema_version: ClassVar[int] = 1

    shipping_price_lookup_id: ShippingPriceLookupId
    detail: str


class CheckoutSessionCreatedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A merchant created a checkout session (4d-1). No consumers yet."""

    message_type: ClassVar[MessageType] = MessageType.CHECKOUT_SESSION_CREATED
    schema_version: ClassVar[int] = 1

    checkout_session_id: CheckoutSessionId
    merchant_id: MerchantId


class QuoteRequestedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A buyer gave an address and an input is missing: asked, waiting."""

    message_type: ClassVar[MessageType] = MessageType.QUOTE_REQUESTED
    schema_version: ClassVar[int] = 1

    checkout_session_id: CheckoutSessionId
    address_id: CheckoutAddressId


class QuoteMadeV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    message_type: ClassVar[MessageType] = MessageType.QUOTE_MADE
    schema_version: ClassVar[int] = 1

    checkout_session_id: CheckoutSessionId
    quote_id: QuoteId


class QuoteRefusedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    message_type: ClassVar[MessageType] = MessageType.QUOTE_REFUSED
    schema_version: ClassVar[int] = 1

    checkout_session_id: CheckoutSessionId
    quote_id: QuoteId
    code: str


class QuoteInputsArrivedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A lookup this session's address waited on has finished: build again."""

    message_type: ClassVar[MessageType] = MessageType.QUOTE_INPUTS_ARRIVED
    schema_version: ClassVar[int] = 1

    checkout_session_id: CheckoutSessionId
    address_id: CheckoutAddressId


class CheckoutSessionExpiryDueV1(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True
):
    """Delivered at the session's `expires_at`: expire it unless it is done."""

    message_type: ClassVar[MessageType] = MessageType.CHECKOUT_SESSION_EXPIRY_DUE
    schema_version: ClassVar[int] = 1

    checkout_session_id: CheckoutSessionId


class CartExpiryDueV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Delivered when the cart's time is over, unless it changed since."""

    message_type: ClassVar[MessageType] = MessageType.CART_EXPIRY_DUE
    schema_version: ClassVar[int] = 1

    cart_id: CartId


class HostLookDueV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Scheduled: look at a merchant's own address again. Nothing to do once a look with
    a higher number is due."""

    message_type: ClassVar[MessageType] = MessageType.HOST_LOOK_DUE
    schema_version: ClassVar[int] = 1

    merchant_host_id: MerchantHostId
    look_number: int


class HostDoubtedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Something says that a merchant's own address changed: a look tells."""

    message_type: ClassVar[MessageType] = MessageType.HOST_DOUBTED
    schema_version: ClassVar[int] = 1

    merchant_host_id: MerchantHostId


class CheckoutSessionExpiredV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    message_type: ClassVar[MessageType] = MessageType.CHECKOUT_SESSION_EXPIRED
    schema_version: ClassVar[int] = 1

    checkout_session_id: CheckoutSessionId


class CheckoutDetailsErasureDueV1(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True
):
    """Delivered 7 days after the session ended: delete what its buyer told us."""

    message_type: ClassVar[MessageType] = MessageType.CHECKOUT_DETAILS_ERASURE_DUE
    schema_version: ClassVar[int] = 1

    checkout_session_id: CheckoutSessionId


class PaymentAttemptCreatedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The buyer chose to pay a quote's option: ask the PSP."""

    message_type: ClassVar[MessageType] = MessageType.PAYMENT_ATTEMPT_CREATED
    schema_version: ClassVar[int] = 1

    payment_attempt_id: PaymentAttemptId
    checkout_session_id: CheckoutSessionId


class PaymentActionRequiredV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The PSP made the payment; the buyer must act on its page or a QR."""

    message_type: ClassVar[MessageType] = MessageType.PAYMENT_ACTION_REQUIRED
    schema_version: ClassVar[int] = 1

    payment_attempt_id: PaymentAttemptId


class PaymentAuthorisedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Approved and not captured yet: capture it."""

    message_type: ClassVar[MessageType] = MessageType.PAYMENT_AUTHORISED
    schema_version: ClassVar[int] = 1

    payment_attempt_id: PaymentAttemptId


class PaymentCapturedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The money is taken, for exactly the attempt's amount."""

    message_type: ClassVar[MessageType] = MessageType.PAYMENT_CAPTURED
    schema_version: ClassVar[int] = 1

    payment_attempt_id: PaymentAttemptId
    checkout_session_id: CheckoutSessionId


class PaymentDeclinedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    message_type: ClassVar[MessageType] = MessageType.PAYMENT_DECLINED
    schema_version: ClassVar[int] = 1

    payment_attempt_id: PaymentAttemptId
    checkout_session_id: CheckoutSessionId
    reason: str


class PaymentExpiredV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    message_type: ClassVar[MessageType] = MessageType.PAYMENT_EXPIRED
    schema_version: ClassVar[int] = 1

    payment_attempt_id: PaymentAttemptId
    checkout_session_id: CheckoutSessionId


class PaymentCancelledV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    message_type: ClassVar[MessageType] = MessageType.PAYMENT_CANCELLED
    schema_version: ClassVar[int] = 1

    payment_attempt_id: PaymentAttemptId
    checkout_session_id: CheckoutSessionId


class PaymentNeedsPersonV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """An answer lost on a `none` guard, or the PSP reported something that
    does not fit (another amount, a second capture): a person decides."""

    message_type: ClassVar[MessageType] = MessageType.PAYMENT_NEEDS_PERSON
    schema_version: ClassVar[int] = 1

    payment_attempt_id: PaymentAttemptId
    checkout_session_id: CheckoutSessionId
    detail: str


class PaymentCancelWantedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The buyer chose to pay another way: tell the PSP."""

    message_type: ClassVar[MessageType] = MessageType.PAYMENT_CANCEL_WANTED
    schema_version: ClassVar[int] = 1

    payment_attempt_id: PaymentAttemptId


class PaymentPollDueV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Scheduled: ask the PSP how the payment stands (a poll account's turn,
    or a QR's expiry). What it says decides, under the attempt's lock."""

    message_type: ClassVar[MessageType] = MessageType.PAYMENT_POLL_DUE
    schema_version: ClassVar[int] = 1

    payment_attempt_id: PaymentAttemptId


class PaymentAbandonDueV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Scheduled: the buyer had its time to pay. If the payment still waits for it, the
    PSP is told to cancel, under the attempt's lock."""

    message_type: ClassVar[MessageType] = MessageType.PAYMENT_ABANDON_DUE
    schema_version: ClassVar[int] = 1

    payment_attempt_id: PaymentAttemptId


class PaymentEventsWantedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A thin webhook said the payment has news, without saying what."""

    message_type: ClassVar[MessageType] = MessageType.PAYMENT_EVENTS_WANTED
    schema_version: ClassVar[int] = 1

    payment_attempt_id: PaymentAttemptId


class PspInboxStoredV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Raw bytes from the PSP (a webhook or a fetched page) were stored."""

    message_type: ClassVar[MessageType] = MessageType.PSP_INBOX_STORED
    schema_version: ClassVar[int] = 1

    psp_account_id: PspAccountId
    inbox_id: PspInboxId


class PspEventReceivedV1(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    """One PSP event about an attempt, decoded from stored bytes. The
    amount is ours, converted from the PSP's units."""

    message_type: ClassVar[MessageType] = MessageType.PSP_EVENT_RECEIVED
    schema_version: ClassVar[int] = 1

    payment_attempt_id: PaymentAttemptId
    vendor_event_id: PspEventId
    provider_payment_id: PspPaymentId
    kind: PspEventKind
    amount_minor: int
    currency: str
    occurred_at: datetime
    inbox_id: PspInboxId


class CheckoutSessionCompletedV1(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True
):
    message_type: ClassVar[MessageType] = MessageType.CHECKOUT_SESSION_COMPLETED
    schema_version: ClassVar[int] = 1

    checkout_session_id: CheckoutSessionId
    order_id: OrderId


class OrderPaidV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """An order exists and is paid; its invoice is issued next."""

    message_type: ClassVar[MessageType] = MessageType.ORDER_PAID
    schema_version: ClassVar[int] = 1

    order_id: OrderId
    checkout_session_id: CheckoutSessionId
    merchant_id: MerchantId


class OrderConfirmationDueV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Scheduled: the merchant had its time to confirm. An order that still waits is
    refunded, under its lock (docs/design-storefront.md §7)."""

    message_type: ClassVar[MessageType] = MessageType.ORDER_CONFIRMATION_DUE
    schema_version: ClassVar[int] = 1

    order_id: OrderId


class OrderConfirmationConfirmedV1(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True
):
    """The merchant has what the order sells: its label is booked next."""

    message_type: ClassVar[MessageType] = MessageType.ORDER_CONFIRMATION_CONFIRMED
    schema_version: ClassVar[int] = 1

    order_id: OrderId


class OrderNotSentV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """An order that waited for its merchant ended otherwise: it is out of stock, timed
    out or cancelled. What its shops hold of it is cancelled next."""

    message_type: ClassVar[MessageType] = MessageType.ORDER_NOT_SENT
    schema_version: ClassVar[int] = 1

    order_id: OrderId


class OrderCopyAskedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """An order is to be in its merchant's shop too (docs/design-in-shop.md §4), for the
    first time or, after a refusal, again."""

    message_type: ClassVar[MessageType] = MessageType.ORDER_COPY_ASKED
    schema_version: ClassVar[int] = 1

    order_copy_id: OrderCopyId
    order_id: OrderId


class OrderCopyCancelWantedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The order will not be sent, and its merchant's shop has it."""

    message_type: ClassVar[MessageType] = MessageType.ORDER_COPY_CANCEL_WANTED
    schema_version: ClassVar[int] = 1

    order_copy_id: OrderCopyId
    order_id: OrderId


class OrderCopyMadeV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """An order that is to be sent is in its merchant's shop, which may have taken its
    goods from its own stock: its label may be booked by that."""

    message_type: ClassVar[MessageType] = MessageType.ORDER_COPY_MADE
    schema_version: ClassVar[int] = 1

    order_copy_id: OrderCopyId
    order_id: OrderId


class InvoiceIssuedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """An order's invoice is issued, numbered in its series. A refund asked for
    before it gets its credit note now; merchant webhooks and the buyer's email
    consume it later."""

    message_type: ClassVar[MessageType] = MessageType.INVOICE_ISSUED
    schema_version: ClassVar[int] = 1

    invoice_id: InvoiceId
    order_id: OrderId
    merchant_id: MerchantId


class PspSettlementDueV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Scheduled: look for settlement the PSP has published, one report or
    page per look (docs/design-payments.md §7)."""

    message_type: ClassVar[MessageType] = MessageType.PSP_SETTLEMENT_DUE
    schema_version: ClassVar[int] = 1

    psp_account_id: PspAccountId


class SettlementLineReceivedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A settled line, stored once by the PSP's line id: book it, and
    reconcile its payout."""

    message_type: ClassVar[MessageType] = MessageType.SETTLEMENT_LINE_RECEIVED
    schema_version: ClassVar[int] = 1

    settlement_line_id: SettlementLineId
    psp_account_id: PspAccountId


class SettlementPayoutReportedV1(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True
):
    """A payout the PSP reports, stored once by its id, whatever of its lines
    have arrived: book it, and reconcile it."""

    message_type: ClassVar[MessageType] = MessageType.SETTLEMENT_PAYOUT_REPORTED
    schema_version: ClassVar[int] = 1

    settlement_payout_id: SettlementPayoutId
    psp_account_id: PspAccountId


class BankStatementDueV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Scheduled: look for transactions the bank has booked, one page per
    look (docs/design-payments.md §7, the bank statement)."""

    message_type: ClassVar[MessageType] = MessageType.BANK_STATEMENT_DUE
    schema_version: ClassVar[int] = 1

    bank_account_id: BankAccountId


class BankInboxStoredV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A page of the bank's transactions was stored raw."""

    message_type: ClassVar[MessageType] = MessageType.BANK_INBOX_STORED
    schema_version: ClassVar[int] = 1

    bank_account_id: BankAccountId
    inbox_id: BankInboxId


class BankEntryReceivedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """An entry the bank shows, stored and booked once by the bank's id:
    match it."""

    message_type: ClassVar[MessageType] = MessageType.BANK_ENTRY_RECEIVED
    schema_version: ClassVar[int] = 1

    bank_account_id: BankAccountId
    bank_entry_id: BankEntryId


class ShipmentCreatedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A paid order's shipment exists, its customs lines frozen: book its
    label (docs/design-shipments.md §6)."""

    message_type: ClassVar[MessageType] = MessageType.SHIPMENT_CREATED
    schema_version: ClassVar[int] = 1

    shipment_id: ShipmentId
    order_id: OrderId


class ShipmentLabelBookedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """One label is kept, its documents stored. Tracking starts from
    it."""

    message_type: ClassVar[MessageType] = MessageType.SHIPMENT_LABEL_BOOKED
    schema_version: ClassVar[int] = 1

    shipment_id: ShipmentId
    order_id: OrderId
    tracking_number: TrackingNumber


class ShipmentLabelFailedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """No label: the carrier refused, or we could not ask it. A person
    takes it from the staff page."""

    message_type: ClassVar[MessageType] = MessageType.SHIPMENT_LABEL_FAILED
    schema_version: ClassVar[int] = 1

    shipment_id: ShipmentId
    order_id: OrderId
    failure: ShipmentFailure


class ShipmentNeedsPersonV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A booking whose answer was lost on a carrier that promises nothing
    about a resend, and the carrier does not show it; an answer we could not
    read; or a label only a person can have cancelled. A person decides."""

    message_type: ClassVar[MessageType] = MessageType.SHIPMENT_NEEDS_PERSON
    schema_version: ClassVar[int] = 1

    shipment_id: ShipmentId
    order_id: OrderId


class ShipmentBookingRetriedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A person asked to book a failed or stuck shipment again; the person
    is the fact's actor."""

    message_type: ClassVar[MessageType] = MessageType.SHIPMENT_BOOKING_RETRIED
    schema_version: ClassVar[int] = 1

    shipment_id: ShipmentId
    order_id: OrderId


class ShipmentCancelWantedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The order is to be cancelled and its label is known: ask the carrier
    (docs/design-refunds.md §7)."""

    message_type: ClassVar[MessageType] = MessageType.SHIPMENT_CANCEL_WANTED
    schema_version: ClassVar[int] = 1

    shipment_id: ShipmentId
    order_id: OrderId


class ShipmentCancelledV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """No label of the shipment is live, for good: what is left of the order goes
    back to its buyer."""

    message_type: ClassVar[MessageType] = MessageType.SHIPMENT_CANCELLED
    schema_version: ClassVar[int] = 1

    shipment_id: ShipmentId
    order_id: OrderId


class ShipmentCancelRefusedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The carrier has the parcel: the shipment goes on as if nobody had asked."""

    message_type: ClassVar[MessageType] = MessageType.SHIPMENT_CANCEL_REFUSED
    schema_version: ClassVar[int] = 1

    shipment_id: ShipmentId
    order_id: OrderId


class CarrierInboxStoredV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Raw bytes from a carrier (a webhook or a tracking page) were stored
    (docs/design-shipments.md §7)."""

    message_type: ClassVar[MessageType] = MessageType.CARRIER_INBOX_STORED
    schema_version: ClassVar[int] = 1

    carrier_account_id: CarrierAccountId
    inbox_id: CarrierInboxId


class CarrierEventReceivedV2(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    """One carrier event about a shipment's label, decoded from stored
    bytes. It may come again (a page fetched twice, an unmatched event
    matched by both sides): the carrier's id records it once."""

    message_type: ClassVar[MessageType] = MessageType.CARRIER_EVENT_RECEIVED
    schema_version: ClassVar[int] = 2

    shipment_id: ShipmentId
    carrier_event_id: CarrierEventId
    kind: ShipmentEventKind
    carrier_code: str
    occurred_at: datetime
    inbox_id: CarrierInboxId


class CarrierEventUnmatchedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """An event for a tracking number no shipment of the account had when
    it was decoded: stored to be matched once the label is ours."""

    message_type: ClassVar[MessageType] = MessageType.CARRIER_EVENT_UNMATCHED
    schema_version: ClassVar[int] = 1

    carrier_account_id: CarrierAccountId
    tracking_number: TrackingNumber


class ShipmentEventsWantedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A thin webhook said the shipment's label has news, without saying
    what: fetch its events."""

    message_type: ClassVar[MessageType] = MessageType.SHIPMENT_EVENTS_WANTED
    schema_version: ClassVar[int] = 1

    shipment_id: ShipmentId


class ShipmentPollDueV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Time to fetch the shipment's events. `number` is the shipment's
    `poll_number` when it was scheduled: any other poll is past."""

    message_type: ClassVar[MessageType] = MessageType.SHIPMENT_POLL_DUE
    schema_version: ClassVar[int] = 1

    shipment_id: ShipmentId
    number: int


class ShipmentPickedUpV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The carrier has the parcel.

    Like every milestone fact, one per time the shipment's status entered it,
    `number` counting them (docs/design-shipments.md §7): a consumer that wants
    only the first takes 1."""

    message_type: ClassVar[MessageType] = MessageType.SHIPMENT_PICKED_UP
    schema_version: ClassVar[int] = 1

    shipment_id: ShipmentId
    order_id: OrderId
    number: int


class ShipmentHeldAtCustomsV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Customs holds the parcel."""

    message_type: ClassVar[MessageType] = MessageType.SHIPMENT_HELD_AT_CUSTOMS
    schema_version: ClassVar[int] = 1

    shipment_id: ShipmentId
    order_id: OrderId
    number: int


class ShipmentDeliveredV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The parcel is delivered, or delivered again after a withdrawal. A
    withdrawal may have followed: what releases money on this reads the status
    under the shipment lock."""

    message_type: ClassVar[MessageType] = MessageType.SHIPMENT_DELIVERED
    schema_version: ClassVar[int] = 1

    shipment_id: ShipmentId
    order_id: OrderId
    number: int


class ShipmentDeliveryWithdrawnV1(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True
):
    """The carrier took back its delivery scan: the parcel is not delivered."""

    message_type: ClassVar[MessageType] = MessageType.SHIPMENT_DELIVERY_WITHDRAWN
    schema_version: ClassVar[int] = 1

    shipment_id: ShipmentId
    order_id: OrderId
    number: int


class ShipmentReturningV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The parcel is on its way back to the sender."""

    message_type: ClassVar[MessageType] = MessageType.SHIPMENT_RETURNING
    schema_version: ClassVar[int] = 1

    shipment_id: ShipmentId
    order_id: OrderId
    number: int


class ShipmentReturnedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The parcel is back with the sender."""

    message_type: ClassVar[MessageType] = MessageType.SHIPMENT_RETURNED
    schema_version: ClassVar[int] = 1

    shipment_id: ShipmentId
    order_id: OrderId
    number: int


class ShipmentReturnWithdrawnV1(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True
):
    """The parcel did not come back after all: a person corrected it, as no
    carrier event can."""

    message_type: ClassVar[MessageType] = MessageType.SHIPMENT_RETURN_WITHDRAWN
    schema_version: ClassVar[int] = 1

    shipment_id: ShipmentId
    order_id: OrderId
    number: int


class ShipmentLostV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The carrier gave the parcel up as lost; it may still turn up."""

    message_type: ClassVar[MessageType] = MessageType.SHIPMENT_LOST
    schema_version: ClassVar[int] = 1

    shipment_id: ShipmentId
    order_id: OrderId
    number: int


class ShipmentDestroyedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The carrier destroyed a parcel it could not deliver."""

    message_type: ClassVar[MessageType] = MessageType.SHIPMENT_DESTROYED
    schema_version: ClassVar[int] = 1

    shipment_id: ShipmentId
    order_id: OrderId
    number: int


class CarrierInvoiceInboxStoredV1(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True
):
    """A file of a carrier's invoices was stored raw
    (docs/design-carrier-invoices.md §3)."""

    message_type: ClassVar[MessageType] = MessageType.CARRIER_INVOICE_INBOX_STORED
    schema_version: ClassVar[int] = 1

    carrier_account_id: CarrierAccountId
    inbox_id: CarrierInvoiceInboxId


class CarrierInvoiceLineReceivedV1(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True
):
    """A line of a carrier's invoice, stored once with its invoice, which is
    booked as owed: match it."""

    message_type: ClassVar[MessageType] = MessageType.CARRIER_INVOICE_LINE_RECEIVED
    schema_version: ClassVar[int] = 1

    carrier_account_id: CarrierAccountId
    carrier_invoice_line_id: CarrierInvoiceLineId


class CarrierInvoiceLineMatchedV1(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True
):
    """A line of a carrier's invoice is explained by a shipment: what we held for
    it is cleared, and a case is open for each difference
    (docs/design-carrier-invoices.md §5, §6)."""

    message_type: ClassVar[MessageType] = MessageType.CARRIER_INVOICE_LINE_MATCHED
    schema_version: ClassVar[int] = 1

    shipment_id: ShipmentId
    carrier_invoice_line_id: CarrierInvoiceLineId


class PaymentCapturedAgainV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The PSP took the buyer's money where no order comes of it: on an attempt that
    had ended, or beside the session's own capture. It is refunded in full
    (docs/design-refunds.md §5)."""

    message_type: ClassVar[MessageType] = MessageType.PAYMENT_CAPTURED_AGAIN
    schema_version: ClassVar[int] = 1

    payment_attempt_id: PaymentAttemptId
    checkout_session_id: CheckoutSessionId


class RefundRequestedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A buyer is owed this much back: ask the PSP."""

    message_type: ClassVar[MessageType] = MessageType.REFUND_REQUESTED
    schema_version: ClassVar[int] = 1

    refund_id: RefundId
    payment_attempt_id: PaymentAttemptId


class RefundRetriedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The newest try is to be sent: a person tried again, or the earlier try that
    had made it needless failed."""

    message_type: ClassVar[MessageType] = MessageType.REFUND_RETRIED
    schema_version: ClassVar[int] = 1

    refund_id: RefundId
    payment_attempt_id: PaymentAttemptId


class RefundEventReceivedV1(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    """One PSP event about a refund, decoded from stored bytes. The amount is
    ours, converted from the PSP's units."""

    message_type: ClassVar[MessageType] = MessageType.REFUND_EVENT_RECEIVED
    schema_version: ClassVar[int] = 1

    refund_id: RefundId
    vendor_event_id: PspEventId
    provider_refund_id: PspRefundId
    kind: RefundEventKind
    amount_minor: int
    currency: str
    failure: str | None
    occurred_at: datetime
    inbox_id: PspInboxId


class RefundEventsWantedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A thin webhook said the refund has news, without saying what."""

    message_type: ClassVar[MessageType] = MessageType.REFUND_EVENTS_WANTED
    schema_version: ClassVar[int] = 1

    refund_id: RefundId
    provider_refund_id: PspRefundId


class RefundPollDueV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Scheduled: a poll account's turn to say how a pending refund stands."""

    message_type: ClassVar[MessageType] = MessageType.REFUND_POLL_DUE
    schema_version: ClassVar[int] = 1

    refund_id: RefundId
    provider_refund_id: PspRefundId


class RefundSucceededV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The PSP paid the buyer. The money can still come back, days later."""

    message_type: ClassVar[MessageType] = MessageType.REFUND_SUCCEEDED
    schema_version: ClassVar[int] = 1

    refund_id: RefundId
    payment_attempt_id: PaymentAttemptId


class RefundFailedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The PSP refused or failed the refund, or its money came back: the buyer is
    still owed it, and a person tries again."""

    message_type: ClassVar[MessageType] = MessageType.REFUND_FAILED
    schema_version: ClassVar[int] = 1

    refund_id: RefundId
    payment_attempt_id: PaymentAttemptId
    detail: str


class RefundNeedsPersonV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The PSP's answer was lost and it shows no refund, or what it says does not
    fit: a person looks there, then tries again."""

    message_type: ClassVar[MessageType] = MessageType.REFUND_NEEDS_PERSON
    schema_version: ClassVar[int] = 1

    refund_id: RefundId
    payment_attempt_id: PaymentAttemptId
    detail: str


class RefundTryEndedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """One try at the PSP paid, failed, had its money come back or went to a person,
    whatever that made of the refund, which another try may stand for."""

    message_type: ClassVar[MessageType] = MessageType.REFUND_TRY_ENDED
    schema_version: ClassVar[int] = 1

    refund_id: RefundId
    payment_attempt_id: PaymentAttemptId
    number: int


class CreditNoteIssuedV1(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    """A refund's credit note is issued, numbered in its series. A record for now;
    merchant webhooks and the buyer's email consume it later."""

    message_type: ClassVar[MessageType] = MessageType.CREDIT_NOTE_ISSUED
    schema_version: ClassVar[int] = 1

    credit_note_id: CreditNoteId
    refund_id: RefundId
    order_id: OrderId
    merchant_id: MerchantId


class PspDisputesDueV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Scheduled: a poll account's turn to say which disputes are new."""

    message_type: ClassVar[MessageType] = MessageType.PSP_DISPUTES_DUE
    schema_version: ClassVar[int] = 1

    psp_account_id: PspAccountId


class DisputeEventReceivedV1(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    """One PSP event about a dispute of a payment, decoded from stored bytes. The
    amount is ours, converted from the PSP's units."""

    message_type: ClassVar[MessageType] = MessageType.DISPUTE_EVENT_RECEIVED
    schema_version: ClassVar[int] = 1

    payment_attempt_id: PaymentAttemptId
    vendor_event_id: PspEventId
    provider_dispute_id: PspDisputeId
    provider_payment_id: PspPaymentId
    kind: DisputeEventKind
    amount_minor: int
    currency: str
    reason: DisputeReason
    vendor_reason: str
    respond_by: datetime
    occurred_at: datetime
    inbox_id: PspInboxId


class DisputeEventsWantedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Something says that the PSP's dispute has news, without saying what: a thin
    webhook, its list of disputes, or a settlement line. We may not know it yet."""

    message_type: ClassVar[MessageType] = MessageType.DISPUTE_EVENTS_WANTED
    schema_version: ClassVar[int] = 1

    psp_account_id: PspAccountId
    provider_dispute_id: PspDisputeId


class DisputePollDueV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Scheduled: a poll account's turn to say how a dispute stands."""

    message_type: ClassVar[MessageType] = MessageType.DISPUTE_POLL_DUE
    schema_version: ClassVar[int] = 1

    dispute_id: DisputeId
    psp_account_id: PspAccountId
    provider_dispute_id: PspDisputeId


class DisputeOpenedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """We heard of a dispute, or of an inquiry, for the first time."""

    message_type: ClassVar[MessageType] = MessageType.DISPUTE_OPENED
    schema_version: ClassVar[int] = 1

    dispute_id: DisputeId
    payment_attempt_id: PaymentAttemptId


class DisputeFundsMovedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A dispute took its money, or gave it back."""

    message_type: ClassVar[MessageType] = MessageType.DISPUTE_FUNDS_MOVED
    schema_version: ClassVar[int] = 1

    dispute_id: DisputeId
    payment_attempt_id: PaymentAttemptId


class DisputeEndedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A dispute is won, lost, accepted or closed, for now: a later round can turn a
    result around, which is this fact again."""

    message_type: ClassVar[MessageType] = MessageType.DISPUTE_ENDED
    schema_version: ClassVar[int] = 1

    dispute_id: DisputeId
    payment_attempt_id: PaymentAttemptId


class DisputeAnswerDecidedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A person decided how we answer a dispute: with evidence, or by accepting it."""

    message_type: ClassVar[MessageType] = MessageType.DISPUTE_ANSWER_DECIDED
    schema_version: ClassVar[int] = 1

    dispute_id: DisputeId
    dispute_answer_id: DisputeAnswerId


class ReturnRequestedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A buyer wants to send goods back (docs/design-refunds.md §8)."""

    message_type: ClassVar[MessageType] = MessageType.RETURN_REQUESTED
    schema_version: ClassVar[int] = 1

    return_id: ReturnRequestId
    order_id: OrderId


class ReturnApprovedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The buyer may send the goods back, or keeps them and is refunded."""

    message_type: ClassVar[MessageType] = MessageType.RETURN_APPROVED
    schema_version: ClassVar[int] = 1

    return_id: ReturnRequestId
    order_id: OrderId


class ReturnRejectedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The merchant or staff refused the buyer's claim."""

    message_type: ClassVar[MessageType] = MessageType.RETURN_REJECTED
    schema_version: ClassVar[int] = 1

    return_id: ReturnRequestId
    order_id: OrderId


class ReturnSentV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The carrier scanned the return's parcel, whatever the scan says: one first
    seen in transit reaches no milestone. Again after a correction took that back."""

    message_type: ClassVar[MessageType] = MessageType.RETURN_SENT
    schema_version: ClassVar[int] = 1

    return_id: ReturnRequestId
    order_id: OrderId


class ReturnRefundDueV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Scheduled: the buyer is refunded from now on if the carrier has the parcel."""

    message_type: ClassVar[MessageType] = MessageType.RETURN_REFUND_DUE
    schema_version: ClassVar[int] = 1

    return_id: ReturnRequestId
    order_id: OrderId


class ReturnCloseDueV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Scheduled: the last moment to send the parcel, unless it was put off since."""

    message_type: ClassVar[MessageType] = MessageType.RETURN_CLOSE_DUE
    schema_version: ClassVar[int] = 1

    return_id: ReturnRequestId
    order_id: OrderId


class ReturnClosedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The buyer did not send the parcel in time: nothing is refunded."""

    message_type: ClassVar[MessageType] = MessageType.RETURN_CLOSED
    schema_version: ClassVar[int] = 1

    return_id: ReturnRequestId
    order_id: OrderId


class ReturnReopenedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A person gave the buyer more time, or lets a parcel sent too late count."""

    message_type: ClassVar[MessageType] = MessageType.RETURN_REOPENED
    schema_version: ClassVar[int] = 1

    return_id: ReturnRequestId
    order_id: OrderId


class ShopInboxStoredV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A shop's webhook is stored, not read yet."""

    message_type: ClassVar[MessageType] = MessageType.SHOP_INBOX_STORED
    schema_version: ClassVar[int] = 1

    shop_app_id: ShopAppId
    inbox_id: ShopInboxId


class ShopNoticeUnmatchedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A shop we have no connection with yet says that it uninstalled our app."""

    message_type: ClassVar[MessageType] = MessageType.SHOP_NOTICE_UNMATCHED
    schema_version: ClassVar[int] = 1

    shop_app_id: ShopAppId
    shop_domain: ShopDomain


class ShopUninstalledV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A shop that we had a connection with does not have our app any more."""

    message_type: ClassVar[MessageType] = MessageType.SHOP_UNINSTALLED
    schema_version: ClassVar[int] = 1

    shop_connection_id: ShopConnectionId


class ShopRedactionAskedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A shop that is uninstalled, or never connected, wants its data deleted."""

    message_type: ClassVar[MessageType] = MessageType.SHOP_REDACTION_ASKED
    schema_version: ClassVar[int] = 1

    shop_app_id: ShopAppId
    inbox_id: ShopInboxId


class ShopConnectedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """We hold a shop's tokens: for the first time, or again after we did not."""

    message_type: ClassVar[MessageType] = MessageType.SHOP_CONNECTED
    schema_version: ClassVar[int] = 1

    shop_connection_id: ShopConnectionId


class ShopAccessDueV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Scheduled: the token with this number ends soon. Nothing to do once a newer
    one is in force."""

    message_type: ClassVar[MessageType] = MessageType.SHOP_ACCESS_DUE
    schema_version: ClassVar[int] = 1

    shop_connection_id: ShopConnectionId
    access_number: int


class ShopAccessDoubtedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Something says that the shop no longer has our app: asking for a token tells."""

    message_type: ClassVar[MessageType] = MessageType.SHOP_ACCESS_DOUBTED
    schema_version: ClassVar[int] = 1

    shop_connection_id: ShopConnectionId


class ProductDoubtedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Something says that a shop's product is not as we hold it: reading it tells."""

    message_type: ClassVar[MessageType] = MessageType.PRODUCT_DOUBTED
    schema_version: ClassVar[int] = 1

    product_id: ProductId


class ProductVariantsAddedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A shop's product was read and has variants, or an item its stock is counted of,
    that we did not know."""

    message_type: ClassVar[MessageType] = MessageType.PRODUCT_VARIANTS_ADDED
    schema_version: ClassVar[int] = 1

    product_id: ProductId


class ShopStockUnmatchedV2(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A shop says that the stock changed of an item no variant we know has."""

    message_type: ClassVar[MessageType] = MessageType.SHOP_STOCK_UNMATCHED
    schema_version: ClassVar[int] = 2

    shop_connection_id: ShopConnectionId
    platform_item_id: ShopItemId


class CatalogPageDueV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A run is to read its page with this number, the first being 1."""

    message_type: ClassVar[MessageType] = MessageType.CATALOG_PAGE_DUE
    schema_version: ClassVar[int] = 1

    catalog_run_id: CatalogRunId
    page: int


class CatalogRunDueV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Scheduled: the shop's run with this number was a night ago. Nothing to do once
    there is a newer one."""

    message_type: ClassVar[MessageType] = MessageType.CATALOG_RUN_DUE
    schema_version: ClassVar[int] = 1

    shop_connection_id: ShopConnectionId
    run_number: int


class MerchantPayoutDueV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Scheduled: the merchant's payout run of the month, from its first day on, and
    again each day that it waits for an exchange rate (docs/design-payouts.md §3)."""

    message_type: ClassVar[MessageType] = MessageType.MERCHANT_PAYOUT_DUE
    schema_version: ClassVar[int] = 1

    merchant_id: MerchantId
    month: date  # its first day


class MerchantPayoutWithdrawnV1(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    """Nothing was sent, and the money is the merchant's balance again. Where it no
    longer fitted, the month is run again (docs/design-payouts.md §6)."""

    message_type: ClassVar[MessageType] = MessageType.MERCHANT_PAYOUT_WITHDRAWN
    schema_version: ClassVar[int] = 1

    merchant_id: MerchantId
    payout_id: MerchantPayoutId
    month: date
    run_number: int  # of the run that made it
    reason: WithdrawnReason


class MerchantPayoutApprovedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Its money is gathered in the rail's account, then it is sent
    (docs/design-payouts.md §7)."""

    message_type: ClassVar[MessageType] = MessageType.MERCHANT_PAYOUT_APPROVED
    schema_version: ClassVar[int] = 1

    payout_id: MerchantPayoutId


class PayoutFundingDueV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Scheduled, or asked for by a person: look again whether the money of a payout
    that waited in `round` is there."""

    message_type: ClassVar[MessageType] = MessageType.PAYOUT_FUNDING_DUE
    schema_version: ClassVar[int] = 1

    payout_id: MerchantPayoutId
    round: int


class PayoutConversionWantedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """A payout's conversion, not made yet."""

    message_type: ClassVar[MessageType] = MessageType.PAYOUT_CONVERSION_WANTED
    schema_version: ClassVar[int] = 1

    payout_id: MerchantPayoutId
    conversion_id: PayoutConversionId


class PayoutConversionDoubtedV1(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True
):
    """A person asked to look for a conversion whose answer was lost."""

    message_type: ClassVar[MessageType] = MessageType.PAYOUT_CONVERSION_DOUBTED
    schema_version: ClassVar[int] = 1

    payout_id: MerchantPayoutId
    conversion_id: PayoutConversionId


class PayoutConversionPollDueV1(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True
):
    """Scheduled: whether what a conversion bought is there."""

    message_type: ClassVar[MessageType] = MessageType.PAYOUT_CONVERSION_POLL_DUE
    schema_version: ClassVar[int] = 1

    payout_id: MerchantPayoutId
    conversion_id: PayoutConversionId


class PayoutConversionEndedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """What it bought is there, or it was never made: the payout looks again."""

    message_type: ClassVar[MessageType] = MessageType.PAYOUT_CONVERSION_ENDED
    schema_version: ClassVar[int] = 1

    payout_id: MerchantPayoutId
    conversion_id: PayoutConversionId


class MerchantPayoutPaidV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    message_type: ClassVar[MessageType] = MessageType.MERCHANT_PAYOUT_PAID
    schema_version: ClassVar[int] = 1

    payout_id: MerchantPayoutId


class MerchantPayoutFailedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """All of its transfers have ended, and one at least never arrived."""

    message_type: ClassVar[MessageType] = MessageType.MERCHANT_PAYOUT_FAILED
    schema_version: ClassVar[int] = 1

    payout_id: MerchantPayoutId


class MerchantPayoutReturnedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    message_type: ClassVar[MessageType] = MessageType.MERCHANT_PAYOUT_RETURNED
    schema_version: ClassVar[int] = 1

    payout_id: MerchantPayoutId


class PayoutInstructionMadeV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """An approved payout's transfer, not sent yet (docs/design-payouts.md §9)."""

    message_type: ClassVar[MessageType] = MessageType.PAYOUT_INSTRUCTION_MADE
    schema_version: ClassVar[int] = 1

    payout_id: MerchantPayoutId
    instruction_id: PayoutInstructionId


class PayoutInstructionDoubtedV1(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True
):
    """A person asked to look for a transfer whose answer was lost."""

    message_type: ClassVar[MessageType] = MessageType.PAYOUT_INSTRUCTION_DOUBTED
    schema_version: ClassVar[int] = 1

    payout_id: MerchantPayoutId
    instruction_id: PayoutInstructionId


class PayoutPollDueV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Scheduled: a polled rail's transfer is looked at while it is in `state`."""

    message_type: ClassVar[MessageType] = MessageType.PAYOUT_POLL_DUE
    schema_version: ClassVar[int] = 1

    payout_id: MerchantPayoutId
    instruction_id: PayoutInstructionId
    state: TransferState


class BankShowedTransferV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Our bank showed a transfer leaving, or its money coming back: the rail is asked
    where that is news (docs/design-payouts.md §10)."""

    message_type: ClassVar[MessageType] = MessageType.BANK_SHOWED_TRANSFER
    schema_version: ClassVar[int] = 1

    payout_id: MerchantPayoutId
    instruction_id: PayoutInstructionId
    side: BankSide


class BankShowedConversionV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """Our bank showed one side of a conversion: the rail is asked for one that nobody
    knew was made."""

    message_type: ClassVar[MessageType] = MessageType.BANK_SHOWED_CONVERSION
    schema_version: ClassVar[int] = 1

    payout_id: MerchantPayoutId
    conversion_id: PayoutConversionId


class RailMovementNamedV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The rail told us its own id of something it did in this currency, which may be
    all that our bank's text names."""

    message_type: ClassVar[MessageType] = MessageType.RAIL_MOVEMENT_NAMED
    schema_version: ClassVar[int] = 1

    rail_account_id: RailAccountId
    currency: Currency


class RailInboxStoredV1(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    message_type: ClassVar[MessageType] = MessageType.RAIL_INBOX_STORED
    schema_version: ClassVar[int] = 1

    rail_account_id: RailAccountId
    inbox_id: RailInboxId


class RailEventReceivedV1(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    message_type: ClassVar[MessageType] = MessageType.RAIL_EVENT_RECEIVED
    schema_version: ClassVar[int] = 1

    payout_id: MerchantPayoutId
    instruction_id: PayoutInstructionId
    vendor_event_id: RailEventId
    provider_transfer_id: RailTransferId
    kind: RailEventKind
    amount_minor: int
    currency: str
    failure: str | None
    occurred_at: datetime
    inbox_id: RailInboxId


type Fact = (
    ProbeStartedV1
    | ProbeEchoedV1
    | DutyRateNeededV1
    | DutyRateFoundV1
    | DutyRateUnknownCodeV1
    | DutyRateNeedsPersonV1
    | DutyRateDisagreedV1
    | ShippingPriceNeededV1
    | ShippingPriceFoundV1
    | ShippingPriceNotServedV1
    | ShippingPriceNeedsPersonV1
    | CheckoutSessionCreatedV1
    | QuoteRequestedV1
    | QuoteMadeV1
    | QuoteRefusedV1
    | QuoteInputsArrivedV1
    | CheckoutSessionExpiryDueV1
    | CheckoutSessionExpiredV1
    | CheckoutDetailsErasureDueV1
    | PaymentAttemptCreatedV1
    | PaymentActionRequiredV1
    | PaymentAuthorisedV1
    | PaymentCapturedV1
    | PaymentDeclinedV1
    | PaymentExpiredV1
    | PaymentCancelledV1
    | PaymentNeedsPersonV1
    | PaymentCancelWantedV1
    | PaymentPollDueV1
    | PaymentAbandonDueV1
    | PaymentEventsWantedV1
    | PspInboxStoredV1
    | PspEventReceivedV1
    | CheckoutSessionCompletedV1
    | OrderPaidV1
    | OrderConfirmationDueV1
    | OrderConfirmationConfirmedV1
    | OrderNotSentV1
    | OrderCopyAskedV1
    | OrderCopyCancelWantedV1
    | OrderCopyMadeV1
    | InvoiceIssuedV1
    | PspSettlementDueV1
    | SettlementLineReceivedV1
    | SettlementPayoutReportedV1
    | BankStatementDueV1
    | BankInboxStoredV1
    | BankEntryReceivedV1
    | ShipmentCreatedV1
    | ShipmentLabelBookedV1
    | ShipmentLabelFailedV1
    | ShipmentNeedsPersonV1
    | ShipmentBookingRetriedV1
    | ShipmentCancelWantedV1
    | ShipmentCancelledV1
    | ShipmentCancelRefusedV1
    | CarrierInboxStoredV1
    | CarrierEventReceivedV2
    | CarrierEventUnmatchedV1
    | ShipmentEventsWantedV1
    | ShipmentPollDueV1
    | ShipmentPickedUpV1
    | ShipmentHeldAtCustomsV1
    | ShipmentDeliveredV1
    | ShipmentDeliveryWithdrawnV1
    | ShipmentReturningV1
    | ShipmentReturnedV1
    | ShipmentReturnWithdrawnV1
    | ShipmentLostV1
    | ShipmentDestroyedV1
    | CarrierInvoiceInboxStoredV1
    | CarrierInvoiceLineReceivedV1
    | CarrierInvoiceLineMatchedV1
    | PaymentCapturedAgainV1
    | RefundRequestedV1
    | RefundRetriedV1
    | RefundEventReceivedV1
    | RefundEventsWantedV1
    | RefundPollDueV1
    | RefundSucceededV1
    | RefundFailedV1
    | RefundNeedsPersonV1
    | RefundTryEndedV1
    | PspDisputesDueV1
    | DisputeEventReceivedV1
    | DisputeEventsWantedV1
    | DisputePollDueV1
    | DisputeOpenedV1
    | DisputeFundsMovedV1
    | DisputeEndedV1
    | DisputeAnswerDecidedV1
    | ReturnRequestedV1
    | ReturnApprovedV1
    | ReturnRejectedV1
    | ReturnSentV1
    | ReturnRefundDueV1
    | ReturnCloseDueV1
    | ReturnClosedV1
    | ReturnReopenedV1
    | CreditNoteIssuedV1
    | ShopInboxStoredV1
    | ShopNoticeUnmatchedV1
    | ShopUninstalledV1
    | ShopRedactionAskedV1
    | ShopConnectedV1
    | ShopAccessDueV1
    | ShopAccessDoubtedV1
    | ProductDoubtedV1
    | ProductVariantsAddedV1
    | ShopStockUnmatchedV2
    | CatalogPageDueV1
    | CatalogRunDueV1
    | MerchantPayoutDueV1
    | MerchantPayoutWithdrawnV1
    | MerchantPayoutApprovedV1
    | PayoutFundingDueV1
    | PayoutConversionWantedV1
    | PayoutConversionDoubtedV1
    | PayoutConversionPollDueV1
    | PayoutConversionEndedV1
    | MerchantPayoutPaidV1
    | MerchantPayoutFailedV1
    | MerchantPayoutReturnedV1
    | PayoutInstructionMadeV1
    | PayoutInstructionDoubtedV1
    | PayoutPollDueV1
    | RailInboxStoredV1
    | RailEventReceivedV1
    | RailMovementNamedV1
    | BankShowedTransferV1
    | BankShowedConversionV1
    | CartExpiryDueV1
    | HostLookDueV1
    | HostDoubtedV1
)


def aggregate_of(fact: Fact) -> Aggregate:
    """The thing a fact is about. An effect consumer of the fact holds the
    session advisory lock on it across its vendor call, so it is the row
    that consumer's `prepare` locks. Facts carry no order: consumers take
    them in any order."""
    match fact:
        case ProbeStartedV1(probe_id=probe_id) | ProbeEchoedV1(probe_id=probe_id):
            return Aggregate(AggregateType.PROBE, probe_id)
        case (
            DutyRateNeededV1(duty_lookup_id=lookup_id)
            | DutyRateFoundV1(duty_lookup_id=lookup_id)
            | DutyRateUnknownCodeV1(duty_lookup_id=lookup_id)
            | DutyRateNeedsPersonV1(duty_lookup_id=lookup_id)
            | DutyRateDisagreedV1(duty_lookup_id=lookup_id)
        ):
            return Aggregate(AggregateType.DUTY_LOOKUP, lookup_id)
        case (
            ShippingPriceNeededV1(shipping_price_lookup_id=lookup_id)
            | ShippingPriceFoundV1(shipping_price_lookup_id=lookup_id)
            | ShippingPriceNotServedV1(shipping_price_lookup_id=lookup_id)
            | ShippingPriceNeedsPersonV1(shipping_price_lookup_id=lookup_id)
        ):
            return Aggregate(AggregateType.SHIPPING_PRICE_LOOKUP, lookup_id)
        case (
            CheckoutSessionCreatedV1(checkout_session_id=session_id)
            | QuoteRequestedV1(checkout_session_id=session_id)
            | QuoteMadeV1(checkout_session_id=session_id)
            | QuoteRefusedV1(checkout_session_id=session_id)
            | QuoteInputsArrivedV1(checkout_session_id=session_id)
            | CheckoutSessionExpiryDueV1(checkout_session_id=session_id)
            | CheckoutSessionExpiredV1(checkout_session_id=session_id)
            | CheckoutDetailsErasureDueV1(checkout_session_id=session_id)
            | CheckoutSessionCompletedV1(checkout_session_id=session_id)
        ):
            return Aggregate(AggregateType.CHECKOUT_SESSION, session_id)
        case (
            PaymentAttemptCreatedV1(payment_attempt_id=attempt_id)
            | PaymentActionRequiredV1(payment_attempt_id=attempt_id)
            | PaymentAuthorisedV1(payment_attempt_id=attempt_id)
            | PaymentCapturedV1(payment_attempt_id=attempt_id)
            | PaymentDeclinedV1(payment_attempt_id=attempt_id)
            | PaymentExpiredV1(payment_attempt_id=attempt_id)
            | PaymentCancelledV1(payment_attempt_id=attempt_id)
            | PaymentNeedsPersonV1(payment_attempt_id=attempt_id)
            | PaymentCancelWantedV1(payment_attempt_id=attempt_id)
            | PaymentPollDueV1(payment_attempt_id=attempt_id)
            | PaymentAbandonDueV1(payment_attempt_id=attempt_id)
            | PaymentEventsWantedV1(payment_attempt_id=attempt_id)
            | PspEventReceivedV1(payment_attempt_id=attempt_id)
            | PaymentCapturedAgainV1(payment_attempt_id=attempt_id)
            | DisputeEventReceivedV1(payment_attempt_id=attempt_id)
        ):
            return Aggregate(AggregateType.PAYMENT_ATTEMPT, attempt_id)
        case (
            PspInboxStoredV1(psp_account_id=account_id)
            | PspSettlementDueV1(psp_account_id=account_id)
            | PspDisputesDueV1(psp_account_id=account_id)
            | DisputeEventsWantedV1(psp_account_id=account_id)
        ):
            return Aggregate(AggregateType.PSP_ACCOUNT, account_id)
        case (
            RefundRequestedV1(refund_id=refund_id)
            | RefundRetriedV1(refund_id=refund_id)
            | RefundEventReceivedV1(refund_id=refund_id)
            | RefundEventsWantedV1(refund_id=refund_id)
            | RefundPollDueV1(refund_id=refund_id)
            | RefundSucceededV1(refund_id=refund_id)
            | RefundFailedV1(refund_id=refund_id)
            | RefundNeedsPersonV1(refund_id=refund_id)
            | RefundTryEndedV1(refund_id=refund_id)
        ):
            return Aggregate(AggregateType.REFUND, refund_id)
        case (
            DisputePollDueV1(dispute_id=dispute_id)
            | DisputeOpenedV1(dispute_id=dispute_id)
            | DisputeFundsMovedV1(dispute_id=dispute_id)
            | DisputeEndedV1(dispute_id=dispute_id)
            | DisputeAnswerDecidedV1(dispute_id=dispute_id)
        ):
            return Aggregate(AggregateType.DISPUTE, dispute_id)
        case (
            ReturnRequestedV1(return_id=return_id)
            | ReturnApprovedV1(return_id=return_id)
            | ReturnRejectedV1(return_id=return_id)
            | ReturnSentV1(return_id=return_id)
            | ReturnRefundDueV1(return_id=return_id)
            | ReturnCloseDueV1(return_id=return_id)
            | ReturnClosedV1(return_id=return_id)
            | ReturnReopenedV1(return_id=return_id)
        ):
            return Aggregate(AggregateType.RETURN_REQUEST, return_id)
        case SettlementLineReceivedV1(settlement_line_id=line_id):
            return Aggregate(AggregateType.SETTLEMENT_LINE, line_id)
        case SettlementPayoutReportedV1(settlement_payout_id=payout_id):
            return Aggregate(AggregateType.SETTLEMENT_PAYOUT, payout_id)
        case (
            OrderPaidV1(order_id=order_id)
            | OrderConfirmationDueV1(order_id=order_id)
            | OrderConfirmationConfirmedV1(order_id=order_id)
            | OrderNotSentV1(order_id=order_id)
            | InvoiceIssuedV1(order_id=order_id)
            | CreditNoteIssuedV1(order_id=order_id)
        ):
            return Aggregate(AggregateType.ORDER, order_id)
        case (
            OrderCopyAskedV1(order_copy_id=copy_id)
            | OrderCopyCancelWantedV1(order_copy_id=copy_id)
            | OrderCopyMadeV1(order_copy_id=copy_id)
        ):
            return Aggregate(AggregateType.ORDER_COPY, copy_id)
        case (
            BankStatementDueV1(bank_account_id=bank_account_id)
            | BankInboxStoredV1(bank_account_id=bank_account_id)
            | BankEntryReceivedV1(bank_account_id=bank_account_id)
        ):
            return Aggregate(AggregateType.BANK_ACCOUNT, bank_account_id)
        case (
            ShipmentCreatedV1(shipment_id=shipment_id)
            | ShipmentLabelBookedV1(shipment_id=shipment_id)
            | ShipmentLabelFailedV1(shipment_id=shipment_id)
            | ShipmentNeedsPersonV1(shipment_id=shipment_id)
            | ShipmentBookingRetriedV1(shipment_id=shipment_id)
            | ShipmentCancelWantedV1(shipment_id=shipment_id)
            | ShipmentCancelledV1(shipment_id=shipment_id)
            | ShipmentCancelRefusedV1(shipment_id=shipment_id)
            | CarrierEventReceivedV2(shipment_id=shipment_id)
            | ShipmentEventsWantedV1(shipment_id=shipment_id)
            | ShipmentPollDueV1(shipment_id=shipment_id)
            | ShipmentPickedUpV1(shipment_id=shipment_id)
            | ShipmentHeldAtCustomsV1(shipment_id=shipment_id)
            | ShipmentDeliveredV1(shipment_id=shipment_id)
            | ShipmentDeliveryWithdrawnV1(shipment_id=shipment_id)
            | ShipmentReturningV1(shipment_id=shipment_id)
            | ShipmentReturnedV1(shipment_id=shipment_id)
            | ShipmentReturnWithdrawnV1(shipment_id=shipment_id)
            | ShipmentLostV1(shipment_id=shipment_id)
            | ShipmentDestroyedV1(shipment_id=shipment_id)
            | CarrierInvoiceLineMatchedV1(shipment_id=shipment_id)
        ):
            return Aggregate(AggregateType.SHIPMENT, shipment_id)
        case (
            CarrierInboxStoredV1(carrier_account_id=carrier_account_id)
            | CarrierEventUnmatchedV1(carrier_account_id=carrier_account_id)
            | CarrierInvoiceInboxStoredV1(carrier_account_id=carrier_account_id)
            | CarrierInvoiceLineReceivedV1(carrier_account_id=carrier_account_id)
        ):
            return Aggregate(AggregateType.CARRIER_ACCOUNT, carrier_account_id)
        case (
            ShopInboxStoredV1(shop_app_id=app_id)
            | ShopNoticeUnmatchedV1(shop_app_id=app_id)
            | ShopRedactionAskedV1(shop_app_id=app_id)
        ):
            return Aggregate(AggregateType.SHOP_APP, app_id)
        case (
            ShopConnectedV1(shop_connection_id=connection_id)
            | ShopUninstalledV1(shop_connection_id=connection_id)
            | ShopAccessDueV1(shop_connection_id=connection_id)
            | ShopAccessDoubtedV1(shop_connection_id=connection_id)
            | ShopStockUnmatchedV2(shop_connection_id=connection_id)
            | CatalogRunDueV1(shop_connection_id=connection_id)
        ):
            return Aggregate(AggregateType.SHOP_CONNECTION, connection_id)
        case (
            ProductDoubtedV1(product_id=product_id)
            | ProductVariantsAddedV1(product_id=product_id)
        ):
            return Aggregate(AggregateType.PRODUCT, product_id)
        case CatalogPageDueV1(catalog_run_id=run_id):
            return Aggregate(AggregateType.CATALOG_RUN, run_id)
        case (
            MerchantPayoutPaidV1(payout_id=payout_id)
            | MerchantPayoutApprovedV1(payout_id=payout_id)
            | PayoutFundingDueV1(payout_id=payout_id)
            | PayoutConversionWantedV1(payout_id=payout_id)
            | PayoutConversionDoubtedV1(payout_id=payout_id)
            | PayoutConversionPollDueV1(payout_id=payout_id)
            | PayoutConversionEndedV1(payout_id=payout_id)
            | MerchantPayoutFailedV1(payout_id=payout_id)
            | MerchantPayoutReturnedV1(payout_id=payout_id)
            | PayoutInstructionMadeV1(payout_id=payout_id)
            | PayoutInstructionDoubtedV1(payout_id=payout_id)
            | PayoutPollDueV1(payout_id=payout_id)
            | RailEventReceivedV1(payout_id=payout_id)
            | BankShowedTransferV1(payout_id=payout_id)
            | BankShowedConversionV1(payout_id=payout_id)
        ):
            return Aggregate(AggregateType.MERCHANT_PAYOUT, payout_id)
        case (
            RailInboxStoredV1(rail_account_id=rail_account_id)
            | RailMovementNamedV1(rail_account_id=rail_account_id)
        ):
            return Aggregate(AggregateType.RAIL_ACCOUNT, rail_account_id)
        case (
            MerchantPayoutDueV1(merchant_id=merchant_id)
            | MerchantPayoutWithdrawnV1(merchant_id=merchant_id)
        ):
            return Aggregate(AggregateType.MERCHANT, merchant_id)
        case CartExpiryDueV1(cart_id=cart_id):
            return Aggregate(AggregateType.CART, cart_id)
        case (
            HostLookDueV1(merchant_host_id=host_id)
            | HostDoubtedV1(merchant_host_id=host_id)
        ):
            return Aggregate(AggregateType.MERCHANT_HOST, host_id)


def decode(
    message_type: MessageType, schema_version: int, payload: bytes
) -> Fact | UndecodableFact[MessageType]:
    """Bytes from the outbox back into the record they were written from.
    Of each type only its newest version is still in flight."""
    newest = 1
    if message_type in (
        MessageType.CARRIER_EVENT_RECEIVED,
        MessageType.SHOP_STOCK_UNMATCHED,
    ):
        newest = 2
    if schema_version != newest:
        return UndecodableFact(
            message_type=message_type,
            schema_version=schema_version,
            reason="unknown_version",
            detail="",
        )
    decoded: Fact | str
    match message_type:
        case MessageType.PROBE_STARTED:
            decoded = decode_payload(payload, ProbeStartedV1)
        case MessageType.PROBE_ECHOED:
            decoded = decode_payload(payload, ProbeEchoedV1)
        case MessageType.DUTY_RATE_NEEDED:
            decoded = decode_payload(payload, DutyRateNeededV1)
        case MessageType.DUTY_RATE_FOUND:
            decoded = decode_payload(payload, DutyRateFoundV1)
        case MessageType.DUTY_RATE_UNKNOWN_CODE:
            decoded = decode_payload(payload, DutyRateUnknownCodeV1)
        case MessageType.DUTY_RATE_NEEDS_PERSON:
            decoded = decode_payload(payload, DutyRateNeedsPersonV1)
        case MessageType.DUTY_RATE_DISAGREED:
            decoded = decode_payload(payload, DutyRateDisagreedV1)
        case MessageType.SHIPPING_PRICE_NEEDED:
            decoded = decode_payload(payload, ShippingPriceNeededV1)
        case MessageType.SHIPPING_PRICE_FOUND:
            decoded = decode_payload(payload, ShippingPriceFoundV1)
        case MessageType.SHIPPING_PRICE_NOT_SERVED:
            decoded = decode_payload(payload, ShippingPriceNotServedV1)
        case MessageType.SHIPPING_PRICE_NEEDS_PERSON:
            decoded = decode_payload(payload, ShippingPriceNeedsPersonV1)
        case MessageType.CHECKOUT_SESSION_CREATED:
            decoded = decode_payload(payload, CheckoutSessionCreatedV1)
        case MessageType.QUOTE_REQUESTED:
            decoded = decode_payload(payload, QuoteRequestedV1)
        case MessageType.QUOTE_MADE:
            decoded = decode_payload(payload, QuoteMadeV1)
        case MessageType.QUOTE_REFUSED:
            decoded = decode_payload(payload, QuoteRefusedV1)
        case MessageType.QUOTE_INPUTS_ARRIVED:
            decoded = decode_payload(payload, QuoteInputsArrivedV1)
        case MessageType.CHECKOUT_SESSION_EXPIRY_DUE:
            decoded = decode_payload(payload, CheckoutSessionExpiryDueV1)
        case MessageType.CHECKOUT_SESSION_EXPIRED:
            decoded = decode_payload(payload, CheckoutSessionExpiredV1)
        case MessageType.CHECKOUT_DETAILS_ERASURE_DUE:
            decoded = decode_payload(payload, CheckoutDetailsErasureDueV1)
        case MessageType.PAYMENT_ATTEMPT_CREATED:
            decoded = decode_payload(payload, PaymentAttemptCreatedV1)
        case MessageType.PAYMENT_ACTION_REQUIRED:
            decoded = decode_payload(payload, PaymentActionRequiredV1)
        case MessageType.PAYMENT_AUTHORISED:
            decoded = decode_payload(payload, PaymentAuthorisedV1)
        case MessageType.PAYMENT_CAPTURED:
            decoded = decode_payload(payload, PaymentCapturedV1)
        case MessageType.PAYMENT_DECLINED:
            decoded = decode_payload(payload, PaymentDeclinedV1)
        case MessageType.PAYMENT_EXPIRED:
            decoded = decode_payload(payload, PaymentExpiredV1)
        case MessageType.PAYMENT_CANCELLED:
            decoded = decode_payload(payload, PaymentCancelledV1)
        case MessageType.PAYMENT_NEEDS_PERSON:
            decoded = decode_payload(payload, PaymentNeedsPersonV1)
        case MessageType.PAYMENT_CANCEL_WANTED:
            decoded = decode_payload(payload, PaymentCancelWantedV1)
        case MessageType.PAYMENT_POLL_DUE:
            decoded = decode_payload(payload, PaymentPollDueV1)
        case MessageType.PAYMENT_ABANDON_DUE:
            decoded = decode_payload(payload, PaymentAbandonDueV1)
        case MessageType.PAYMENT_EVENTS_WANTED:
            decoded = decode_payload(payload, PaymentEventsWantedV1)
        case MessageType.PSP_INBOX_STORED:
            decoded = decode_payload(payload, PspInboxStoredV1)
        case MessageType.PSP_EVENT_RECEIVED:
            decoded = decode_payload(payload, PspEventReceivedV1)
        case MessageType.CHECKOUT_SESSION_COMPLETED:
            decoded = decode_payload(payload, CheckoutSessionCompletedV1)
        case MessageType.ORDER_PAID:
            decoded = decode_payload(payload, OrderPaidV1)
        case MessageType.ORDER_CONFIRMATION_DUE:
            decoded = decode_payload(payload, OrderConfirmationDueV1)
        case MessageType.ORDER_CONFIRMATION_CONFIRMED:
            decoded = decode_payload(payload, OrderConfirmationConfirmedV1)
        case MessageType.ORDER_NOT_SENT:
            decoded = decode_payload(payload, OrderNotSentV1)
        case MessageType.ORDER_COPY_ASKED:
            decoded = decode_payload(payload, OrderCopyAskedV1)
        case MessageType.ORDER_COPY_CANCEL_WANTED:
            decoded = decode_payload(payload, OrderCopyCancelWantedV1)
        case MessageType.ORDER_COPY_MADE:
            decoded = decode_payload(payload, OrderCopyMadeV1)
        case MessageType.INVOICE_ISSUED:
            decoded = decode_payload(payload, InvoiceIssuedV1)
        case MessageType.PSP_SETTLEMENT_DUE:
            decoded = decode_payload(payload, PspSettlementDueV1)
        case MessageType.SETTLEMENT_LINE_RECEIVED:
            decoded = decode_payload(payload, SettlementLineReceivedV1)
        case MessageType.SETTLEMENT_PAYOUT_REPORTED:
            decoded = decode_payload(payload, SettlementPayoutReportedV1)
        case MessageType.BANK_STATEMENT_DUE:
            decoded = decode_payload(payload, BankStatementDueV1)
        case MessageType.BANK_INBOX_STORED:
            decoded = decode_payload(payload, BankInboxStoredV1)
        case MessageType.BANK_ENTRY_RECEIVED:
            decoded = decode_payload(payload, BankEntryReceivedV1)
        case MessageType.SHIPMENT_CREATED:
            decoded = decode_payload(payload, ShipmentCreatedV1)
        case MessageType.SHIPMENT_LABEL_BOOKED:
            decoded = decode_payload(payload, ShipmentLabelBookedV1)
        case MessageType.SHIPMENT_LABEL_FAILED:
            decoded = decode_payload(payload, ShipmentLabelFailedV1)
        case MessageType.SHIPMENT_NEEDS_PERSON:
            decoded = decode_payload(payload, ShipmentNeedsPersonV1)
        case MessageType.SHIPMENT_BOOKING_RETRIED:
            decoded = decode_payload(payload, ShipmentBookingRetriedV1)
        case MessageType.SHIPMENT_CANCEL_WANTED:
            decoded = decode_payload(payload, ShipmentCancelWantedV1)
        case MessageType.SHIPMENT_CANCELLED:
            decoded = decode_payload(payload, ShipmentCancelledV1)
        case MessageType.SHIPMENT_CANCEL_REFUSED:
            decoded = decode_payload(payload, ShipmentCancelRefusedV1)
        case MessageType.CARRIER_INBOX_STORED:
            decoded = decode_payload(payload, CarrierInboxStoredV1)
        case MessageType.CARRIER_EVENT_RECEIVED:
            decoded = decode_payload(payload, CarrierEventReceivedV2)
        case MessageType.CARRIER_EVENT_UNMATCHED:
            decoded = decode_payload(payload, CarrierEventUnmatchedV1)
        case MessageType.SHIPMENT_EVENTS_WANTED:
            decoded = decode_payload(payload, ShipmentEventsWantedV1)
        case MessageType.SHIPMENT_POLL_DUE:
            decoded = decode_payload(payload, ShipmentPollDueV1)
        case MessageType.SHIPMENT_PICKED_UP:
            decoded = decode_payload(payload, ShipmentPickedUpV1)
        case MessageType.SHIPMENT_HELD_AT_CUSTOMS:
            decoded = decode_payload(payload, ShipmentHeldAtCustomsV1)
        case MessageType.SHIPMENT_DELIVERED:
            decoded = decode_payload(payload, ShipmentDeliveredV1)
        case MessageType.SHIPMENT_DELIVERY_WITHDRAWN:
            decoded = decode_payload(payload, ShipmentDeliveryWithdrawnV1)
        case MessageType.SHIPMENT_RETURNING:
            decoded = decode_payload(payload, ShipmentReturningV1)
        case MessageType.SHIPMENT_RETURNED:
            decoded = decode_payload(payload, ShipmentReturnedV1)
        case MessageType.SHIPMENT_RETURN_WITHDRAWN:
            decoded = decode_payload(payload, ShipmentReturnWithdrawnV1)
        case MessageType.SHIPMENT_LOST:
            decoded = decode_payload(payload, ShipmentLostV1)
        case MessageType.SHIPMENT_DESTROYED:
            decoded = decode_payload(payload, ShipmentDestroyedV1)
        case MessageType.CARRIER_INVOICE_INBOX_STORED:
            decoded = decode_payload(payload, CarrierInvoiceInboxStoredV1)
        case MessageType.CARRIER_INVOICE_LINE_RECEIVED:
            decoded = decode_payload(payload, CarrierInvoiceLineReceivedV1)
        case MessageType.CARRIER_INVOICE_LINE_MATCHED:
            decoded = decode_payload(payload, CarrierInvoiceLineMatchedV1)
        case MessageType.PAYMENT_CAPTURED_AGAIN:
            decoded = decode_payload(payload, PaymentCapturedAgainV1)
        case MessageType.REFUND_REQUESTED:
            decoded = decode_payload(payload, RefundRequestedV1)
        case MessageType.REFUND_RETRIED:
            decoded = decode_payload(payload, RefundRetriedV1)
        case MessageType.REFUND_EVENT_RECEIVED:
            decoded = decode_payload(payload, RefundEventReceivedV1)
        case MessageType.REFUND_EVENTS_WANTED:
            decoded = decode_payload(payload, RefundEventsWantedV1)
        case MessageType.REFUND_POLL_DUE:
            decoded = decode_payload(payload, RefundPollDueV1)
        case MessageType.REFUND_SUCCEEDED:
            decoded = decode_payload(payload, RefundSucceededV1)
        case MessageType.REFUND_FAILED:
            decoded = decode_payload(payload, RefundFailedV1)
        case MessageType.REFUND_NEEDS_PERSON:
            decoded = decode_payload(payload, RefundNeedsPersonV1)
        case MessageType.REFUND_TRY_ENDED:
            decoded = decode_payload(payload, RefundTryEndedV1)
        case MessageType.PSP_DISPUTES_DUE:
            decoded = decode_payload(payload, PspDisputesDueV1)
        case MessageType.DISPUTE_EVENT_RECEIVED:
            decoded = decode_payload(payload, DisputeEventReceivedV1)
        case MessageType.DISPUTE_EVENTS_WANTED:
            decoded = decode_payload(payload, DisputeEventsWantedV1)
        case MessageType.DISPUTE_POLL_DUE:
            decoded = decode_payload(payload, DisputePollDueV1)
        case MessageType.DISPUTE_OPENED:
            decoded = decode_payload(payload, DisputeOpenedV1)
        case MessageType.DISPUTE_FUNDS_MOVED:
            decoded = decode_payload(payload, DisputeFundsMovedV1)
        case MessageType.DISPUTE_ENDED:
            decoded = decode_payload(payload, DisputeEndedV1)
        case MessageType.DISPUTE_ANSWER_DECIDED:
            decoded = decode_payload(payload, DisputeAnswerDecidedV1)
        case MessageType.CREDIT_NOTE_ISSUED:
            decoded = decode_payload(payload, CreditNoteIssuedV1)
        case MessageType.RETURN_REQUESTED:
            decoded = decode_payload(payload, ReturnRequestedV1)
        case MessageType.RETURN_APPROVED:
            decoded = decode_payload(payload, ReturnApprovedV1)
        case MessageType.RETURN_REJECTED:
            decoded = decode_payload(payload, ReturnRejectedV1)
        case MessageType.RETURN_SENT:
            decoded = decode_payload(payload, ReturnSentV1)
        case MessageType.RETURN_REFUND_DUE:
            decoded = decode_payload(payload, ReturnRefundDueV1)
        case MessageType.RETURN_CLOSE_DUE:
            decoded = decode_payload(payload, ReturnCloseDueV1)
        case MessageType.RETURN_CLOSED:
            decoded = decode_payload(payload, ReturnClosedV1)
        case MessageType.RETURN_REOPENED:
            decoded = decode_payload(payload, ReturnReopenedV1)
        case MessageType.SHOP_INBOX_STORED:
            decoded = decode_payload(payload, ShopInboxStoredV1)
        case MessageType.SHOP_NOTICE_UNMATCHED:
            decoded = decode_payload(payload, ShopNoticeUnmatchedV1)
        case MessageType.SHOP_UNINSTALLED:
            decoded = decode_payload(payload, ShopUninstalledV1)
        case MessageType.SHOP_REDACTION_ASKED:
            decoded = decode_payload(payload, ShopRedactionAskedV1)
        case MessageType.SHOP_CONNECTED:
            decoded = decode_payload(payload, ShopConnectedV1)
        case MessageType.SHOP_ACCESS_DUE:
            decoded = decode_payload(payload, ShopAccessDueV1)
        case MessageType.SHOP_ACCESS_DOUBTED:
            decoded = decode_payload(payload, ShopAccessDoubtedV1)
        case MessageType.PRODUCT_DOUBTED:
            decoded = decode_payload(payload, ProductDoubtedV1)
        case MessageType.PRODUCT_VARIANTS_ADDED:
            decoded = decode_payload(payload, ProductVariantsAddedV1)
        case MessageType.SHOP_STOCK_UNMATCHED:
            decoded = decode_payload(payload, ShopStockUnmatchedV2)
        case MessageType.CATALOG_PAGE_DUE:
            decoded = decode_payload(payload, CatalogPageDueV1)
        case MessageType.CATALOG_RUN_DUE:
            decoded = decode_payload(payload, CatalogRunDueV1)
        case MessageType.MERCHANT_PAYOUT_DUE:
            decoded = decode_payload(payload, MerchantPayoutDueV1)
        case MessageType.MERCHANT_PAYOUT_WITHDRAWN:
            decoded = decode_payload(payload, MerchantPayoutWithdrawnV1)
        case MessageType.MERCHANT_PAYOUT_APPROVED:
            decoded = decode_payload(payload, MerchantPayoutApprovedV1)
        case MessageType.PAYOUT_FUNDING_DUE:
            decoded = decode_payload(payload, PayoutFundingDueV1)
        case MessageType.PAYOUT_CONVERSION_WANTED:
            decoded = decode_payload(payload, PayoutConversionWantedV1)
        case MessageType.PAYOUT_CONVERSION_DOUBTED:
            decoded = decode_payload(payload, PayoutConversionDoubtedV1)
        case MessageType.PAYOUT_CONVERSION_POLL_DUE:
            decoded = decode_payload(payload, PayoutConversionPollDueV1)
        case MessageType.PAYOUT_CONVERSION_ENDED:
            decoded = decode_payload(payload, PayoutConversionEndedV1)
        case MessageType.MERCHANT_PAYOUT_PAID:
            decoded = decode_payload(payload, MerchantPayoutPaidV1)
        case MessageType.MERCHANT_PAYOUT_FAILED:
            decoded = decode_payload(payload, MerchantPayoutFailedV1)
        case MessageType.MERCHANT_PAYOUT_RETURNED:
            decoded = decode_payload(payload, MerchantPayoutReturnedV1)
        case MessageType.PAYOUT_INSTRUCTION_MADE:
            decoded = decode_payload(payload, PayoutInstructionMadeV1)
        case MessageType.PAYOUT_INSTRUCTION_DOUBTED:
            decoded = decode_payload(payload, PayoutInstructionDoubtedV1)
        case MessageType.PAYOUT_POLL_DUE:
            decoded = decode_payload(payload, PayoutPollDueV1)
        case MessageType.RAIL_INBOX_STORED:
            decoded = decode_payload(payload, RailInboxStoredV1)
        case MessageType.RAIL_EVENT_RECEIVED:
            decoded = decode_payload(payload, RailEventReceivedV1)
        case MessageType.RAIL_MOVEMENT_NAMED:
            decoded = decode_payload(payload, RailMovementNamedV1)
        case MessageType.BANK_SHOWED_TRANSFER:
            decoded = decode_payload(payload, BankShowedTransferV1)
        case MessageType.BANK_SHOWED_CONVERSION:
            decoded = decode_payload(payload, BankShowedConversionV1)
        case MessageType.CART_EXPIRY_DUE:
            decoded = decode_payload(payload, CartExpiryDueV1)
        case MessageType.HOST_LOOK_DUE:
            decoded = decode_payload(payload, HostLookDueV1)
        case MessageType.HOST_DOUBTED:
            decoded = decode_payload(payload, HostDoubtedV1)
    if isinstance(decoded, str):
        return UndecodableFact(
            message_type=message_type,
            schema_version=schema_version,
            reason="invalid_payload",
            detail=decoded,
        )
    return decoded
