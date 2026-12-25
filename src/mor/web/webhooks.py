"""Webhook handlers: verify, store the raw body, answer. Nothing is decoded
here, so a decoder bug never loses an event (docs/design-messaging.md §7).

Webhooks carry no cookies, so the cross-site rule for POSTs is met by the
signature: a forged request has no valid one.
"""

import random
import uuid
from datetime import datetime

from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import Response

import mor.carriers.registry
import mor.payments.inbound
import mor.psp.registry
import mor.shipments.inbound
from mor.carriers.accounts import read_carrier_account
from mor.carriers.records import CarrierTrackingMode
from mor.db.connect import connect
from mor.ids import CarrierAccountId, PspAccountId
from mor.psp.accounts import read_psp_account
from mor.psp.port import InboundMode, StatusMode


async def psp_webhook(
    request: Request,
    database_url: str,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    """A PSP's webhook (docs/design-payments.md §4): verify, store raw, 200."""
    try:
        account_id = PspAccountId(uuid.UUID(request.path_params["account_id"]))
    except ValueError:
        return Response(status_code=404)
    body = await request.body()
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        account = await read_psp_account(conn, account_id)
        if account is None or account.status_mode == StatusMode.POLL:
            return Response(status_code=404)
        signature = request.headers.get(mor.psp.registry.signature_header(account))
        if not mor.psp.registry.verify_webhook(account, body, signature):
            return Response(status_code=401)
        await mor.payments.inbound.store_inbox(
            conn,
            account_id,
            InboundMode(account.status_mode.value),
            body,
            None,
            now,
            rng,
        )
    # Stored now or before: either way the PSP may stop sending it.
    return Response(status_code=200)


async def carrier_webhook(
    request: Request,
    database_url: str,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    """A carrier's tracking webhook (docs/design-shipments.md §7): verify,
    store raw, 200. An account that polls takes no webhooks."""
    try:
        account_id = CarrierAccountId(uuid.UUID(request.path_params["account_id"]))
    except ValueError:
        return Response(status_code=404)
    body = await request.body()
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        account = await read_carrier_account(conn, account_id)
        if account is None or account.tracking_mode == CarrierTrackingMode.POLL:
            return Response(status_code=404)
        signature = request.headers.get(mor.carriers.registry.signature_header(account))
        if not mor.carriers.registry.verify_webhook(account, body, signature):
            return Response(status_code=401)
        await mor.shipments.inbound.store_inbox(
            conn, account_id, account.tracking_mode, body, now, rng
        )
    # Stored now or before: either way the carrier may stop sending it.
    return Response(status_code=200)
