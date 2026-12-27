"""The one place that picks a rail module by its provider (design-architecture §6).
Every call first checks that this environment may use the account's kind
(`mor.provider_accounts`)."""

import httpx2

from mor.config import Environment
from mor.ids import RailTransferId
from mor.provider_accounts import require_allowed
from mor.rails import dev_client
from mor.rails.port import (
    ConversionRequest,
    ConversionResult,
    FindConversionsResult,
    FindTransfersResult,
    RailAccount,
    RailBalancesResult,
    RailEvent,
    RailProvider,
    TransferPageResult,
    TransferRequest,
    TransferResult,
)
from mor.vendor_failures import UndecodableBody


def _check(environment: Environment, account: RailAccount) -> None:
    require_allowed(environment, account.kind, f"rail account {account.name}")


async def create_transfer(
    http: httpx2.AsyncClient,
    environment: Environment,
    account: RailAccount,
    request: TransferRequest,
) -> TransferResult:
    _check(environment, account)
    match account.provider:
        case RailProvider.FAKE:
            return await dev_client.create_transfer(http, account, request)


async def find_transfers(
    http: httpx2.AsyncClient,
    environment: Environment,
    account: RailAccount,
    reference: str,
) -> FindTransfersResult:
    _check(environment, account)
    match account.provider:
        case RailProvider.FAKE:
            return await dev_client.find_transfers(http, account, reference)


async def fetch_transfer(
    http: httpx2.AsyncClient,
    environment: Environment,
    account: RailAccount,
    provider_transfer_id: RailTransferId,
) -> TransferPageResult:
    _check(environment, account)
    match account.provider:
        case RailProvider.FAKE:
            return await dev_client.fetch_transfer(http, account, provider_transfer_id)


async def fetch_balances(
    http: httpx2.AsyncClient, environment: Environment, account: RailAccount
) -> RailBalancesResult:
    _check(environment, account)
    match account.provider:
        case RailProvider.FAKE:
            return await dev_client.fetch_balances(http, account)


async def convert(
    http: httpx2.AsyncClient,
    environment: Environment,
    account: RailAccount,
    request: ConversionRequest,
) -> ConversionResult:
    _check(environment, account)
    match account.provider:
        case RailProvider.FAKE:
            return await dev_client.convert(http, account, request)


async def find_conversions(
    http: httpx2.AsyncClient,
    environment: Environment,
    account: RailAccount,
    reference: str,
) -> FindConversionsResult:
    _check(environment, account)
    match account.provider:
        case RailProvider.FAKE:
            return await dev_client.find_conversions(http, account, reference)


def signature_header(account: RailAccount) -> str:
    match account.provider:
        case RailProvider.FAKE:
            return dev_client.SIGNATURE_HEADER


def verify_webhook(account: RailAccount, body: bytes, signature: str | None) -> bool:
    match account.provider:
        case RailProvider.FAKE:
            return dev_client.verify_webhook(account, body, signature)


def decode_events(
    account: RailAccount, body: bytes
) -> tuple[RailEvent, ...] | UndecodableBody:
    match account.provider:
        case RailProvider.FAKE:
            return dev_client.decode_events(body)
