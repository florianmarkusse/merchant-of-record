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
import mor.payouts.inbound
import mor.psp.registry
import mor.rails.registry
import mor.shipments.inbound
import mor.shops.inbound
import mor.shops.registry
from mor.carriers.accounts import find_carrier_account
from mor.carriers.records import CarrierTrackingMode
from mor.db.connect import connect
from mor.ids import (
    CarrierAccountId,
    PspAccountId,
    RailAccountId,
    ShopDeliveryId,
    ShopTopic,
)
from mor.psp.accounts import find_psp_account
from mor.psp.port import InboundMode, StatusMode
from mor.rails.accounts import find_rail_account
from mor.rails.port import RailStatusMode
from mor.sealed import SecretKeys
from mor.shops.apps import find_app
from mor.shops.port import parse_shop_domain
from mor.shops.records import SyncMode
from mor.web.shop_session import parse_app_id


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
        account = await find_psp_account(conn, account_id)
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
        account = await find_carrier_account(conn, account_id)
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


async def rail_webhook(
    request: Request,
    database_url: str,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    """A payout rail's webhook (docs/design-payouts.md §8): verify, store raw, 200. An
    account that polls takes none."""
    try:
        account_id = RailAccountId(uuid.UUID(request.path_params["account_id"]))
    except ValueError:
        return Response(status_code=404)
    body = await request.body()
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        account = await find_rail_account(conn, account_id)
        if account is None or account.status_mode == RailStatusMode.POLL:
            return Response(status_code=404)
        signature = request.headers.get(mor.rails.registry.signature_header(account))
        if not mor.rails.registry.verify_webhook(account, body, signature):
            return Response(status_code=401)
        await mor.payouts.inbound.store_inbox(
            conn, account_id, account.status_mode, body, now, rng
        )
    # Stored now or before: either way the rail may stop sending it.
    return Response(status_code=200)


async def shop_webhook(
    request: Request,
    database_url: str,
    secret_keys: SecretKeys,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    """A shop platform's webhook (docs/design-storefront.md §5): verify, store raw,
    200. One address for all the shops of our app there; a header names the shop. What
    one says of a shop's customer is not kept, as we hold nothing of them (§9)."""
    app_id = parse_app_id(request)
    if app_id is None:
        return Response(status_code=404)
    body = await request.body()
    async with (
        await connect(database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        app = await find_app(conn, secret_keys, app_id)
        if app is None or app.sync_mode == SyncMode.POLLING:
            return Response(status_code=404)
        names = mor.shops.registry.webhook_headers(app)
        signature = request.headers.get(names.signature_header)
        if not mor.shops.registry.verify_webhook(app, body, signature):
            return Response(status_code=401)
        shop_domain = parse_shop_domain(request.headers.get(names.shop_header, ""))
        topic = request.headers.get(names.topic_header, "")
        if shop_domain is None or topic == "":
            return Response(status_code=400)
        delivery_id: ShopDeliveryId | None = None
        if names.delivery_header is not None:
            delivery = request.headers.get(names.delivery_header, "")
            if delivery == "":
                return Response(status_code=400)
            delivery_id = ShopDeliveryId(delivery)
        about_customers = mor.shops.registry.is_about_customers(app, ShopTopic(topic))
        kept = None if about_customers else body
        await mor.shops.inbound.store_inbox(
            conn, app_id, delivery_id, shop_domain, ShopTopic(topic), kept, now, rng
        )
    # Stored now or before: either way the platform may stop sending it.
    return Response(status_code=200)
