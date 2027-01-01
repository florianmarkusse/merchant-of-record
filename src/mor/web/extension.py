"""What our extension in a merchant's shop asks (docs/design-in-shop.md §2), at our own
host alone. Server to server: each request names its shop in `BorderTabby-Shop` and is
signed in `BorderTabby-Signature` (`mor.extension.signing`), so there is no cookie.

    GET  /extension/v1/countries      200 {"countries"}: where we sell, sorted; none
                                      while the shop may not sell
    POST /extension/v1/checkouts      {"request", "lines": [{"variant", "quantity"}],
                                      "country", "cart_url", "thank_you_url",
                                      "details"}: a buyer goes on to pay.
                                      `details` is what it typed in the shop's form,
                                      never a reason to refuse.
                                      200 {"checkout", "address"}, the same for the same
                                      request sent again
    GET  /extension/v1/checkouts/{id}  200 {"state"}: "open", "paying", "paid"
                                      or "over"

Any other answer is {"error", "message", "lines"}: `error` from a closed set, `message`
for the buyer, which the extension shows as it is, and with `lines_refused` the lines
that stand in the way, each with its own message. A buyer is never told what its
merchant has yet to do. No body is logged: it may hold a buyer's details."""

import hashlib
import random
from datetime import datetime
from typing import Annotated, Literal

import msgspec
from msgspec import Meta
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import Response

from mor.checkout.addresses import MAX_FIELD
from mor.checkout.details import Details
from mor.config import Settings
from mor.db.connect import Connection, connect
from mor.extension.checkouts import (
    Checkout,
    CheckoutStanding,
    InShopRefusal,
    RequestReused,
    ShopLine,
    ShopLinesRefused,
    ShopRequest,
    TooMany,
    checkout_standing,
    countries_covered,
    start_in_shop,
)
from mor.extension.framing import origin_of
from mor.extension.keys import SellingShop, share_selling_shop
from mor.extension.signing import SHOP_HEADER, SIGNATURE_HEADER, is_signed
from mor.hosts.serving import checkout_address
from mor.ids import CountryCode, ExtensionRequestId, PublicSessionId, ShopVariantId
from mor.public_ids import parse_session_id, parse_shop_id, session_public_id
from mor.storefront.records import MOST_LINES, MOST_OF_ONE
from mor.storefront.selling import NotSelling, NotSoldThere, TooHeavy
from mor.web.api_wire import Country, Url, json_response


class LineIn(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    variant: Annotated[ShopVariantId, Meta(pattern=r"^[^\x00]+$", max_length=200)]
    quantity: Annotated[int, Meta(ge=1, le=1_000_000)]


class DetailsIn(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    name: str | None = None
    email: str | None = None
    phone: str | None = None
    line1: str | None = None
    line2: str | None = None
    city: str | None = None
    region: str | None = None
    postcode: str | None = None


class CheckoutIn(
    msgspec.Struct,
    frozen=True,
    forbid_unknown_fields=True,
    kw_only=True,
    # What is hashed of a request is what it said.
    omit_defaults=True,
):
    request: Annotated[ExtensionRequestId, Meta(pattern="^[A-Za-z0-9_-]{8,64}$")]
    lines: Annotated[list[LineIn], Meta(min_length=1, max_length=1000)]
    country: Country
    cart_url: Url
    # Transitional: required once both our extensions have a thank-you page and every
    # shop on prod runs them (docs/plan-one-checkout.md, steps 3a and 4).
    thank_you_url: Url | None = None
    details: DetailsIn | None = None


class CountriesOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    countries: tuple[CountryCode, ...]


class CheckoutOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    checkout: PublicSessionId
    address: str


class StandingOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    state: CheckoutStanding


type LineError = Literal["not_sold", "too_few"]
type ExtensionError = Literal[
    "not_signed",
    "unreadable",
    "request_reused",
    "no_such_checkout",
    "not_selling",
    "not_sold_there",
    "too_heavy",
    "too_many",
    "lines_refused",
]


class LineRefusedOut(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    variant: ShopVariantId
    error: LineError
    message: str


class RefusedOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    error: ExtensionError
    message: str
    lines: list[LineRefusedOut] = []


TRY_LATER = "Buying from abroad does not work at the moment. Please try again later."


def _refused(
    status: int, error: ExtensionError, message: str, lines: list[LineRefusedOut]
) -> Response:
    return json_response(status, msgspec.json.encode(RefusedOut(error, message, lines)))


def _faulty(status: int, error: ExtensionError) -> Response:
    """The shop's or the extension's fault, of which a buyer is told no more."""
    return _refused(status, error, TRY_LATER, [])


async def _signed_by(
    conn: Connection, request: Request, body: bytes, settings: Settings
) -> SellingShop | None:
    """The shop is held, shared, to the end of the transaction. One answer for a shop
    that is not there, one without a key and a wrong signature."""
    connection_id = parse_shop_id(request.headers.get(SHOP_HEADER, ""))
    if connection_id is None:
        return None
    shop = await share_selling_shop(conn, settings.secret_keys, connection_id)
    if shop is None:
        return None
    given = request.headers.get(SIGNATURE_HEADER, "")
    if not is_signed(shop.secret, request.method, request.url.path, body, given):
        return None
    return shop


def _typed(text: str | None) -> str | None:
    """One letter more than fits stays of a longer one, so the form still marks it. NUL
    is the one character PostgreSQL stores none of."""
    if text is None:
        return None
    return " ".join(text.replace("\x00", "").split())[: MAX_FIELD + 1] or None


def _details_of(sent: DetailsIn) -> Details:
    return Details(
        name=_typed(sent.name),
        email=_typed(sent.email),
        phone=_typed(sent.phone),
        line1=_typed(sent.line1),
        line2=_typed(sent.line2),
        city=_typed(sent.city),
        region=_typed(sent.region),
        postcode=_typed(sent.postcode),
    )


def _request_of(sent: CheckoutIn, frame_origin: str) -> ShopRequest:
    lines: list[ShopLine] = []
    for line in sent.lines:
        lines.append(ShopLine(line.variant, line.quantity))
    return ShopRequest(
        id=sent.request,
        sha256=hashlib.sha256(msgspec.json.encode(sent)).digest(),
        lines=tuple(lines),
        country=sent.country,
        cart_url=sent.cart_url,
        frame_origin=frame_origin,
        thank_you_url=sent.thank_you_url,
        details=None if sent.details is None else _details_of(sent.details),
    )


def _refusal(refused: InShopRefusal) -> Response:
    match refused:
        case NotSelling():
            words = "This shop does not sell abroad right now."
            return _refused(422, "not_selling", words, [])
        case NotSoldThere():
            words = "Some of this cannot be sent to that country."
            return _refused(422, "not_sold_there", words, [])
        case TooHeavy():
            words = "This is too much for one parcel. Please order fewer items."
            return _refused(422, "too_heavy", words, [])
        case TooMany():
            words = (
                f"One order from abroad has at most {MOST_LINES} different products,"
                f" and {MOST_OF_ONE} of each."
            )
            return _refused(422, "too_many", words, [])
        case ShopLinesRefused():
            return _lines_refused(refused)


def _lines_refused(refused: ShopLinesRefused) -> Response:
    lines: list[LineRefusedOut] = []
    for line in refused.lines:
        error: LineError = "too_few"
        if line.left is None:
            error, words = "not_sold", "This is not sold abroad."
        elif line.left == 0:
            words = "This is sold out."
        else:
            words = f"Only {line.left} left."
        lines.append(
            LineRefusedOut(variant=line.platform_variant_id, error=error, message=words)
        )
    words = "Some of your cart cannot be bought from abroad."
    return _refused(422, "lines_refused", words, lines)


async def post_checkout(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    # A slow sender must not hold the transaction open.
    body = await request.body()
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn) as tx,
    ):
        shop = await _signed_by(conn, request, body, settings)
        if shop is None:
            return _faulty(401, "not_signed")
        try:
            sent = msgspec.json.decode(body, type=CheckoutIn)
        except msgspec.DecodeError:
            return _faulty(400, "unreadable")
        frame_origin = origin_of(sent.cart_url)
        if frame_origin is None:
            return _faulty(400, "unreadable")
        asked = _request_of(sent, frame_origin)
        started = await start_in_shop(conn, shop, asked, settings.environment, now, rng)
        match started:
            case Checkout(session_id=session_id):
                public_id = session_public_id(session_id)
                origin = await checkout_address(conn, settings, shop.merchant_id)
            case RequestReused():
                return _faulty(409, "request_reused")
            case (
                NotSelling()
                | NotSoldThere()
                | TooHeavy()
                | TooMany()
                | ShopLinesRefused()
            ):
                tx.force_rollback = True
                return _refusal(started)
    answer = CheckoutOut(public_id, f"{origin}/c/{public_id}")
    return json_response(200, msgspec.json.encode(answer))


async def get_countries(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        shop = await _signed_by(conn, request, await request.body(), settings)
        if shop is None:
            return _faulty(401, "not_signed")
        covered = await countries_covered(conn, shop, settings.environment, now)
    return json_response(200, msgspec.json.encode(CountriesOut(covered)))


async def get_checkout(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        shop = await _signed_by(conn, request, await request.body(), settings)
        if shop is None:
            return _faulty(401, "not_signed")
        session_id = parse_session_id(request.path_params["session_id"])
        standing: CheckoutStanding | None = None
        if session_id is not None:
            standing = await checkout_standing(conn, shop, session_id, now)
    if standing is None:
        return _faulty(404, "no_such_checkout")
    return json_response(200, msgspec.json.encode(StandingOut(standing)))
