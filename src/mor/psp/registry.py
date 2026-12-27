"""The one place that picks a PSP module by its provider (design-architecture
§6). Every call first checks that this environment may use the account's
kind (`mor.provider_accounts`)."""

from typing import Literal

import httpx2

from mor.config import Environment, Settings
from mor.ids import (
    PspDisputeId,
    PspIdempotencyKey,
    PspLineId,
    PspPaymentId,
    PspPayoutId,
    PspRefundId,
)
from mor.money.amount import Money
from mor.provider_accounts import ProviderAccountKind, allowed, require_allowed
from mor.psp import dev_client
from mor.psp.port import (
    CancelResult,
    CaptureResult,
    CardFields,
    CreateResult,
    DisputeResult,
    EvidenceRequest,
    FetchResult,
    FindRefundsResult,
    FindResult,
    InboundMode,
    LinesResult,
    ListDisputesResult,
    PaymentRequest,
    PayoutResult,
    PspAccount,
    PspNews,
    PspNotice,
    PspProvider,
    RefundRequest,
    RefundResult,
    SettlementDocument,
    SettlementFileResult,
    SettlementListResult,
)
from mor.vendor_failures import UndecodableBody


def _check(environment: Environment, account: PspAccount) -> None:
    require_allowed(environment, account.kind, f"psp account {account.name}")


def card_fields(settings: Settings, account: PspAccount) -> CardFields | None:
    """The account's card form on our page, if its PSP offers one
    (docs/design-payments.md §4, card fields)."""
    match account.provider:
        case PspProvider.FAKE:
            return dev_client.card_fields(settings.fake_psp_origin)


def browser_origins(settings: Settings) -> tuple[str, ...]:
    """Where the scripts and frames of every PSP this environment may use
    come from: what the CSP the app sends must allow (`mor.web.csp`)."""
    found: list[str] = []
    for provider in PspProvider:
        match provider:
            case PspProvider.FAKE:
                if allowed(settings.environment, ProviderAccountKind.FAKE):
                    found.extend(
                        dev_client.card_fields(settings.fake_psp_origin).origins
                    )
    return tuple(found)


async def create_payment(
    http: httpx2.AsyncClient,
    environment: Environment,
    account: PspAccount,
    request: PaymentRequest,
) -> CreateResult:
    _check(environment, account)
    match account.provider:
        case PspProvider.FAKE:
            return await dev_client.create_payment(http, account, request)


async def find_payments(
    http: httpx2.AsyncClient,
    environment: Environment,
    account: PspAccount,
    reference: str,
) -> FindResult:
    _check(environment, account)
    match account.provider:
        case PspProvider.FAKE:
            return await dev_client.find_payments(http, account, reference)


async def capture(
    http: httpx2.AsyncClient,
    environment: Environment,
    account: PspAccount,
    provider_payment_id: PspPaymentId,
    amount: Money,
    key: PspIdempotencyKey,
) -> CaptureResult:
    _check(environment, account)
    match account.provider:
        case PspProvider.FAKE:
            return await dev_client.capture(
                http, account, provider_payment_id, amount, key
            )


async def cancel(
    http: httpx2.AsyncClient,
    environment: Environment,
    account: PspAccount,
    provider_payment_id: PspPaymentId,
) -> CancelResult:
    _check(environment, account)
    match account.provider:
        case PspProvider.FAKE:
            return await dev_client.cancel(http, account, provider_payment_id)


async def fetch_events(
    http: httpx2.AsyncClient,
    environment: Environment,
    account: PspAccount,
    provider_payment_id: PspPaymentId,
) -> FetchResult:
    _check(environment, account)
    match account.provider:
        case PspProvider.FAKE:
            return await dev_client.fetch_events(http, account, provider_payment_id)


async def create_refund(
    http: httpx2.AsyncClient,
    environment: Environment,
    account: PspAccount,
    request: RefundRequest,
) -> RefundResult:
    """What a lost answer means is the account's `refund_guard` to say."""
    _check(environment, account)
    match account.provider:
        case PspProvider.FAKE:
            return await dev_client.create_refund(http, account, request)


async def find_refunds(
    http: httpx2.AsyncClient,
    environment: Environment,
    account: PspAccount,
    reference: str,
) -> FindRefundsResult:
    _check(environment, account)
    match account.provider:
        case PspProvider.FAKE:
            return await dev_client.find_refunds(http, account, reference)


async def fetch_refund_events(
    http: httpx2.AsyncClient,
    environment: Environment,
    account: PspAccount,
    provider_refund_id: PspRefundId,
) -> FetchResult:
    _check(environment, account)
    match account.provider:
        case PspProvider.FAKE:
            return await dev_client.fetch_refund_events(
                http, account, provider_refund_id
            )


async def list_disputes(
    http: httpx2.AsyncClient,
    environment: Environment,
    account: PspAccount,
    after: PspDisputeId | None,
) -> ListDisputesResult:
    """How an account that is polled hears of a dispute: one opens months after
    its payment, which nobody asks about any more."""
    _check(environment, account)
    match account.provider:
        case PspProvider.FAKE:
            return await dev_client.list_disputes(http, account, after)


async def fetch_dispute_events(
    http: httpx2.AsyncClient,
    environment: Environment,
    account: PspAccount,
    provider_dispute_id: PspDisputeId,
) -> FetchResult:
    _check(environment, account)
    match account.provider:
        case PspProvider.FAKE:
            return await dev_client.fetch_dispute_events(
                http, account, provider_dispute_id
            )


async def submit_evidence(
    http: httpx2.AsyncClient,
    environment: Environment,
    account: PspAccount,
    request: EvidenceRequest,
) -> DisputeResult:
    """Final once taken. What a lost answer means is the account's
    `evidence_guard` to say."""
    _check(environment, account)
    match account.provider:
        case PspProvider.FAKE:
            return await dev_client.submit_evidence(http, account, request)


async def accept_dispute(
    http: httpx2.AsyncClient,
    environment: Environment,
    account: PspAccount,
    provider_dispute_id: PspDisputeId,
    key: PspIdempotencyKey,
) -> DisputeResult:
    """Lets the buyer keep the money, for good; under `evidence_guard` too."""
    _check(environment, account)
    match account.provider:
        case PspProvider.FAKE:
            return await dev_client.accept_dispute(
                http, account, provider_dispute_id, key
            )


def signature_header(account: PspAccount) -> str:
    match account.provider:
        case PspProvider.FAKE:
            return dev_client.SIGNATURE_HEADER


def verify_webhook(account: PspAccount, body: bytes, signature: str | None) -> bool:
    match account.provider:
        case PspProvider.FAKE:
            return dev_client.verify_webhook(account, body, signature)


def decode_events(
    account: PspAccount, body: bytes
) -> tuple[PspNews, ...] | UndecodableBody:
    match account.provider:
        case PspProvider.FAKE:
            return dev_client.decode_events(body)


def decode_thin_webhook(
    account: PspAccount, body: bytes
) -> PspNotice | UndecodableBody:
    match account.provider:
        case PspProvider.FAKE:
            return dev_client.decode_thin_webhook(body)


async def list_settlements(
    http: httpx2.AsyncClient,
    environment: Environment,
    account: PspAccount,
    after: str,
) -> SettlementListResult | UndecodableBody:
    _check(environment, account)
    match account.provider:
        case PspProvider.FAKE:
            return await dev_client.list_settlements(http, account, after)


async def fetch_settlement_file(
    http: httpx2.AsyncClient,
    environment: Environment,
    account: PspAccount,
    name: str,
) -> SettlementFileResult | UndecodableBody:
    _check(environment, account)
    match account.provider:
        case PspProvider.FAKE:
            return await dev_client.fetch_settlement_file(http, account, name)


async def fetch_payout(
    http: httpx2.AsyncClient,
    environment: Environment,
    account: PspAccount,
    payout_id: PspPayoutId,
) -> PayoutResult | UndecodableBody:
    _check(environment, account)
    match account.provider:
        case PspProvider.FAKE:
            return await dev_client.fetch_payout(http, account, payout_id)


async def fetch_payout_lines(
    http: httpx2.AsyncClient,
    environment: Environment,
    account: PspAccount,
    payout_id: PspPayoutId,
    after: PspLineId | None,
) -> LinesResult | UndecodableBody:
    _check(environment, account)
    match account.provider:
        case PspProvider.FAKE:
            return await dev_client.fetch_payout_lines(http, account, payout_id, after)


type SettlementInbound = Literal[
    InboundMode.SETTLEMENT_FILE,
    InboundMode.SETTLEMENT_PAYOUT,
    InboundMode.SETTLEMENT_PAGE,
]


def decode_settlement(
    account: PspAccount,
    mode: SettlementInbound,
    body: bytes,
    request_ref: str | None,
) -> SettlementDocument | UndecodableBody:
    """`request_ref`: what we asked for, stored with the bytes; a page of
    lines needs it to know its payout."""
    match account.provider:
        case PspProvider.FAKE:
            match mode:
                case InboundMode.SETTLEMENT_FILE:
                    return dev_client.decode_settlement_file(body)
                case InboundMode.SETTLEMENT_PAYOUT:
                    return dev_client.decode_payout(body)
                case InboundMode.SETTLEMENT_PAGE:
                    if request_ref is None:
                        return UndecodableBody("a page of lines names no payout")
                    return dev_client.decode_payout_lines(
                        body, PspPayoutId(request_ref)
                    )
