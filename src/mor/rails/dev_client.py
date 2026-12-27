"""Client for the fake payout rail's API (`mor.dev_vendors.rail`): our records out,
never our database. Amounts are decimal strings in major units."""

import asyncio

import httpx2
from conventions_core import json_utils

from mor.dates import parse_instant
from mor.ids import RailEventId, RailTransferId
from mor.money.amount import InvalidAmount, Money, format_major, parse_major
from mor.money.currency import Currency
from mor.rails.port import (
    FindTransfersResult,
    FoundTransfers,
    RailAccount,
    RailEvent,
    RailEventKind,
    RailTransfer,
    TransferPage,
    TransferPageResult,
    TransferRefused,
    TransferRequest,
    TransferResult,
    TransferStatus,
)
from mor.vendor_failures import OutcomeUnknown, Unavailable, UndecodableBody
from mor.vendor_inbox import hmac_sha256_signed


SIGNATURE_HEADER = "Rail-Signature"
ACCOUNT_REFUSED = "account_refused"


async def _send(
    http: httpx2.AsyncClient, account: RailAccount, request: httpx2.Request
) -> httpx2.Response | Unavailable | OutcomeUnknown:
    try:
        async with asyncio.timeout(account.timeout.total_seconds()):
            sent = await http.send(request)
    except httpx2.ConnectError as error:
        return Unavailable(repr(error))
    except (TimeoutError, httpx2.TransportError) as error:
        return OutcomeUnknown(repr(error))
    if sent.status_code >= 500:
        return OutcomeUnknown(f"status {sent.status_code}")
    return sent


def _text(fields: dict[str, object], name: str) -> str | None:
    value = fields.get(name)
    return value if isinstance(value, str) else None


def _amount(fields: dict[str, object]) -> Money | None:
    text = _text(fields, "amount")
    code = _text(fields, "currency")
    for currency in Currency:
        if currency.value == code and text is not None:
            amount = parse_major(text, currency)
            return None if isinstance(amount, InvalidAmount) else amount
    return None


def _object(body: bytes) -> dict[str, object] | None:
    try:
        answer = json_utils.loads(body)
    except ValueError:
        return None
    return answer if json_utils.is_object(answer) else None


def _transfer(raw: object) -> RailTransfer | UndecodableBody:
    if not json_utils.is_object(raw):
        return UndecodableBody("no transfer")
    named = _text(raw, "id")
    amount = _amount(raw)
    said = _text(raw, "status")
    for status in TransferStatus:
        if status.value == said and named is not None and amount is not None:
            return RailTransfer(
                provider_transfer_id=RailTransferId(named),
                amount=amount,
                status=status,
                failure=_text(raw, "failure"),
            )
    return UndecodableBody(f"transfer {raw!r}")


async def create_transfer(
    http: httpx2.AsyncClient, account: RailAccount, request: TransferRequest
) -> TransferResult:
    sent = await _send(
        http,
        account,
        http.build_request(
            "POST",
            account.base_url + "/transfers",
            json={
                "reference": request.reference,
                "amount": format_major(request.amount),
                "currency": request.amount.currency.value,
                "method": request.method.value,
                "holder": request.holder,
                "bank": request.bank,
                "account_number": request.account_number,
            },
            headers={"Idempotency-Key": str(request.idempotency_key)},
        ),
    )
    if not isinstance(sent, httpx2.Response):
        return sent
    answer = _object(sent.content)
    if answer is None:
        return UndecodableBody(f"status {sent.status_code}, not an object")
    if sent.status_code == 422 and answer.get("error") == ACCOUNT_REFUSED:
        return TransferRefused(ACCOUNT_REFUSED)
    if sent.status_code not in (200, 201):
        return UndecodableBody(f"status {sent.status_code}")
    return _transfer(answer.get("transfer"))


async def find_transfers(
    http: httpx2.AsyncClient, account: RailAccount, reference: str
) -> FindTransfersResult:
    sent = await _send(
        http,
        account,
        http.build_request(
            "GET", account.base_url + "/transfers", params={"reference": reference}
        ),
    )
    if not isinstance(sent, httpx2.Response):
        return sent
    if sent.status_code != 200:
        return UndecodableBody(f"status {sent.status_code}")
    answer = _object(sent.content)
    listed = None if answer is None else answer.get("transfers")
    if not json_utils.is_list(listed):
        return UndecodableBody("no transfers")
    found: list[RailTransfer] = []
    for raw in listed:
        transfer = _transfer(raw)
        if isinstance(transfer, UndecodableBody):
            return transfer
        found.append(transfer)
    return FoundTransfers(tuple(found))


async def fetch_transfer(
    http: httpx2.AsyncClient,
    account: RailAccount,
    provider_transfer_id: RailTransferId,
) -> TransferPageResult:
    sent = await _send(
        http,
        account,
        http.build_request(
            "GET", f"{account.base_url}/transfers/{provider_transfer_id}"
        ),
    )
    if not isinstance(sent, httpx2.Response):
        return sent
    if sent.status_code != 200:
        return OutcomeUnknown(f"status {sent.status_code}")
    return TransferPage(sent.content)


def verify_webhook(account: RailAccount, body: bytes, signature: str | None) -> bool:
    return hmac_sha256_signed(account.webhook_secret, body, signature)


def _event(raw: object) -> RailEvent | UndecodableBody:
    if not json_utils.is_object(raw):
        return UndecodableBody("no event")
    named = _text(raw, "id")
    transfer = _text(raw, "transfer_id")
    reference = _text(raw, "reference")
    amount = _amount(raw)
    said = _text(raw, "kind")
    occurred_at = parse_instant(_text(raw, "occurred_at") or "")
    if (
        named is None
        or transfer is None
        or reference is None
        or amount is None
        or occurred_at is None
    ):
        return UndecodableBody(f"event {raw!r}")
    for kind in RailEventKind:
        if kind.value == said:
            return RailEvent(
                vendor_event_id=RailEventId(named),
                provider_transfer_id=RailTransferId(transfer),
                reference=reference,
                kind=kind,
                amount=amount,
                failure=_text(raw, "failure"),
                occurred_at=occurred_at,
            )
    return UndecodableBody(f"event of kind {said!r}")


def decode_events(body: bytes) -> tuple[RailEvent, ...] | UndecodableBody:
    """A webhook and a fetched transfer both carry `events`."""
    page = _object(body)
    listed = None if page is None else page.get("events")
    if not json_utils.is_list(listed):
        return UndecodableBody("no events")
    events: list[RailEvent] = []
    for raw in listed:
        event = _event(raw)
        if isinstance(event, UndecodableBody):
            return event
        events.append(event)
    return tuple(events)
