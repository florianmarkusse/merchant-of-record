"""The buyer's checkout page handlers (`/c/{session}`, docs/design-quote.md
§5, 4d-2; paying, docs/design-payments.md §4). The session link is its own
bearer token, for that cart only; there are no cookies. POSTs pass the
same-origin check, and answer with a 303 back to the page, or the page
with its errors.

The address is personal data: it is never logged.
"""

import random
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import msgspec
import sync_kit.sse
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.types import ASGIApp
from sync_kit.wire import Reload, Update, encode, morph

from mor.audit import Actor, ActorKind
from mor.catalog.quantities import SoldOut, supplies_of, to_take
from mor.checkout.addresses import Address, AddressErrors, parse_address
from mor.checkout.countries import countries_named, open_for
from mor.checkout.details import Fitted, details_values, find_details, fitted
from mor.checkout.flow import (
    Decided,
    NoSession,
    SessionOver,
    TooManyAddresses,
    Waiting,
    refresh_quote,
    shown_as_over,
    submit_address,
)
from mor.checkout.quotes import MadeQuote, RefusedQuote, read_quote
from mor.checkout.records import AfterPayment, CheckoutSession, SessionState
from mor.checkout.sessions import address_country, find_address, find_session
from mor.config import Settings
from mor.db.connect import Connection, connect
from mor.ids import ActorId, CheckoutSessionId, CountryCode
from mor.live_topics import checkout_topic
from mor.markets.records import MarketSet
from mor.markets.store import market_in_force
from mor.merchants.records import KybState
from mor.merchants.store import read_merchant
from mor.orders.store import order_by_session
from mor.payments.attempts import Attempt, session_attempts
from mor.payments.flow import (
    AlreadyPaying,
    NotPayable,
    Paying,
    pay,
    pay_another_way,
    wanted_of,
)
from mor.payments.transitions import AttemptState
from mor.psp import registry
from mor.psp.accounts import read_psp_account, route_for
from mor.psp.port import CardFields, PaymentMethod
from mor.public_ids import parse_session_id, session_public_id
from mor.storefront.store import may_be_paid
from mor.web.buyer_html import (
    BuyerView,
    address_values,
    render_buyer_page,
    waiting_status,
)
from mor.web.buyer_layout import WAITING_STATUS_ID
from mor.web.forms import posted_form, read_form, same_origin
from mor.web.live import Live


TOO_MANY = "This checkout has had too many addresses. Please start again from the shop."


def _not_found() -> Response:
    return Response("This checkout link is not valid.", status_code=404)


def _session_id(request: Request) -> CheckoutSessionId | None:
    return parse_session_id(request.path_params["session_id"])


# The buyer's own steps are recorded as the session link's: no account.
BUYER = Actor(ActorKind.SYSTEM, ActorId("buyer"))


def status_text(session: CheckoutSession, attempt: Attempt | None) -> str:
    """What the waiting script compares: any change in it is news."""
    attempt_part = "-" if attempt is None else f"{attempt.id.hex}:{attempt.state}"
    quote_part = "-" if session.quote_id is None else session.quote_id.hex
    return f"{session.state}:{quote_part}:{attempt_part}"


async def _latest_attempt(
    conn: Connection, session_id: CheckoutSessionId
) -> Attempt | None:
    attempts = await session_attempts(conn, session_id)
    return attempts[-1] if attempts else None


def countries_for(
    market: MarketSet, session: CheckoutSession, now: datetime
) -> frozenset[CountryCode]:
    """Countries this cart may be sent to: open for every line's category,
    and with an address rule."""
    categories = {line.category for line in session.lines}
    return open_for(market, categories, now.date())


_COUNTRY = re.compile(r"[A-Z]{2}")


def _country_asked(request: Request) -> CountryCode | None:
    """The one the buyer picked in its shop's page, which shows this one in a frame."""
    given = request.query_params.get("country", "").upper()
    return CountryCode(given) if _COUNTRY.fullmatch(given) else None


async def _form(
    conn: Connection,
    session: CheckoutSession,
    address: Address | None,
    asked: CountryCode | None,
    countries: frozenset[CountryCode],
) -> Fitted:
    """The address form as far as it is filled in: with the newest address, else with
    what the buyer typed in the shop."""
    if address is not None:
        return fitted(address_values(address), asked or address.country, countries)
    country = asked or session.country
    if country is None:
        return Fitted({}, {})
    details = await find_details(conn, session.id)
    values = {} if details is None else details_values(details)
    return fitted(values, country, countries)


async def _view(
    conn: Connection,
    settings: Settings,
    session: CheckoutSession,
    market: MarketSet,
    now: datetime,
    option_key: str,
    asked: CountryCode | None = None,
    values: dict[str, str] | None = None,
    errors: AddressErrors | None = None,
    notice: str | None = None,
) -> BuyerView:
    seller = await read_merchant(conn, session.merchant_id)
    countries = countries_for(market, session, now)
    given: Address | None = None
    if session.address_id is not None:
        given = await find_address(conn, session.address_id)
    quote: MadeQuote | None = None
    refused: RefusedQuote | None = None
    # A price, or none, for another country than the one picked since says nothing.
    moved = asked is not None and given is not None and given.country != asked
    if session.quote_id is not None and not moved:
        stored = await read_quote(conn, session.quote_id)
        if isinstance(stored, MadeQuote):
            quote = stored
        elif isinstance(stored, RefusedQuote):
            refused = stored
    methods: tuple[PaymentMethod, ...] = ()
    if quote is not None:
        country = await address_country(conn, quote.address_id)
        routed = await route_for(conn, session.merchant_id, country, now)
        if routed is not None:
            methods = routed.account.methods
    if values is None:
        form = await _form(conn, session, given, asked, countries)
        values, errors = form.values, form.left_out
    still_sold = await may_be_paid(conn, session)
    # Only to show it: the pay step asks it under its locks.
    wanted = wanted_of(session.lines)
    enough = to_take(await supplies_of(conn, list(wanted)), wanted)
    attempt = await _latest_attempt(conn, session.id)
    card_fields: CardFields | None = None
    if (
        session.state == SessionState.PAYING
        and attempt is not None
        and attempt.state == AttemptState.ACTION_REQUIRED
        and attempt.action is not None
    ):
        if attempt.action.fields_secret is not None:
            account = await read_psp_account(conn, attempt.psp_account_id)
            card_fields = registry.card_fields(settings, account)
    return BuyerView(
        session=session,
        public_id=session_public_id(session.id),
        merchant_name=seller.display_name,
        countries=countries_named(market, countries),
        values=values,
        errors=errors or {},
        notice=notice,
        quote=quote,
        refused=refused,
        option_key=option_key,
        now=now,
        attempt=attempt,
        methods=methods,
        takes_payments=seller.kyb_state == KybState.APPROVED and still_sold,
        sold_out=isinstance(enough, SoldOut),
        status=status_text(session, attempt),
        card_fields=card_fields,
    )


async def buyer_page(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    session_id = _session_id(request)
    if session_id is None:
        return _not_found()
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        session = await find_session(conn, session_id)
        if session is None:
            return _not_found()
        if shown_as_over(session, now):
            return RedirectResponse(session.cancel_url, status_code=303)
        if session.state == SessionState.COMPLETED:
            landing = await _landing(conn, session, now)
            if landing is not None:
                return RedirectResponse(landing, status_code=303)
        market = await market_in_force(conn)
        if market is None:
            return Response("Checkout is not available right now.", status_code=503)
        view = await _view(
            conn,
            settings,
            session,
            market,
            now,
            request.query_params.get("option", ""),
            _country_asked(request),
        )
    return HTMLResponse(render_buyer_page(view).markup)


def with_session_id(url: str, session_id: CheckoutSessionId) -> str:
    """The merchant's return URL with our `session_id` set in its query; any
    other query and the fragment are kept."""
    parts = urlsplit(url)
    query: list[str] = []
    for name, value in parse_qsl(parts.query, keep_blank_values=True):
        if name != "session_id":
            query.append(urlencode({name: value}))
    query.append(urlencode({"session_id": session_public_id(session_id)}))
    return urlunsplit(parts._replace(query="&".join(query)))


async def _landing(
    conn: Connection, session: CheckoutSession, now: datetime
) -> str | None:
    """Where a paid session sends the buyer, by its `after_payment`
    (docs/design-payments.md §6); None: the plain "paid" page. `completed`
    is only ever set after the PSP's capture, never on the browser's word.
    The order page only while the session would have lived, so a forwarded
    checkout link does not show the invoice and address for ever."""
    match session.after_payment:
        case AfterPayment.MERCHANT_PAGE:
            return with_session_id(session.return_url, session.id)
        case AfterPayment.OUR_PAGE:
            if now >= session.expires_at:
                return None
            order = await order_by_session(conn, session.id)
            assert order is not None, f"completed session {session.id} has no order"
            return f"/o/{order.buyer_token}"


async def post_address(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    session_id = _session_id(request)
    if session_id is None:
        return _not_found()
    values = await read_form(request, dict[str, str])
    if values is None:
        return Response("bad form", status_code=400)
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        async with transaction(conn):
            session = await find_session(conn, session_id)
            if session is None:
                return _not_found()
            if shown_as_over(session, now):
                return RedirectResponse(session.cancel_url, status_code=303)
            market = await market_in_force(conn)
            if market is None:
                return Response("Checkout is not available right now.", status_code=503)
            parsed = parse_address(values, countries_for(market, session, now))
            if isinstance(parsed, dict):
                view = await _view(
                    conn, settings, session, market, now, "", None, values, parsed
                )
                return HTMLResponse(render_buyer_page(view).markup, status_code=400)
            # A refusal comes before its first write.
            result = await submit_address(
                conn, session_id, parsed, settings.environment, now, rng
            )
        match result:
            case NoSession():
                return _not_found()
            case SessionOver():
                return RedirectResponse(session.cancel_url, status_code=303)
            case TooManyAddresses():
                view = await _view(
                    conn,
                    settings,
                    session,
                    market,
                    now,
                    "",
                    None,
                    values,
                    None,
                    TOO_MANY,
                )
                return HTMLResponse(render_buyer_page(view).markup, status_code=429)
            case Decided() | Waiting():
                pass  # the page shows the quote, or what it waits for
    return RedirectResponse(_page_url(session_id), status_code=303)


async def post_refresh(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    session_id = _session_id(request)
    if session_id is None:
        return _not_found()
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        result = await refresh_quote(conn, session_id, settings.environment, now, rng)
        if isinstance(result, NoSession):
            return _not_found()
    return RedirectResponse(_page_url(session_id), status_code=303)


class PayForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    option: str
    method: str


def _page_url(session_id: CheckoutSessionId) -> str:
    return f"/c/{session_public_id(session_id)}"


async def post_pay(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    """Pay the shown option: an attempt is made and the page waits for the
    PSP. Every check is taken again under the session's lock."""
    form = await posted_form(request, PayForm)
    if isinstance(form, Response):
        return form
    session_id = _session_id(request)
    if session_id is None:
        return _not_found()
    page = _page_url(session_id)
    return_url = str(request.base_url).rstrip("/") + page
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        result = await pay(
            conn, session_id, form.option, form.method, return_url, BUYER, now, rng
        )
    match result:
        case Paying():
            pass
        case AlreadyPaying():
            pass  # a double submit: the page shows it
        case NotPayable(reason=reason):
            match reason:
                case "no_session":
                    return _not_found()
                case "unknown_option" | "unknown_method":
                    return Response("bad form", status_code=400)
                case (
                    "not_quoted"
                    | "session_over"
                    | "quote_lapsed"
                    | "no_route"
                    | "merchant_not_approved"
                    | "storefront_closed"
                    | "shop_left"
                    | "sold_out"
                ):
                    pass  # the page shows why, as it now stands
    return RedirectResponse(page, status_code=303)


async def post_another_way(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    session_id = _session_id(request)
    if session_id is None:
        return _not_found()
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        # Cancel asked, or nothing to cancel: the page shows it as it is.
        await pay_another_way(conn, session_id, BUYER, now, rng)
    return RedirectResponse(_page_url(session_id), status_code=303)


async def checkout_events(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    runtime: Live | None,
) -> ASGIApp:
    """SSE stream for the buyer's waiting page: reloads once state moves."""
    if runtime is None:
        return Response(status_code=404)
    session_id = _session_id(request)
    if session_id is None:
        return _not_found()
    now = runtime.clock()
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        session = await find_session(conn, session_id)
        if session is None:
            return _not_found()
        initial_attempt = await _latest_attempt(conn, session_id)
    if shown_as_over(session, now):
        return Response(encode(Reload()), media_type="text/event-stream")
    seen = request.query_params.get("status") or status_text(session, initial_attempt)
    expires_at = session.expires_at

    async def render() -> Update:
        current_now = runtime.clock()
        async with await connect(
            settings.database_url, open_connection=open_connection
        ) as conn:
            current = await find_session(conn, session_id)
            if current is None or shown_as_over(current, current_now):
                return Reload()
            attempt = await _latest_attempt(conn, session_id)
        if status_text(current, attempt) != seen:
            return Reload()
        return morph(waiting_status(current, attempt), WAITING_STATUS_ID)

    return sync_kit.sse.response(
        runtime.hub,
        (checkout_topic(session_id),),
        render,
        sync_kit.sse.Stream(
            tasks=runtime.tasks,
            clock=runtime.clock,
            sleep=runtime.sleep,
            expires_at=expires_at,
        ),
    )
