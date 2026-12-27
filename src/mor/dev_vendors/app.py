"""Every fake vendor in one app, mounted under `/_fake/` outside prod
(design-architecture.md §6)."""

from collections.abc import Callable
from datetime import datetime

import httpx2
from postgresql_kit.connection import Connect
from starlette.applications import Starlette
from starlette.routing import BaseRoute

import mor.dev_vendors.bank
import mor.dev_vendors.carrier
import mor.dev_vendors.carrier_invoices
import mor.dev_vendors.duty
import mor.dev_vendors.psp
import mor.dev_vendors.rail
import mor.dev_vendors.shop
from mor.dev_vendors.hang import Hang


def make_app(
    database_url: str,
    open_connection: Connect,
    outgoing: httpx2.AsyncClient,
    clock: Callable[[], datetime],
    hang: Hang,
) -> Starlette:
    """`outgoing` carries the fakes' webhooks: a real client in dev, our app
    in-process in tests. `clock` is the vendors' own time (a QR's expiry, a
    call's log);
    tests share theirs with it. `hang` is how a vendor never answers
    (`mor.dev_vendors.hang`). `open_connection` is how a fake opens its
    connection (`mor.dev_vendors.connection`)."""
    routes: list[BaseRoute] = []
    routes.extend(
        mor.dev_vendors.duty.make_app(database_url, open_connection, clock, hang).routes
    )
    routes.extend(
        mor.dev_vendors.carrier.make_app(
            database_url, open_connection, outgoing, clock, hang
        ).routes
    )
    routes.extend(
        mor.dev_vendors.carrier_invoices.make_app(
            database_url, open_connection, clock
        ).routes
    )
    routes.extend(
        mor.dev_vendors.psp.make_app(
            database_url, open_connection, outgoing, clock, hang
        ).routes
    )
    routes.extend(
        mor.dev_vendors.bank.make_app(database_url, open_connection, clock, hang).routes
    )
    routes.extend(
        mor.dev_vendors.shop.make_app(
            database_url, open_connection, outgoing, clock, hang
        ).routes
    )
    routes.extend(
        mor.dev_vendors.rail.make_app(
            database_url, open_connection, outgoing, clock, hang
        ).routes
    )
    return Starlette(routes=routes)
