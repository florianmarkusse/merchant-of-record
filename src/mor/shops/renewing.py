"""A shop's next token (docs/design-storefront.md §9):

    shop_access_due (scheduled before the token ends) ┐
    shop_access_doubted (the shop may have us gone)   ┴▶ shop_access_renew (effect)

    connected ─┬─ a token given ───────────▶ connected, the next one due
               ├─ no answer ───────────────▶ asked again, with what we hold
               └─ refused ─┬─ was due ─────▶ needs_reconnect
                           └─ was doubted ─▶ uninstalled

The worker holds the connection's advisory lock across the call, and an opening of our
app takes the same one (`mor.shops.store`), so nothing changes the tokens between
`prepare` and `complete`. Asking moves nothing at the shop, so it has no request row and
no duplicate guard. A platform that ends a refresh token at its first use refuses it
after a lost answer: the merchant then opens our app once."""

import random
from dataclasses import dataclass
from datetime import datetime

import httpx2
from messaging_kit.outcome import Applied, Done, NoCall, RetryLater, Stale, StepResult

from mor.audit import Actor, ActorKind
from mor.config import Environment
from mor.db.connect import Connection
from mor.ids import ActorId, ShopDomain
from mor.messaging.facts import ShopAccessDoubtedV1, ShopAccessDueV1
from mor.sealed import SecretKeys
from mor.shops import registry
from mor.shops.apps import read_app
from mor.shops.port import (
    AccessGranted,
    AccessRefused,
    AccessRequest,
    AccessResult,
    RefreshRequest,
    SessionRefused,
    StaticProbeRequest,
)
from mor.shops.records import ConnectionState, LockedConnection, ShopApp, TokenMode
from mor.shops.redactions import redactions_asked
from mor.shops.store import end_access, lock_connection, store_access
from mor.vendor_failures import OutcomeUnknown, Unavailable, UndecodableBody


RENEWER = Actor(ActorKind.SYSTEM, ActorId("shop_access_renew"))


@dataclass(frozen=True)
class Renewal:
    """Why a token is asked for, and what opens and seals it."""

    wanted: ShopAccessDueV1 | ShopAccessDoubtedV1
    secret_keys: SecretKeys


@dataclass(frozen=True, kw_only=True)
class RenewCall:
    app: ShopApp
    shop_domain: ShopDomain
    request: AccessRequest
    redactions: int  # the shop's, as it was asked
    now: datetime
    rng: random.Random


def _still_wanted(renewal: Renewal, connection: LockedConnection) -> bool:
    match renewal.wanted:
        case ShopAccessDueV1(access_number=number):
            return (
                connection.state == ConnectionState.CONNECTED
                and connection.access_number == number
            )
        case ShopAccessDoubtedV1():
            return connection.state != ConnectionState.UNINSTALLED


async def prepare_renew(
    conn: Connection, renewal: Renewal, now: datetime, rng: random.Random
) -> NoCall | RenewCall:
    """Under the connection's row lock: is a token still wanted, and how is it asked
    for? A signed request is made anew for every try."""
    connection = await lock_connection(
        conn, renewal.secret_keys, renewal.wanted.shop_connection_id
    )
    if not _still_wanted(renewal, connection):
        return NoCall(Stale())
    app = await read_app(conn, renewal.secret_keys, connection.app_id)
    match app.token_mode:
        case TokenMode.SIGNED_KEY:
            request = registry.sign_request(app, connection.shop_domain, now, rng)
        case TokenMode.REFRESH_TOKEN:
            access = connection.access
            if access is None:
                # Doubted while it needs the merchant: nothing left to ask with.
                await end_access(
                    conn, connection, ConnectionState.UNINSTALLED, RENEWER, now, rng
                )
                return NoCall(Applied())
            # Every token given in this mode came with one (the port's client).
            assert access.refresh_token is not None, connection.id
            request = RefreshRequest(access.refresh_token)
        case TokenMode.STATIC_CREDENTIAL:
            access = connection.access
            if access is None:
                await end_access(
                    conn, connection, ConnectionState.UNINSTALLED, RENEWER, now, rng
                )
                return NoCall(Applied())
            request = StaticProbeRequest(access.token)
    redactions = await redactions_asked(conn, app.id, connection.shop_domain)
    return RenewCall(
        app=app,
        shop_domain=connection.shop_domain,
        request=request,
        redactions=redactions,
        now=now,
        rng=rng,
    )


async def ask_renew(
    http: httpx2.AsyncClient, environment: Environment, call: RenewCall
) -> AccessResult:
    return await registry.ask_access(
        http, environment, call.app, call.shop_domain, call.request, call.now, call.rng
    )


async def complete_renew(
    conn: Connection,
    renewal: Renewal,
    call: RenewCall,
    result: AccessResult,
    now: datetime,
    rng: random.Random,
) -> StepResult:
    match result:
        case Unavailable(detail=detail) | OutcomeUnknown(detail=detail):
            return RetryLater(detail)
        case UndecodableBody(detail=detail):
            return RetryLater(f"undecodable: {detail}")
        case SessionRefused():
            # `prepare_renew` sends a signed assertion or refresh token, never a
            # session.
            raise AssertionError(result)
        case AccessGranted() | AccessRefused():
            pass
    connection = await lock_connection(
        conn, renewal.secret_keys, renewal.wanted.shop_connection_id
    )
    match result:
        case AccessGranted():
            await store_access(
                conn,
                renewal.secret_keys,
                connection,
                result,
                call.redactions,
                RENEWER,
                now,
                rng,
            )
        case AccessRefused():
            match renewal.wanted:
                case ShopAccessDueV1():
                    ended = ConnectionState.NEEDS_RECONNECT
                case ShopAccessDoubtedV1():
                    ended = ConnectionState.UNINSTALLED
            await end_access(conn, connection, ended, RENEWER, now, rng)
    return Done(Applied())
