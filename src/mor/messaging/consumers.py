"""The table: each consumer is plain functions, picked by an exhaustive
`match` on its name. The kind is in the consumer's type
(`mor.messaging.routing`), so neither kind can be asked for the other's.

Each case narrows the fact to what the consumer needs (`expect`, or an
`isinstance` over the facts of a consumer that gets several, so that a
`match` after it lists them all), so consumer functions take ids and typed
facts, never `Fact`. An effect consumer is three steps run by `run_steps`
(design-messaging.md §6)."""

import random
from datetime import datetime

from messaging_kit.codec import WrongFact, expect
from messaging_kit.outcome import ConsumerOutcome, Deferred, Ran, Stale

import mor.bank.accounts
import mor.bank.fetch
import mor.bank.inbound
import mor.bank.matching
import mor.carrier_invoices.inbound
import mor.carrier_invoices.matching
import mor.carriers.prices
import mor.checkout.erasure
import mor.checkout.flow
import mor.disputes.answering
import mor.disputes.inbound
import mor.disputes.polling
import mor.disputes.resuming
import mor.duties.lookups
import mor.hosts.flow
import mor.invoices.credit_notes
import mor.invoices.store
import mor.order_copies.flow
import mor.orders.confirming
import mor.orders.flow
import mor.payments.flow
import mor.payments.inbound
import mor.payouts.converting
import mor.payouts.funding
import mor.payouts.inbound
import mor.payouts.run
import mor.payouts.sending
import mor.probe.flow
import mor.refunds.flow
import mor.refunds.inbound
import mor.refunds.requests
import mor.returns.flow
import mor.settlement.dispute_lines
import mor.settlement.fetch
import mor.settlement.refund_lines
import mor.settlement.store
import mor.shipments.cancelling
import mor.shipments.flow
import mor.shipments.inbound
import mor.shipments.polling
import mor.shipments.tracking
import mor.shops.branding
import mor.shops.comparing
import mor.shops.forgetting
import mor.shops.inbound
import mor.shops.renewing
import mor.shops.syncing
import mor.storefront.carts
from mor.checkout.sessions import lock_session
from mor.config import Environment
from mor.db.connect import Connection
from mor.ids import BankAccountId
from mor.messaging.delivery import EffectRun, run_steps
from mor.messaging.facts import (
    BankEntryReceivedV1,
    BankInboxStoredV1,
    BankShowedConversionV1,
    BankShowedTransferV1,
    BankStatementDueV1,
    CarrierEventReceivedV2,
    CarrierEventUnmatchedV1,
    CarrierInboxStoredV1,
    CarrierInvoiceInboxStoredV1,
    CarrierInvoiceLineReceivedV1,
    CartExpiryDueV1,
    CatalogPageDueV1,
    CatalogRunDueV1,
    CheckoutDetailsErasureDueV1,
    CheckoutSessionExpiryDueV1,
    DisputeAnswerDecidedV1,
    DisputeEndedV1,
    DisputeEventReceivedV1,
    DisputeEventsWantedV1,
    DisputeFundsMovedV1,
    DisputePollDueV1,
    DutyRateFoundV1,
    DutyRateNeededV1,
    DutyRateNeedsPersonV1,
    DutyRateUnknownCodeV1,
    Fact,
    HostDoubtedV1,
    HostLookDueV1,
    InvoiceIssuedV1,
    MerchantPayoutApprovedV1,
    MerchantPayoutDueV1,
    MerchantPayoutWithdrawnV1,
    OrderConfirmationConfirmedV1,
    OrderConfirmationDueV1,
    OrderCopyAskedV1,
    OrderCopyCancelWantedV1,
    OrderCopyMadeV1,
    OrderNotSentV1,
    OrderPaidV1,
    PaymentAbandonDueV1,
    PaymentAttemptCreatedV1,
    PaymentAuthorisedV1,
    PaymentCancelledV1,
    PaymentCancelWantedV1,
    PaymentCapturedAgainV1,
    PaymentCapturedV1,
    PaymentDeclinedV1,
    PaymentEventsWantedV1,
    PaymentExpiredV1,
    PaymentNeedsPersonV1,
    PaymentPollDueV1,
    PayoutConversionDoubtedV1,
    PayoutConversionEndedV1,
    PayoutConversionPollDueV1,
    PayoutConversionWantedV1,
    PayoutFundingDueV1,
    PayoutInstructionDoubtedV1,
    PayoutInstructionMadeV1,
    PayoutPollDueV1,
    ProbeEchoedV1,
    ProbeStartedV1,
    ProductDoubtedV1,
    ProductVariantsAddedV1,
    PspDisputesDueV1,
    PspEventReceivedV1,
    PspInboxStoredV1,
    PspSettlementDueV1,
    QuoteInputsArrivedV1,
    RailEventReceivedV1,
    RailInboxStoredV1,
    RailMovementNamedV1,
    RefundEventReceivedV1,
    RefundEventsWantedV1,
    RefundPollDueV1,
    RefundRequestedV1,
    RefundRetriedV1,
    RefundTryEndedV1,
    ReturnApprovedV1,
    ReturnCloseDueV1,
    ReturnRefundDueV1,
    ReturnReopenedV1,
    ReturnSentV1,
    SettlementLineReceivedV1,
    SettlementPayoutReportedV1,
    ShipmentBookingRetriedV1,
    ShipmentCancelledV1,
    ShipmentCancelRefusedV1,
    ShipmentCancelWantedV1,
    ShipmentCreatedV1,
    ShipmentDeliveredV1,
    ShipmentEventsWantedV1,
    ShipmentLabelBookedV1,
    ShipmentPollDueV1,
    ShippingPriceFoundV1,
    ShippingPriceNeededV1,
    ShippingPriceNeedsPersonV1,
    ShippingPriceNotServedV1,
    ShopAccessDoubtedV1,
    ShopAccessDueV1,
    ShopConnectedV1,
    ShopInboxStoredV1,
    ShopNoticeUnmatchedV1,
    ShopRedactionAskedV1,
    ShopStockUnmatchedV2,
    ShopUninstalledV1,
)
from mor.messaging.routing import (
    ConsumerName,
    EffectConsumer,
    LocalConsumer,
)
from mor.orders.store import lock_order, order_by_attempt
from mor.payments.attempts import lock_attempt
from mor.payouts.settings import lock_payee
from mor.payouts.store import lock_payout
from mor.refunds.store import lock_refund, refund_order
from mor.returns.requests import lock_with_order
from mor.returns.store import lock_return
from mor.settlement.store import (
    AlreadyBooked,
    PendingDispute,
    PendingFor,
    PendingRefund,
    Unmatched,
)
from mor.shipments.records import OfReturn
from mor.shipments.store import lock_shipment, read_shipment


async def run_effect(
    run: EffectRun, consumer: EffectConsumer, fact: Fact
) -> Ran | Deferred:
    """An effect consumer's whole run, its delivery opened and its
    aggregate's advisory lock held by the worker."""
    match consumer:
        case ConsumerName.DUTY_RATE_ASK:
            lookup_id = expect(fact, DutyRateNeededV1).duty_lookup_id
            return await run_steps(
                run,
                lookup_id,
                prepare=mor.duties.lookups.prepare_ask,
                call=mor.duties.lookups.ask,
                complete=mor.duties.lookups.complete_ask,
            )
        case ConsumerName.SHIPPING_PRICE_ASK:
            lookup_id = expect(fact, ShippingPriceNeededV1).shipping_price_lookup_id
            return await run_steps(
                run,
                lookup_id,
                prepare=mor.carriers.prices.prepare_rate,
                call=mor.carriers.prices.ask_rate,
                complete=mor.carriers.prices.complete_rate,
            )
        case ConsumerName.PSP_PAYMENT_CREATE:
            attempt_id = expect(fact, PaymentAttemptCreatedV1).payment_attempt_id
            return await run_steps(
                run,
                attempt_id,
                prepare=mor.payments.flow.prepare_create,
                call=mor.payments.flow.send_create,
                complete=mor.payments.flow.complete_create,
            )
        case ConsumerName.PSP_PAYMENT_CAPTURE:
            attempt_id = expect(fact, PaymentAuthorisedV1).payment_attempt_id
            return await run_steps(
                run,
                attempt_id,
                prepare=mor.payments.flow.prepare_capture,
                call=mor.payments.flow.send_capture,
                complete=mor.payments.flow.complete_capture,
            )
        case ConsumerName.PSP_PAYMENT_CANCEL:
            attempt_id = expect(fact, PaymentCancelWantedV1).payment_attempt_id
            return await run_steps(
                run,
                attempt_id,
                prepare=mor.payments.flow.prepare_cancel,
                call=mor.payments.flow.send_cancel,
                complete=mor.payments.flow.complete_cancel,
            )
        case ConsumerName.PSP_PAYMENT_ABANDON:
            attempt_id = expect(fact, PaymentAbandonDueV1).payment_attempt_id
            return await run_steps(
                run,
                attempt_id,
                prepare=mor.payments.flow.prepare_abandon,
                call=mor.payments.flow.ask_how_it_stands,
                complete=mor.payments.flow.complete_abandon,
            )
        case ConsumerName.PSP_PAYMENT_POLL:
            attempt_id = expect(fact, PaymentPollDueV1).payment_attempt_id
            return await run_steps(
                run,
                attempt_id,
                prepare=mor.payments.flow.prepare_poll,
                call=mor.payments.flow.fetch_events,
                complete=mor.payments.flow.complete_poll,
            )
        case ConsumerName.PSP_PAYMENT_FETCH:
            attempt_id = expect(fact, PaymentEventsWantedV1).payment_attempt_id
            return await run_steps(
                run,
                attempt_id,
                prepare=mor.payments.flow.prepare_fetch,
                call=mor.payments.flow.fetch_events,
                complete=mor.payments.flow.complete_fetch,
            )
        case ConsumerName.PSP_SETTLEMENT_FETCH:
            account_id = expect(fact, PspSettlementDueV1).psp_account_id
            return await run_steps(
                run,
                account_id,
                prepare=mor.settlement.fetch.prepare_fetch,
                call=mor.settlement.fetch.read_settlement,
                complete=mor.settlement.fetch.complete_fetch,
            )
        case ConsumerName.BANK_STATEMENT_FETCH:
            bank_account_id = expect(fact, BankStatementDueV1).bank_account_id
            return await run_steps(
                run,
                bank_account_id,
                prepare=mor.bank.fetch.prepare_fetch,
                call=mor.bank.fetch.read_page,
                complete=mor.bank.fetch.complete_fetch,
            )
        case ConsumerName.CARRIER_BOOK:
            if not isinstance(fact, ShipmentCreatedV1 | ShipmentBookingRetriedV1):
                raise WrongFact(expected="carrier_book", actual=fact)
            return await run_steps(
                run,
                fact.shipment_id,
                prepare=mor.shipments.flow.prepare_book,
                call=mor.shipments.flow.call_carrier,
                complete=mor.shipments.flow.complete_book,
            )
        case ConsumerName.CARRIER_CANCEL:
            return await run_steps(
                run,
                expect(fact, ShipmentCancelWantedV1).shipment_id,
                prepare=mor.shipments.cancelling.prepare_cancel,
                call=mor.shipments.cancelling.call_cancel,
                complete=mor.shipments.cancelling.complete_cancel,
            )
        case ConsumerName.CARRIER_POLL:
            if not isinstance(fact, ShipmentPollDueV1 | ShipmentEventsWantedV1):
                raise WrongFact(expected="carrier_poll", actual=fact)
            return await run_steps(
                run,
                fact,
                prepare=mor.shipments.polling.prepare_poll,
                call=mor.shipments.polling.fetch_page,
                complete=mor.shipments.polling.complete_poll,
            )
        case ConsumerName.PSP_REFUND_CREATE:
            if not isinstance(fact, RefundRequestedV1 | RefundRetriedV1):
                raise WrongFact(expected="psp_refund_create", actual=fact)
            return await run_steps(
                run,
                fact.refund_id,
                prepare=mor.refunds.flow.prepare_create,
                call=mor.refunds.flow.send_create,
                complete=mor.refunds.flow.complete_create,
            )
        case ConsumerName.PSP_REFUND_POLL:
            if not isinstance(fact, RefundPollDueV1 | RefundEventsWantedV1):
                raise WrongFact(expected="psp_refund_poll", actual=fact)
            return await run_steps(
                run,
                fact,
                prepare=mor.refunds.flow.prepare_poll,
                call=mor.refunds.flow.fetch_page,
                complete=mor.refunds.flow.complete_poll,
            )
        case ConsumerName.PSP_DISPUTE_LIST:
            return await run_steps(
                run,
                expect(fact, PspDisputesDueV1).psp_account_id,
                prepare=mor.disputes.polling.prepare_list,
                call=mor.disputes.polling.fetch_list,
                complete=mor.disputes.polling.complete_list,
            )
        case ConsumerName.PSP_DISPUTE_POLL:
            if not isinstance(fact, DisputePollDueV1 | DisputeEventsWantedV1):
                raise WrongFact(expected="psp_dispute_poll", actual=fact)
            return await run_steps(
                run,
                fact,
                prepare=mor.disputes.polling.prepare_poll,
                call=mor.disputes.polling.fetch_page,
                complete=mor.disputes.polling.complete_poll,
            )
        case ConsumerName.PSP_DISPUTE_ANSWER:
            return await run_steps(
                run,
                expect(fact, DisputeAnswerDecidedV1),
                prepare=mor.disputes.answering.prepare_answer,
                call=mor.disputes.answering.send_answer,
                complete=mor.disputes.answering.complete_answer,
            )
        case ConsumerName.SHOP_ACCESS_RENEW:
            if not isinstance(fact, ShopAccessDueV1 | ShopAccessDoubtedV1):
                raise WrongFact(expected="shop_access_renew", actual=fact)
            return await run_steps(
                run,
                mor.shops.renewing.Renewal(fact, run.secret_keys),
                prepare=mor.shops.renewing.prepare_renew,
                call=mor.shops.renewing.ask_renew,
                complete=mor.shops.renewing.complete_renew,
            )
        case ConsumerName.SHOP_PRODUCT_READ:
            product_id = expect(fact, ProductDoubtedV1).product_id
            return await run_steps(
                run,
                mor.shops.syncing.Reading(product_id, run.secret_keys),
                prepare=mor.shops.syncing.prepare_read,
                call=mor.shops.syncing.ask_product,
                complete=mor.shops.syncing.complete_read,
            )
        case ConsumerName.SHOP_ORDER_COPY:
            if not isinstance(fact, OrderCopyAskedV1 | OrderCopyCancelWantedV1):
                raise WrongFact(expected="shop_order_copy", actual=fact)
            return await run_steps(
                run,
                mor.order_copies.flow.Copying(fact.order_copy_id, run.secret_keys),
                prepare=mor.order_copies.flow.prepare_copy,
                call=mor.order_copies.flow.call_shop,
                complete=mor.order_copies.flow.complete_copy,
            )
        case ConsumerName.HOST_LOOK:
            if not isinstance(fact, HostLookDueV1 | HostDoubtedV1):
                raise WrongFact(expected="host_look", actual=fact)
            return await run_steps(
                run,
                mor.hosts.flow.Looking(fact, run.look_at_host),
                prepare=mor.hosts.flow.prepare_look,
                call=mor.hosts.flow.call_look,
                complete=mor.hosts.flow.complete_look,
            )
        case ConsumerName.CATALOG_PAGE_READ:
            return await run_steps(
                run,
                mor.shops.comparing.PageWanted(
                    expect(fact, CatalogPageDueV1), run.secret_keys
                ),
                prepare=mor.shops.comparing.prepare_page,
                call=mor.shops.comparing.ask_page,
                complete=mor.shops.comparing.complete_page,
            )
        case ConsumerName.SHOP_BRAND_READ:
            return await run_steps(
                run,
                mor.shops.branding.BrandWanted(
                    expect(fact, CatalogPageDueV1), run.secret_keys
                ),
                prepare=mor.shops.branding.prepare_brand,
                call=mor.shops.branding.ask_brand,
                complete=mor.shops.branding.complete_brand,
            )
        case ConsumerName.PAYOUT_FUND:
            if not isinstance(
                fact,
                MerchantPayoutApprovedV1 | PayoutFundingDueV1 | PayoutConversionEndedV1,
            ):
                raise WrongFact(expected="payout_fund", actual=fact)
            return await run_steps(
                run,
                fact,
                prepare=mor.payouts.funding.prepare_fund,
                call=mor.payouts.funding.ask_balances,
                complete=mor.payouts.funding.complete_fund,
            )
        case ConsumerName.RAIL_CONVERT:
            if not isinstance(
                fact,
                PayoutConversionWantedV1
                | PayoutConversionDoubtedV1
                | PayoutConversionPollDueV1
                | BankShowedConversionV1,
            ):
                raise WrongFact(expected="rail_convert", actual=fact)
            return await run_steps(
                run,
                fact,
                prepare=mor.payouts.converting.prepare_convert,
                call=mor.payouts.converting.send_convert,
                complete=mor.payouts.converting.complete_convert,
            )
        case ConsumerName.RAIL_TRANSFER_CREATE:
            if not isinstance(
                fact,
                PayoutInstructionMadeV1
                | PayoutInstructionDoubtedV1
                | BankShowedTransferV1,
            ):
                raise WrongFact(expected="rail_transfer_create", actual=fact)
            return await run_steps(
                run,
                mor.payouts.sending.Sending(fact, run.secret_keys),
                prepare=mor.payouts.sending.prepare_create,
                call=mor.payouts.sending.send_create,
                complete=mor.payouts.sending.complete_create,
            )
        case ConsumerName.RAIL_TRANSFER_POLL:
            return await run_steps(
                run,
                expect(fact, PayoutPollDueV1),
                prepare=mor.payouts.sending.prepare_poll,
                call=mor.payouts.sending.fetch_transfer,
                complete=mor.payouts.sending.complete_poll,
            )


async def run_local(
    conn: Connection,
    consumer: LocalConsumer,
    fact: Fact,
    environment: Environment,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """A local consumer, in the worker's transaction, under the delivery's
    row lock. Each case locks the row the consumer changes before any of
    its code runs and hands it over (design-messaging.md §5), or
    says why it locks nothing. Never commits."""
    match consumer:
        case ConsumerName.PROBE_ECHO:
            probe_id = expect(fact, ProbeStartedV1).probe_id
            probe = await mor.probe.flow.lock_probe(conn, probe_id)
            return await mor.probe.flow.echo(conn, probe, now, rng)
        case ConsumerName.PROBE_FINISH:
            probe_id = expect(fact, ProbeEchoedV1).probe_id
            probe = await mor.probe.flow.lock_probe(conn, probe_id)
            return await mor.probe.flow.finish(conn, probe, now)
        case ConsumerName.QUOTE_WAIT_NOTIFY:
            # Locks nothing: it only appends a fact per waiting session,
            # which that session's own consumer decides under its lock.
            if not isinstance(
                fact,
                DutyRateFoundV1
                | DutyRateUnknownCodeV1
                | DutyRateNeedsPersonV1
                | ShippingPriceFoundV1
                | ShippingPriceNotServedV1
                | ShippingPriceNeedsPersonV1,
            ):
                raise WrongFact(expected="quote_wait_notify", actual=fact)
            return await mor.checkout.flow.notify_waiting(conn, fact, now, rng)
        case ConsumerName.QUOTE_BUILD:
            arrived = expect(fact, QuoteInputsArrivedV1)
            session = await lock_session(conn, arrived.checkout_session_id)
            return await mor.checkout.flow.build_waiting(
                conn, session, arrived, environment, now, rng
            )
        case ConsumerName.CHECKOUT_SESSION_EXPIRE:
            due = expect(fact, CheckoutSessionExpiryDueV1)
            session = await lock_session(conn, due.checkout_session_id)
            return await mor.checkout.flow.expire_session(conn, session, due, now, rng)
        case ConsumerName.CHECKOUT_DETAILS_ERASE:
            erasure_due = expect(fact, CheckoutDetailsErasureDueV1)
            session = await lock_session(conn, erasure_due.checkout_session_id)
            return await mor.checkout.erasure.erase_details(conn, session, now)
        case ConsumerName.PSP_INBOX_DECODE:
            # Locks nothing: reads its inbox row, which never changes; each
            # event's fact goes to a consumer that locks its attempt.
            stored_psp = expect(fact, PspInboxStoredV1)
            return await mor.payments.inbound.decode_inbox(conn, stored_psp, now, rng)
        case ConsumerName.PAYMENT_EVENT_APPLY:
            psp_event = expect(fact, PspEventReceivedV1)
            attempt = await lock_attempt(conn, psp_event.payment_attempt_id)
            return await mor.payments.inbound.apply_event(
                conn, attempt, psp_event, now, rng
            )
        case ConsumerName.ORDER_CREATE:
            captured = expect(fact, PaymentCapturedV1)
            session = await lock_session(conn, captured.checkout_session_id)
            assert session is not None, f"no session for {captured!r}"
            return await mor.orders.flow.create_order(conn, session, captured, now, rng)
        case ConsumerName.ORDER_CONFIRMATION_EXPIRE:
            order_id = expect(fact, OrderConfirmationDueV1).order_id
            waiting_order = await lock_order(conn, order_id)
            return await mor.orders.confirming.time_out(conn, waiting_order, now, rng)
        case ConsumerName.INVOICE_ISSUE:
            order_id = expect(fact, OrderPaidV1).order_id
            paid_order = await lock_order(conn, order_id)
            return await mor.invoices.store.issue_invoice(conn, paid_order, now, rng)
        case ConsumerName.SESSION_PAYMENT_ENDED:
            if not isinstance(
                fact, PaymentDeclinedV1 | PaymentExpiredV1 | PaymentCancelledV1
            ):
                raise WrongFact(expected="session_payment_ended", actual=fact)
            session = await lock_session(conn, fact.checkout_session_id)
            return await mor.checkout.flow.end_payment(
                conn, session, fact.payment_attempt_id, now, rng
            )
        case ConsumerName.SETTLEMENT_LINE_BOOK:
            # A line with its attempt, the lines waiting for an order, or
            # the lines of a payment that ended: under the attempt's lock.
            # A line with its refund, or those waiting for a try of it: under
            # the refund's lock. A dispute's line, or those waiting for its money
            # to move: under its attempt's. A line that names neither: under its own.
            if not isinstance(
                fact,
                SettlementLineReceivedV1
                | OrderPaidV1
                | PaymentDeclinedV1
                | PaymentExpiredV1
                | PaymentCancelledV1
                | PaymentNeedsPersonV1
                | PaymentCapturedAgainV1
                | RefundTryEndedV1
                | DisputeFundsMovedV1,
            ):
                raise WrongFact(expected="settlement_line_book", actual=fact)
            match fact:
                case SettlementLineReceivedV1(settlement_line_id=line_id):
                    booking = await mor.settlement.store.line_booking(conn, line_id)
                    match booking:
                        case AlreadyBooked():
                            return Stale()
                        case Unmatched():
                            line = await mor.settlement.store.lock_line(conn, line_id)
                            return await mor.settlement.store.book_unmatched_line(
                                conn, line, now, rng
                            )
                        case PendingRefund(refund_id=refund_id):
                            settled = await lock_refund(conn, refund_id)
                            return (
                                await mor.settlement.refund_lines.settle_refund_lines(
                                    conn, settled, now, rng
                                )
                            )
                        case PendingDispute(attempt_id=attempt_id):
                            attempt = await lock_attempt(conn, attempt_id)
                            return (
                                await mor.settlement.dispute_lines.settle_dispute_lines(
                                    conn, attempt, now, rng
                                )
                            )
                        case PendingFor(attempt_id=attempt_id):
                            pass
                case DisputeFundsMovedV1(payment_attempt_id=attempt_id):
                    attempt = await lock_attempt(conn, attempt_id)
                    return await mor.settlement.dispute_lines.settle_dispute_lines(
                        conn, attempt, now, rng
                    )
                case RefundTryEndedV1(refund_id=refund_id):
                    settled = await lock_refund(conn, refund_id)
                    return await mor.settlement.refund_lines.settle_refund_lines(
                        conn, settled, now, rng
                    )
                case OrderPaidV1(order_id=order_id):
                    attempt_id = await mor.settlement.store.order_attempt(
                        conn, order_id
                    )
                case (
                    PaymentDeclinedV1(payment_attempt_id=attempt_id)
                    | PaymentExpiredV1(payment_attempt_id=attempt_id)
                    | PaymentCancelledV1(payment_attempt_id=attempt_id)
                    | PaymentNeedsPersonV1(payment_attempt_id=attempt_id)
                    | PaymentCapturedAgainV1(payment_attempt_id=attempt_id)
                ):
                    pass
            attempt = await lock_attempt(conn, attempt_id)
            return await mor.settlement.store.settle_pending(conn, attempt, now, rng)
        case ConsumerName.SETTLEMENT_PAYOUT_BOOK:
            payout_id = expect(fact, SettlementPayoutReportedV1).settlement_payout_id
            payout = await mor.settlement.store.lock_payout(conn, payout_id)
            return await mor.settlement.store.book_payout(conn, payout, now, rng)
        case ConsumerName.SETTLEMENT_PAYOUT_RECONCILE:
            # A line names its payout by the PSP's id, which never changes;
            # the payout may not be stored yet.
            if not isinstance(
                fact, SettlementLineReceivedV1 | SettlementPayoutReportedV1
            ):
                raise WrongFact(expected="settlement_payout_reconcile", actual=fact)
            payout = await mor.settlement.store.lock_payout_of(conn, fact)
            return await mor.settlement.store.reconcile_payout(conn, payout, now, rng)
        case ConsumerName.BANK_INBOX_DECODE:
            # Locks nothing: reads its inbox row, which never changes; each
            # entry's insert is its own guard.
            stored_bank = expect(fact, BankInboxStoredV1)
            return await mor.bank.inbound.decode_inbox(conn, stored_bank, now, rng)
        case ConsumerName.BANK_ENTRY_MATCH:
            # Under the bank account's lock, which an entry names and a
            # payout or a rail's movement reaches through where it is shown
            # (none: it stays in transit, and nothing is locked).
            if not isinstance(
                fact,
                BankEntryReceivedV1 | SettlementPayoutReportedV1 | RailMovementNamedV1,
            ):
                raise WrongFact(expected="bank_entry_match", actual=fact)
            shown_at: BankAccountId | None
            match fact:
                case BankEntryReceivedV1(bank_account_id=bank_account_id):
                    shown_at = bank_account_id
                case SettlementPayoutReportedV1(settlement_payout_id=payout_id):
                    shown_at = await mor.bank.matching.destination_of(conn, payout_id)
                case RailMovementNamedV1(
                    rail_account_id=rail_account_id, currency=currency
                ):
                    shown_at = await mor.bank.accounts.rail_bank_account(
                        conn, rail_account_id, currency
                    )
            if shown_at is None:
                return Stale()
            bank_account = await mor.bank.matching.lock_bank_account(conn, shown_at)
            return await mor.bank.matching.match_account(conn, bank_account, now, rng)
        case ConsumerName.ORDER_COPY_END:
            if not isinstance(fact, OrderNotSentV1 | ShipmentCancelledV1):
                raise WrongFact(expected="order_copy_end", actual=fact)
            ended_order = await lock_order(conn, fact.order_id)
            return await mor.order_copies.flow.end_copies(conn, ended_order, now, rng)
        case ConsumerName.ORDER_CONFIRM_TAKEN:
            taken_order = await lock_order(conn, expect(fact, OrderCopyMadeV1).order_id)
            return await mor.orders.confirming.confirm_taken(
                conn, taken_order, now, rng
            )
        case ConsumerName.SHIPMENT_CREATE:
            if not isinstance(fact, OrderPaidV1 | OrderConfirmationConfirmedV1):
                raise WrongFact(expected="shipment_create", actual=fact)
            order_id = fact.order_id
            paid_order = await lock_order(conn, order_id)
            return await mor.shipments.flow.create_shipment(conn, paid_order, now, rng)
        case ConsumerName.CARRIER_INBOX_DECODE:
            # Locks nothing: reads its inbox row, which never changes; each
            # event's fact goes to a consumer that locks its shipment.
            stored_carrier = expect(fact, CarrierInboxStoredV1)
            return await mor.shipments.inbound.decode_inbox(
                conn, stored_carrier, now, rng
            )
        case ConsumerName.CARRIER_EVENT_MATCH:
            # Locks nothing: each side runs it after its own commit, and the
            # carrier's event id records an event sent twice once.
            if not isinstance(fact, CarrierEventUnmatchedV1 | ShipmentLabelBookedV1):
                raise WrongFact(expected="carrier_event_match", actual=fact)
            match fact:
                case CarrierEventUnmatchedV1(
                    carrier_account_id=carrier_account_id,
                    tracking_number=tracking_number,
                ):
                    pass
                case ShipmentLabelBookedV1(
                    shipment_id=shipment_id, tracking_number=tracking_number
                ):
                    carrier_account_id = await mor.shipments.inbound.label_account(
                        conn, shipment_id
                    )
            return await mor.shipments.inbound.match_unmatched(
                conn, carrier_account_id, tracking_number, now, rng
            )
        case ConsumerName.SHIPMENT_EVENT_APPLY:
            received = expect(fact, CarrierEventReceivedV2)
            shipment = await lock_shipment(conn, received.shipment_id)
            return await mor.shipments.tracking.apply_event(
                conn, shipment, received, now, rng
            )
        case ConsumerName.SHIPMENT_TRACKING_START:
            shipment_id = expect(fact, ShipmentLabelBookedV1).shipment_id
            shipment = await lock_shipment(conn, shipment_id)
            return await mor.shipments.polling.start_tracking(conn, shipment, now, rng)
        case ConsumerName.SHIPMENT_CANCEL_REFUND:
            cancelled = expect(fact, ShipmentCancelledV1)
            whole_order = await lock_order(conn, cancelled.order_id)
            # Not locked: it stays cancelled, and no step of its booking or its
            # invoices changes what this reads.
            ended = await read_shipment(conn, cancelled.shipment_id)
            return await mor.refunds.requests.refund_cancelled(
                conn, whole_order, ended, now, rng
            )
        case ConsumerName.REFUND_SECOND_CAPTURE:
            again = expect(fact, PaymentCapturedAgainV1)
            attempt = await lock_attempt(conn, again.payment_attempt_id)
            return await mor.refunds.requests.refund_second_capture(
                conn, attempt, now, rng
            )
        case ConsumerName.REFUND_EVENT_APPLY:
            refund_event = expect(fact, RefundEventReceivedV1)
            owed = await lock_refund(conn, refund_event.refund_id)
            return await mor.refunds.inbound.apply_event(
                conn, owed, refund_event, now, rng
            )
        case ConsumerName.DISPUTE_EVENT_APPLY:
            # A dispute is made and changed under its attempt's lock.
            said = expect(fact, DisputeEventReceivedV1)
            attempt = await lock_attempt(conn, said.payment_attempt_id)
            return await mor.disputes.inbound.apply_event(conn, attempt, said, now, rng)
        case ConsumerName.DISPUTE_REFUNDS_RESUME:
            over = expect(fact, DisputeEndedV1)
            original = await order_by_attempt(conn, over.payment_attempt_id)
            if original is None:
                return Stale()  # a second capture has no order
            disputed = await lock_order(conn, original.id)
            return await mor.disputes.resuming.resume_refunds(conn, disputed, now, rng)
        case ConsumerName.CREDIT_NOTE_ISSUE:
            if not isinstance(fact, RefundRequestedV1 | InvoiceIssuedV1):
                raise WrongFact(expected="credit_note_issue", actual=fact)
            match fact:
                case RefundRequestedV1(refund_id=refund_id):
                    refunded = await refund_order(conn, refund_id)
                    if refunded is None:
                        return Stale()  # a second capture: nothing was invoiced
                    order_id = refunded
                case InvoiceIssuedV1(order_id=order_id):
                    pass
            invoiced = await lock_order(conn, order_id)
            return await mor.invoices.credit_notes.issue_credit_notes(
                conn, invoiced, now, rng
            )
        case ConsumerName.RETURN_LABEL_CREATE:
            approved = expect(fact, ReturnApprovedV1)
            labelled = await lock_with_order(conn, approved.return_id)
            return await mor.returns.flow.create_label(
                conn, labelled.order, labelled.held, environment, now, rng
            )
        case ConsumerName.RETURN_SEND_BY:
            booked_id = expect(fact, ShipmentLabelBookedV1).shipment_id
            booked = await read_shipment(conn, booked_id)
            if not isinstance(booked.journey, OfReturn):
                return Stale()  # the parcel to the buyer
            to_send = await lock_return(conn, booked.journey.return_id)
            return await mor.returns.flow.start_send_by(conn, to_send, now, rng)
        case ConsumerName.RETURN_CLOSE:
            to_close = await lock_return(conn, expect(fact, ReturnCloseDueV1).return_id)
            return await mor.returns.flow.close_return(conn, to_close, now, rng)
        case ConsumerName.RETURN_REFUND:
            if not isinstance(
                fact,
                ReturnApprovedV1
                | ReturnSentV1
                | ReturnRefundDueV1
                | ReturnReopenedV1
                | ShipmentDeliveredV1,
            ):
                raise WrongFact(expected="return_refund", actual=fact)
            match fact:
                case (
                    ReturnApprovedV1(return_id=return_id)
                    | ReturnSentV1(return_id=return_id)
                    | ReturnRefundDueV1(return_id=return_id)
                    | ReturnReopenedV1(return_id=return_id)
                ):
                    pass
                case ShipmentDeliveredV1(shipment_id=delivered_id):
                    delivered = await read_shipment(conn, delivered_id)
                    if not isinstance(delivered.journey, OfReturn):
                        return Stale()  # the parcel to the buyer
                    return_id = delivered.journey.return_id
            owed = await lock_with_order(conn, return_id)
            return await mor.returns.flow.refund_return(
                conn, owed.order, owed.held, now, rng
            )
        case ConsumerName.CARRIER_INVOICE_DECODE:
            # Locks nothing: reads its inbox row, which never changes; each
            # invoice's insert is its own guard.
            stored_invoices = expect(fact, CarrierInvoiceInboxStoredV1)
            return await mor.carrier_invoices.inbound.decode_inbox(
                conn, stored_invoices, now, rng
            )
        case ConsumerName.CARRIER_INVOICE_LINE_MATCH:
            # Under the shipment's lock, which a label names and a line reaches
            # through its tracking number (none: it stays in suspense, and
            # nothing is locked).
            if not isinstance(
                fact,
                CarrierInvoiceLineReceivedV1
                | ShipmentLabelBookedV1
                | ShipmentCancelledV1
                | ShipmentCancelRefusedV1,
            ):
                raise WrongFact(expected="carrier_invoice_line_match", actual=fact)
            match fact:
                case CarrierInvoiceLineReceivedV1(carrier_invoice_line_id=bill_line_id):
                    billed = await mor.carrier_invoices.matching.billed_shipment(
                        conn, bill_line_id
                    )
                    if billed is None:
                        return Stale()
                    shipment_id = billed
                case (
                    ShipmentLabelBookedV1(shipment_id=shipment_id)
                    | ShipmentCancelledV1(shipment_id=shipment_id)
                    | ShipmentCancelRefusedV1(shipment_id=shipment_id)
                ):
                    pass
            shipment = await lock_shipment(conn, shipment_id)
            return await mor.carrier_invoices.matching.match_shipment(
                conn, shipment, now, rng
            )
        case ConsumerName.SHOP_INBOX_DECODE:
            # Shares the shop's connection, or our app while it has none: the
            # connection it doubts is decided on by that one's own consumer.
            stored_shop = expect(fact, ShopInboxStoredV1)
            return await mor.shops.inbound.decode_inbox(conn, stored_shop, now, rng)
        case ConsumerName.SHOP_NOTICE_MATCH:
            # Locks nothing: it only doubts a connection, whose consumer decides.
            if not isinstance(fact, ShopNoticeUnmatchedV1 | ShopConnectedV1):
                raise WrongFact(expected="shop_notice_match", actual=fact)
            return await mor.shops.inbound.match_notice(conn, fact, now, rng)
        case ConsumerName.SHOP_REDACT:
            # Locks the connection, then its merchant, then the shop's products.
            if not isinstance(fact, ShopRedactionAskedV1 | ShopUninstalledV1):
                raise WrongFact(expected="shop_redact", actual=fact)
            return await mor.shops.forgetting.forget_shop(conn, fact, now, rng)
        case ConsumerName.SHOP_STOCK_MATCH:
            # Locks nothing: it only doubts a product, whose reader decides.
            if not isinstance(fact, ShopStockUnmatchedV2 | ProductVariantsAddedV1):
                raise WrongFact(expected="shop_stock_match", actual=fact)
            return await mor.shops.syncing.match_stock(conn, fact, now, rng)
        case ConsumerName.MERCHANT_PAYOUT_RUN:
            if not isinstance(fact, MerchantPayoutDueV1 | MerchantPayoutWithdrawnV1):
                raise WrongFact(expected="merchant_payout_run", actual=fact)
            payee = await lock_payee(conn, fact.merchant_id)
            assert payee is not None, "a merchant is never removed"
            match fact:
                case MerchantPayoutDueV1(month=month):
                    return await mor.payouts.run.run_month(conn, payee, month, now, rng)
                case MerchantPayoutWithdrawnV1() as withdrawn:
                    return await mor.payouts.run.run_again(
                        conn, payee, withdrawn, now, rng
                    )
        case ConsumerName.RAIL_INBOX_DECODE:
            # Locks nothing: each event's fact goes to a consumer that locks its payout.
            stored_rail = expect(fact, RailInboxStoredV1)
            return await mor.payouts.inbound.decode_inbox(conn, stored_rail, now, rng)
        case ConsumerName.RAIL_EVENT_APPLY:
            rail_event = expect(fact, RailEventReceivedV1)
            payout = await lock_payout(conn, rail_event.payout_id)
            return await mor.payouts.inbound.apply_event(
                conn, payout, rail_event, now, rng
            )
        case ConsumerName.CART_EXPIRE:
            cart_due = expect(fact, CartExpiryDueV1)
            return await mor.storefront.carts.expire_cart(conn, cart_due, now, rng)
        case ConsumerName.CATALOG_RUN_START:
            # Locks the connection, which numbers its runs.
            if not isinstance(fact, ShopConnectedV1 | CatalogRunDueV1):
                raise WrongFact(expected="catalog_run_start", actual=fact)
            return await mor.shops.comparing.start_wanted_run(conn, fact, now, rng)
