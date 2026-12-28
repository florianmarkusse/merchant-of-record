from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from mor.messaging.facts import MessageType


class ConsumerName(StrEnum):
    """Matches the `consumer_name` enum type."""

    PROBE_ECHO = "probe_echo"
    PROBE_FINISH = "probe_finish"
    DUTY_RATE_ASK = "duty_rate_ask"
    SHIPPING_PRICE_ASK = "shipping_price_ask"
    QUOTE_WAIT_NOTIFY = "quote_wait_notify"
    QUOTE_BUILD = "quote_build"
    CHECKOUT_SESSION_EXPIRE = "checkout_session_expire"
    PSP_PAYMENT_CREATE = "psp_payment_create"
    PSP_PAYMENT_CAPTURE = "psp_payment_capture"
    PSP_PAYMENT_CANCEL = "psp_payment_cancel"
    PSP_PAYMENT_ABANDON = "psp_payment_abandon"
    PSP_PAYMENT_POLL = "psp_payment_poll"
    PSP_PAYMENT_FETCH = "psp_payment_fetch"
    PSP_INBOX_DECODE = "psp_inbox_decode"
    PAYMENT_EVENT_APPLY = "payment_event_apply"
    ORDER_CREATE = "order_create"
    ORDER_CONFIRMATION_EXPIRE = "order_confirmation_expire"
    INVOICE_ISSUE = "invoice_issue"
    SESSION_PAYMENT_ENDED = "session_payment_ended"
    PSP_SETTLEMENT_FETCH = "psp_settlement_fetch"
    SETTLEMENT_LINE_BOOK = "settlement_line_book"
    SETTLEMENT_PAYOUT_BOOK = "settlement_payout_book"
    SETTLEMENT_PAYOUT_RECONCILE = "settlement_payout_reconcile"
    BANK_STATEMENT_FETCH = "bank_statement_fetch"
    BANK_INBOX_DECODE = "bank_inbox_decode"
    BANK_ENTRY_MATCH = "bank_entry_match"
    SHIPMENT_CREATE = "shipment_create"
    CARRIER_BOOK = "carrier_book"
    CARRIER_INBOX_DECODE = "carrier_inbox_decode"
    CARRIER_EVENT_MATCH = "carrier_event_match"
    SHIPMENT_EVENT_APPLY = "shipment_event_apply"
    SHIPMENT_TRACKING_START = "shipment_tracking_start"
    CARRIER_POLL = "carrier_poll"
    CARRIER_CANCEL = "carrier_cancel"
    SHIPMENT_CANCEL_REFUND = "shipment_cancel_refund"
    CARRIER_INVOICE_DECODE = "carrier_invoice_decode"
    CARRIER_INVOICE_LINE_MATCH = "carrier_invoice_line_match"
    REFUND_SECOND_CAPTURE = "refund_second_capture"
    PSP_REFUND_CREATE = "psp_refund_create"
    PSP_REFUND_POLL = "psp_refund_poll"
    REFUND_EVENT_APPLY = "refund_event_apply"
    CREDIT_NOTE_ISSUE = "credit_note_issue"
    RETURN_LABEL_CREATE = "return_label_create"
    RETURN_REFUND = "return_refund"
    RETURN_SEND_BY = "return_send_by"
    RETURN_CLOSE = "return_close"
    SHOP_INBOX_DECODE = "shop_inbox_decode"
    SHOP_NOTICE_MATCH = "shop_notice_match"
    SHOP_ACCESS_RENEW = "shop_access_renew"
    SHOP_REDACT = "shop_redact"
    SHOP_PRODUCT_READ = "shop_product_read"
    SHOP_STOCK_MATCH = "shop_stock_match"
    CATALOG_PAGE_READ = "catalog_page_read"
    CATALOG_RUN_START = "catalog_run_start"
    SHOP_BRAND_READ = "shop_brand_read"
    MERCHANT_PAYOUT_RUN = "merchant_payout_run"
    PAYOUT_FUND = "payout_fund"
    RAIL_CONVERT = "rail_convert"
    RAIL_TRANSFER_CREATE = "rail_transfer_create"
    RAIL_TRANSFER_POLL = "rail_transfer_poll"
    RAIL_INBOX_DECODE = "rail_inbox_decode"
    RAIL_EVENT_APPLY = "rail_event_apply"
    CART_EXPIRE = "cart_expire"
    PSP_DISPUTE_LIST = "psp_dispute_list"
    PSP_DISPUTE_POLL = "psp_dispute_poll"
    DISPUTE_EVENT_APPLY = "dispute_event_apply"
    DISPUTE_REFUNDS_RESUME = "dispute_refunds_resume"
    PSP_DISPUTE_ANSWER = "psp_dispute_answer"


# The two kinds, as types: the worker hands `handle` only a local consumer
# and `prepare` only an effect one (design-architecture §5). A new consumer
# joins one of them and `consumer_kind`.
type LocalConsumer = Literal[
    ConsumerName.PROBE_ECHO,
    ConsumerName.PROBE_FINISH,
    ConsumerName.QUOTE_WAIT_NOTIFY,
    ConsumerName.QUOTE_BUILD,
    ConsumerName.CHECKOUT_SESSION_EXPIRE,
    ConsumerName.PSP_INBOX_DECODE,
    ConsumerName.PAYMENT_EVENT_APPLY,
    ConsumerName.ORDER_CREATE,
    ConsumerName.ORDER_CONFIRMATION_EXPIRE,
    ConsumerName.INVOICE_ISSUE,
    ConsumerName.SESSION_PAYMENT_ENDED,
    ConsumerName.SETTLEMENT_LINE_BOOK,
    ConsumerName.SETTLEMENT_PAYOUT_BOOK,
    ConsumerName.SETTLEMENT_PAYOUT_RECONCILE,
    ConsumerName.BANK_INBOX_DECODE,
    ConsumerName.BANK_ENTRY_MATCH,
    ConsumerName.SHIPMENT_CREATE,
    ConsumerName.CARRIER_INBOX_DECODE,
    ConsumerName.CARRIER_EVENT_MATCH,
    ConsumerName.SHIPMENT_EVENT_APPLY,
    ConsumerName.SHIPMENT_TRACKING_START,
    ConsumerName.SHIPMENT_CANCEL_REFUND,
    ConsumerName.CARRIER_INVOICE_DECODE,
    ConsumerName.CARRIER_INVOICE_LINE_MATCH,
    ConsumerName.REFUND_SECOND_CAPTURE,
    ConsumerName.REFUND_EVENT_APPLY,
    ConsumerName.CREDIT_NOTE_ISSUE,
    ConsumerName.DISPUTE_EVENT_APPLY,
    ConsumerName.DISPUTE_REFUNDS_RESUME,
    ConsumerName.RETURN_LABEL_CREATE,
    ConsumerName.RETURN_REFUND,
    ConsumerName.RETURN_SEND_BY,
    ConsumerName.RETURN_CLOSE,
    ConsumerName.SHOP_INBOX_DECODE,
    ConsumerName.SHOP_NOTICE_MATCH,
    ConsumerName.SHOP_REDACT,
    ConsumerName.SHOP_STOCK_MATCH,
    ConsumerName.CATALOG_RUN_START,
    ConsumerName.MERCHANT_PAYOUT_RUN,
    ConsumerName.RAIL_INBOX_DECODE,
    ConsumerName.RAIL_EVENT_APPLY,
    ConsumerName.CART_EXPIRE,
]
type EffectConsumer = Literal[
    ConsumerName.DUTY_RATE_ASK,
    ConsumerName.SHIPPING_PRICE_ASK,
    ConsumerName.PSP_PAYMENT_CREATE,
    ConsumerName.PSP_PAYMENT_CAPTURE,
    ConsumerName.PSP_PAYMENT_CANCEL,
    ConsumerName.PSP_PAYMENT_ABANDON,
    ConsumerName.PSP_PAYMENT_POLL,
    ConsumerName.PSP_PAYMENT_FETCH,
    ConsumerName.PSP_SETTLEMENT_FETCH,
    ConsumerName.BANK_STATEMENT_FETCH,
    ConsumerName.CARRIER_BOOK,
    ConsumerName.CARRIER_POLL,
    ConsumerName.CARRIER_CANCEL,
    ConsumerName.PSP_REFUND_CREATE,
    ConsumerName.PSP_REFUND_POLL,
    ConsumerName.PSP_DISPUTE_LIST,
    ConsumerName.PSP_DISPUTE_POLL,
    ConsumerName.PSP_DISPUTE_ANSWER,
    ConsumerName.SHOP_ACCESS_RENEW,
    ConsumerName.SHOP_PRODUCT_READ,
    ConsumerName.CATALOG_PAGE_READ,
    ConsumerName.SHOP_BRAND_READ,
    ConsumerName.PAYOUT_FUND,
    ConsumerName.RAIL_CONVERT,
    ConsumerName.RAIL_TRANSFER_CREATE,
    ConsumerName.RAIL_TRANSFER_POLL,
]


@dataclass(frozen=True)
class Local:
    """One transaction, no outside call."""

    consumer: LocalConsumer


@dataclass(frozen=True)
class Effect:
    """Prepare, call the outside, complete: each step its own commit."""

    consumer: EffectConsumer


def consumers_for(message_type: MessageType) -> tuple[ConsumerName, ...]:
    """The one table of which consumers get which fact. A delivery row is
    written for each when the fact is appended. A fact with no consumer is
    kept as a record of what happened and delivered to nobody."""
    match message_type:
        case MessageType.PROBE_STARTED:
            return (ConsumerName.PROBE_ECHO,)
        case MessageType.PROBE_ECHOED:
            return (ConsumerName.PROBE_FINISH,)
        case MessageType.DUTY_RATE_NEEDED:
            return (ConsumerName.DUTY_RATE_ASK,)
        case MessageType.SHIPPING_PRICE_NEEDED:
            return (ConsumerName.SHIPPING_PRICE_ASK,)
        # A finished lookup tells the sessions waiting on it (4d-2).
        case (
            MessageType.DUTY_RATE_FOUND
            | MessageType.DUTY_RATE_UNKNOWN_CODE
            | MessageType.DUTY_RATE_NEEDS_PERSON
            | MessageType.SHIPPING_PRICE_FOUND
            | MessageType.SHIPPING_PRICE_NOT_SERVED
            | MessageType.SHIPPING_PRICE_NEEDS_PERSON
        ):
            return (ConsumerName.QUOTE_WAIT_NOTIFY,)
        case MessageType.QUOTE_INPUTS_ARRIVED:
            return (ConsumerName.QUOTE_BUILD,)
        case MessageType.CHECKOUT_SESSION_EXPIRY_DUE:
            return (ConsumerName.CHECKOUT_SESSION_EXPIRE,)
        # Payments (docs/design-payments.md §4).
        case MessageType.PAYMENT_ATTEMPT_CREATED:
            return (ConsumerName.PSP_PAYMENT_CREATE,)
        case MessageType.PAYMENT_AUTHORISED:
            return (ConsumerName.PSP_PAYMENT_CAPTURE,)
        case MessageType.PAYMENT_CANCEL_WANTED:
            return (ConsumerName.PSP_PAYMENT_CANCEL,)
        case MessageType.PAYMENT_POLL_DUE:
            return (ConsumerName.PSP_PAYMENT_POLL,)
        case MessageType.PAYMENT_ABANDON_DUE:
            return (ConsumerName.PSP_PAYMENT_ABANDON,)
        # Its own consumer from when deliveries ran in order and a poll
        # scheduled for later held it back. Folding it into
        # psp_payment_poll would retire a `consumer_name` value for no
        # gain, so it stays.
        case MessageType.PAYMENT_EVENTS_WANTED:
            return (ConsumerName.PSP_PAYMENT_FETCH,)
        case MessageType.PSP_INBOX_STORED:
            return (ConsumerName.PSP_INBOX_DECODE,)
        case MessageType.PSP_EVENT_RECEIVED:
            return (ConsumerName.PAYMENT_EVENT_APPLY,)
        case MessageType.PAYMENT_CAPTURED:
            return (ConsumerName.ORDER_CREATE,)
        # A settled line waiting for its order is booked once the order
        # exists, or becomes an exception once its payment ended otherwise
        # (docs/design-payments.md §7).
        # A paid order is invoiced and shipped (docs/design-shipments.md §6).
        case MessageType.ORDER_PAID:
            return (
                ConsumerName.INVOICE_ISSUE,
                ConsumerName.SETTLEMENT_LINE_BOOK,
                ConsumerName.SHIPMENT_CREATE,
            )
        # One that waits for its merchant is shipped once confirmed
        # (docs/design-storefront.md §7).
        case MessageType.ORDER_CONFIRMATION_CONFIRMED:
            return (ConsumerName.SHIPMENT_CREATE,)
        case MessageType.ORDER_CONFIRMATION_DUE:
            return (ConsumerName.ORDER_CONFIRMATION_EXPIRE,)
        case (
            MessageType.PAYMENT_DECLINED
            | MessageType.PAYMENT_EXPIRED
            | MessageType.PAYMENT_CANCELLED
        ):
            return (
                ConsumerName.SESSION_PAYMENT_ENDED,
                ConsumerName.SETTLEMENT_LINE_BOOK,
            )
        case MessageType.PAYMENT_NEEDS_PERSON:
            return (ConsumerName.SETTLEMENT_LINE_BOOK,)
        # Money taken that makes no order goes back (docs/design-refunds.md §5).
        case MessageType.PAYMENT_CAPTURED_AGAIN:
            return (
                ConsumerName.REFUND_SECOND_CAPTURE,
                ConsumerName.SETTLEMENT_LINE_BOOK,
            )
        # A refund and its order's invoice come in either order: each runs the
        # credit note (docs/design-refunds.md §6).
        case MessageType.REFUND_REQUESTED:
            return (ConsumerName.PSP_REFUND_CREATE, ConsumerName.CREDIT_NOTE_ISSUE)
        case MessageType.INVOICE_ISSUED:
            return (ConsumerName.CREDIT_NOTE_ISSUE,)
        case MessageType.REFUND_RETRIED:
            return (ConsumerName.PSP_REFUND_CREATE,)
        # A settled line of the try may wait for it (docs/design-refunds.md §5).
        case MessageType.REFUND_TRY_ENDED:
            return (ConsumerName.SETTLEMENT_LINE_BOOK,)
        case MessageType.REFUND_POLL_DUE | MessageType.REFUND_EVENTS_WANTED:
            return (ConsumerName.PSP_REFUND_POLL,)
        case MessageType.REFUND_EVENT_RECEIVED:
            return (ConsumerName.REFUND_EVENT_APPLY,)
        # Disputes (docs/design-disputes.md §2). A settled line may wait for the news
        # that its money moved, and a refund for the dispute's end.
        case MessageType.PSP_DISPUTES_DUE:
            return (ConsumerName.PSP_DISPUTE_LIST,)
        case MessageType.DISPUTE_EVENTS_WANTED | MessageType.DISPUTE_POLL_DUE:
            return (ConsumerName.PSP_DISPUTE_POLL,)
        case MessageType.DISPUTE_EVENT_RECEIVED:
            return (ConsumerName.DISPUTE_EVENT_APPLY,)
        case MessageType.DISPUTE_FUNDS_MOVED:
            return (ConsumerName.SETTLEMENT_LINE_BOOK,)
        case MessageType.DISPUTE_ENDED:
            return (ConsumerName.DISPUTE_REFUNDS_RESUME,)
        case MessageType.DISPUTE_ANSWER_DECIDED:
            return (ConsumerName.PSP_DISPUTE_ANSWER,)
        case MessageType.PSP_SETTLEMENT_DUE:
            return (ConsumerName.PSP_SETTLEMENT_FETCH,)
        # A line and its payout arrive in any order; each runs the payout's
        # reconciliation (docs/design-payments.md §7).
        case MessageType.SETTLEMENT_LINE_RECEIVED:
            return (
                ConsumerName.SETTLEMENT_LINE_BOOK,
                ConsumerName.SETTLEMENT_PAYOUT_RECONCILE,
            )
        # A payout may be reported after its credit is read: it runs the
        # bank match too (docs/design-payments.md §7, the bank statement).
        case MessageType.SETTLEMENT_PAYOUT_REPORTED:
            return (
                ConsumerName.SETTLEMENT_PAYOUT_BOOK,
                ConsumerName.SETTLEMENT_PAYOUT_RECONCILE,
                ConsumerName.BANK_ENTRY_MATCH,
            )
        case MessageType.BANK_STATEMENT_DUE:
            return (ConsumerName.BANK_STATEMENT_FETCH,)
        case MessageType.BANK_INBOX_STORED:
            return (ConsumerName.BANK_INBOX_DECODE,)
        # Our bank may show what a rail did under the rail's own id, before the rail
        # tells it to us (docs/design-payouts.md §10): both run the match.
        case MessageType.BANK_ENTRY_RECEIVED | MessageType.RAIL_MOVEMENT_NAMED:
            return (ConsumerName.BANK_ENTRY_MATCH,)
        case MessageType.SHIPMENT_CREATED | MessageType.SHIPMENT_BOOKING_RETRIED:
            return (ConsumerName.CARRIER_BOOK,)
        case MessageType.CARRIER_INBOX_STORED:
            return (ConsumerName.CARRIER_INBOX_DECODE,)
        # An event may name a label before we know it is ours: the stored
        # event and the label each run the match (docs/design-shipments.md §7).
        case MessageType.CARRIER_EVENT_UNMATCHED:
            return (ConsumerName.CARRIER_EVENT_MATCH,)
        # So may a line of the carrier's bill (docs/design-carrier-invoices.md §5).
        case MessageType.SHIPMENT_LABEL_BOOKED:
            return (
                ConsumerName.CARRIER_EVENT_MATCH,
                ConsumerName.SHIPMENT_TRACKING_START,
                ConsumerName.CARRIER_INVOICE_LINE_MATCH,
                ConsumerName.RETURN_SEND_BY,
            )
        # Cancelling an order (docs/design-refunds.md §7). A bill's line for its
        # label waits for the carrier's answer, whichever it is.
        case MessageType.SHIPMENT_CANCEL_WANTED:
            return (ConsumerName.CARRIER_CANCEL,)
        case MessageType.SHIPMENT_CANCELLED:
            return (
                ConsumerName.SHIPMENT_CANCEL_REFUND,
                ConsumerName.CARRIER_INVOICE_LINE_MATCH,
            )
        case MessageType.SHIPMENT_CANCEL_REFUSED:
            return (ConsumerName.CARRIER_INVOICE_LINE_MATCH,)
        # Returns (docs/design-refunds.md §8). Their label is a shipment like any
        # other, so its facts reach them too.
        case MessageType.RETURN_APPROVED:
            return (ConsumerName.RETURN_LABEL_CREATE, ConsumerName.RETURN_REFUND)
        case (
            MessageType.RETURN_SENT
            | MessageType.RETURN_REFUND_DUE
            | MessageType.RETURN_REOPENED
            | MessageType.SHIPMENT_DELIVERED
        ):
            return (ConsumerName.RETURN_REFUND,)
        case MessageType.RETURN_CLOSE_DUE:
            return (ConsumerName.RETURN_CLOSE,)
        case MessageType.SHIPMENT_POLL_DUE | MessageType.SHIPMENT_EVENTS_WANTED:
            return (ConsumerName.CARRIER_POLL,)
        case MessageType.CARRIER_EVENT_RECEIVED:
            return (ConsumerName.SHIPMENT_EVENT_APPLY,)
        case MessageType.CARRIER_INVOICE_INBOX_STORED:
            return (ConsumerName.CARRIER_INVOICE_DECODE,)
        case MessageType.CARRIER_INVOICE_LINE_RECEIVED:
            return (ConsumerName.CARRIER_INVOICE_LINE_MATCH,)
        # Shops (docs/design-storefront.md §9). A notice may name a shop before it
        # is connected: the stored notice and the connection each run the match.
        case MessageType.SHOP_INBOX_STORED:
            return (ConsumerName.SHOP_INBOX_DECODE,)
        case MessageType.SHOP_NOTICE_UNMATCHED:
            return (ConsumerName.SHOP_NOTICE_MATCH,)
        case MessageType.SHOP_UNINSTALLED | MessageType.SHOP_REDACTION_ASKED:
            return (ConsumerName.SHOP_REDACT,)
        case MessageType.SHOP_CONNECTED:
            return (ConsumerName.SHOP_NOTICE_MATCH, ConsumerName.CATALOG_RUN_START)
        case MessageType.SHOP_ACCESS_DUE | MessageType.SHOP_ACCESS_DOUBTED:
            return (ConsumerName.SHOP_ACCESS_RENEW,)
        # A shop's products (docs/design-storefront.md §5). News of a variant's stock
        # may come before the variant: the kept news and the variant run the match.
        case MessageType.PRODUCT_DOUBTED:
            return (ConsumerName.SHOP_PRODUCT_READ,)
        case MessageType.SHOP_STOCK_UNMATCHED | MessageType.PRODUCT_VARIANTS_ADDED:
            return (ConsumerName.SHOP_STOCK_MATCH,)
        case MessageType.CATALOG_PAGE_DUE:
            return (ConsumerName.CATALOG_PAGE_READ, ConsumerName.SHOP_BRAND_READ)
        case MessageType.MERCHANT_PAYOUT_DUE | MessageType.MERCHANT_PAYOUT_WITHDRAWN:
            return (ConsumerName.MERCHANT_PAYOUT_RUN,)
        # An approved payout's money (docs/design-payouts.md §7): the two take turns
        # until the rail's account holds it.
        case (
            MessageType.MERCHANT_PAYOUT_APPROVED
            | MessageType.PAYOUT_FUNDING_DUE
            | MessageType.PAYOUT_CONVERSION_ENDED
        ):
            return (ConsumerName.PAYOUT_FUND,)
        case (
            MessageType.PAYOUT_CONVERSION_WANTED
            | MessageType.PAYOUT_CONVERSION_DOUBTED
            | MessageType.PAYOUT_CONVERSION_POLL_DUE
            | MessageType.BANK_SHOWED_CONVERSION
        ):
            return (ConsumerName.RAIL_CONVERT,)
        # A payout's transfers (docs/design-payouts.md §9).
        case (
            MessageType.PAYOUT_INSTRUCTION_MADE
            | MessageType.PAYOUT_INSTRUCTION_DOUBTED
            | MessageType.BANK_SHOWED_TRANSFER
        ):
            return (ConsumerName.RAIL_TRANSFER_CREATE,)
        case MessageType.PAYOUT_POLL_DUE:
            return (ConsumerName.RAIL_TRANSFER_POLL,)
        case MessageType.RAIL_INBOX_STORED:
            return (ConsumerName.RAIL_INBOX_DECODE,)
        case MessageType.RAIL_EVENT_RECEIVED:
            return (ConsumerName.RAIL_EVENT_APPLY,)
        case MessageType.CATALOG_RUN_DUE:
            return (ConsumerName.CATALOG_RUN_START,)
        case MessageType.CART_EXPIRY_DUE:
            return (ConsumerName.CART_EXPIRE,)
        case (
            MessageType.DUTY_RATE_DISAGREED
            # Records for now; payments (slice 5) and merchant webhooks
            # consume them.
            | MessageType.CHECKOUT_SESSION_CREATED
            | MessageType.QUOTE_REQUESTED
            | MessageType.QUOTE_MADE
            | MessageType.QUOTE_REFUSED
            | MessageType.CHECKOUT_SESSION_EXPIRED
            # Records for now: what the page shows. A person reads the
            # needs-person list; merchant webhooks and emails consume the
            # rest.
            | MessageType.PAYMENT_ACTION_REQUIRED
            | MessageType.CHECKOUT_SESSION_COMPLETED
            | MessageType.CREDIT_NOTE_ISSUED
            # Records for now: a person reads the failed and stuck ones on
            # the staff page.
            | MessageType.SHIPMENT_LABEL_FAILED
            | MessageType.SHIPMENT_NEEDS_PERSON
            # Records for now: the payout (slice 9) consumes those of deliveries,
            # merchant webhooks and emails the rest.
            | MessageType.SHIPMENT_PICKED_UP
            | MessageType.SHIPMENT_HELD_AT_CUSTOMS
            | MessageType.SHIPMENT_DELIVERY_WITHDRAWN
            | MessageType.SHIPMENT_RETURNING
            | MessageType.SHIPMENT_RETURNED
            | MessageType.SHIPMENT_RETURN_WITHDRAWN
            | MessageType.SHIPMENT_LOST
            | MessageType.SHIPMENT_DESTROYED
            # A record for now: the merchant's statement consumes it.
            | MessageType.CARRIER_INVOICE_LINE_MATCHED
            # Records for now: a person reads the failed and stuck ones, merchant
            # webhooks and emails consume the rest.
            | MessageType.REFUND_SUCCEEDED
            | MessageType.REFUND_FAILED
            | MessageType.REFUND_NEEDS_PERSON
            # Records for now, for merchant webhooks and emails.
            | MessageType.RETURN_REQUESTED
            | MessageType.RETURN_REJECTED
            | MessageType.RETURN_CLOSED
            # A record for now, for merchant webhooks.
            | MessageType.DISPUTE_OPENED
            # Records for now, for merchant webhooks and emails: staff read the payout.
            | MessageType.MERCHANT_PAYOUT_PAID
            | MessageType.MERCHANT_PAYOUT_FAILED
            | MessageType.MERCHANT_PAYOUT_RETURNED
        ):
            return ()


def consumer_kind(consumer: ConsumerName) -> Local | Effect:
    """The consumer, narrowed to its kind."""
    match consumer:
        case (
            ConsumerName.PROBE_ECHO
            | ConsumerName.PROBE_FINISH
            | ConsumerName.QUOTE_WAIT_NOTIFY
            | ConsumerName.QUOTE_BUILD
            | ConsumerName.CHECKOUT_SESSION_EXPIRE
            | ConsumerName.PSP_INBOX_DECODE
            | ConsumerName.PAYMENT_EVENT_APPLY
            | ConsumerName.ORDER_CREATE
            | ConsumerName.ORDER_CONFIRMATION_EXPIRE
            | ConsumerName.INVOICE_ISSUE
            | ConsumerName.SESSION_PAYMENT_ENDED
            | ConsumerName.SETTLEMENT_LINE_BOOK
            | ConsumerName.SETTLEMENT_PAYOUT_BOOK
            | ConsumerName.SETTLEMENT_PAYOUT_RECONCILE
            | ConsumerName.BANK_INBOX_DECODE
            | ConsumerName.BANK_ENTRY_MATCH
            | ConsumerName.SHIPMENT_CREATE
            | ConsumerName.CARRIER_INBOX_DECODE
            | ConsumerName.CARRIER_EVENT_MATCH
            | ConsumerName.SHIPMENT_EVENT_APPLY
            | ConsumerName.SHIPMENT_TRACKING_START
            | ConsumerName.SHIPMENT_CANCEL_REFUND
            | ConsumerName.CARRIER_INVOICE_DECODE
            | ConsumerName.CARRIER_INVOICE_LINE_MATCH
            | ConsumerName.REFUND_SECOND_CAPTURE
            | ConsumerName.REFUND_EVENT_APPLY
            | ConsumerName.CREDIT_NOTE_ISSUE
            | ConsumerName.DISPUTE_EVENT_APPLY
            | ConsumerName.DISPUTE_REFUNDS_RESUME
            | ConsumerName.RETURN_LABEL_CREATE
            | ConsumerName.RETURN_REFUND
            | ConsumerName.RETURN_SEND_BY
            | ConsumerName.RETURN_CLOSE
            | ConsumerName.SHOP_INBOX_DECODE
            | ConsumerName.SHOP_NOTICE_MATCH
            | ConsumerName.SHOP_REDACT
            | ConsumerName.SHOP_STOCK_MATCH
            | ConsumerName.CATALOG_RUN_START
            | ConsumerName.MERCHANT_PAYOUT_RUN
            | ConsumerName.RAIL_INBOX_DECODE
            | ConsumerName.RAIL_EVENT_APPLY
            | ConsumerName.CART_EXPIRE
        ):
            return Local(consumer)
        case (
            ConsumerName.DUTY_RATE_ASK
            | ConsumerName.SHIPPING_PRICE_ASK
            | ConsumerName.PSP_PAYMENT_CREATE
            | ConsumerName.PSP_PAYMENT_CAPTURE
            | ConsumerName.PSP_PAYMENT_CANCEL
            | ConsumerName.PSP_PAYMENT_ABANDON
            | ConsumerName.PSP_PAYMENT_POLL
            | ConsumerName.PSP_PAYMENT_FETCH
            | ConsumerName.PSP_SETTLEMENT_FETCH
            | ConsumerName.BANK_STATEMENT_FETCH
            | ConsumerName.CARRIER_BOOK
            | ConsumerName.CARRIER_POLL
            | ConsumerName.CARRIER_CANCEL
            | ConsumerName.PSP_REFUND_CREATE
            | ConsumerName.PSP_REFUND_POLL
            | ConsumerName.PSP_DISPUTE_LIST
            | ConsumerName.PSP_DISPUTE_POLL
            | ConsumerName.PSP_DISPUTE_ANSWER
            | ConsumerName.SHOP_ACCESS_RENEW
            | ConsumerName.SHOP_PRODUCT_READ
            | ConsumerName.CATALOG_PAGE_READ
            | ConsumerName.SHOP_BRAND_READ
            | ConsumerName.PAYOUT_FUND
            | ConsumerName.RAIL_CONVERT
            | ConsumerName.RAIL_TRANSFER_CREATE
            | ConsumerName.RAIL_TRANSFER_POLL
        ):
            return Effect(consumer)
