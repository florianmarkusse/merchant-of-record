"""Every fake vendor in one app, mounted under `/_fake/` outside prod
(plan-architecture.md §6)."""

from collections.abc import Callable
from datetime import datetime

import httpx2
from postgresql_kit.connection import Connect
from starlette.applications import Starlette
from starlette.routing import BaseRoute

import mor.fakes.bank
import mor.fakes.carrier
import mor.fakes.duty
import mor.fakes.echo
import mor.fakes.psp
from mor.fakes.hang import Hang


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
    (`mor.fakes.hang`). `open_connection` is how a fake opens its
    connection (`mor.fakes.connection`); echo's opens its own until it goes
    (6c)."""
    routes: list[BaseRoute] = []
    routes.extend(mor.fakes.echo.make_app(database_url, outgoing, hang).routes)
    routes.extend(
        mor.fakes.duty.make_app(database_url, open_connection, clock, hang).routes
    )
    routes.extend(
        mor.fakes.carrier.make_app(
            database_url, open_connection, outgoing, clock, hang
        ).routes
    )
    routes.extend(
        mor.fakes.psp.make_app(
            database_url, open_connection, outgoing, clock, hang
        ).routes
    )
    routes.extend(
        mor.fakes.bank.make_app(database_url, open_connection, clock, hang).routes
    )
    return Starlette(routes=routes)
