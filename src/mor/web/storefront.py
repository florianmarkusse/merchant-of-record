"""A merchant's storefront (docs/design-storefront.md §6), each on a host of its own, by
its slug or an address of the merchant's (docs/design-in-shop.md §3):

    GET  /                                     where the buyer is
    GET  /products/{product_id}                the same, for a link to one product
    GET  /{language}/{country}                 the products
    GET  /{language}/{country}/products/{product_id}
    GET  /{language}/{country}/cart
    POST /{language}/{country}/cart/lines      {"variant", "quantity"}, 0 takes it out
    POST /{language}/{country}/cart/total      asks for what the estimate lacks
    POST /{language}/{country}/cart/checkout   on to checkout, at another host
    GET  /{language}/{country}/terms, /returns, /contact
    GET  /brand/{color}.css                    a merchant's color, as a stylesheet

`?country=SG` on the first two answers where the buyer is. All of them but the last are
under `/preview/{token}` too, the merchant's private link before its storefront is live.

The cart's cookie is the only one we set: a random token, for this host alone. A page
only reads; whatever costs an ask starts from a form. All storefronts share a parent
domain, which `SameSite` takes for one site, so each form's origin is checked."""

import hmac
import random
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Annotated

import msgspec
from html_builder import Html
from msgspec import Meta
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from mor.catalog.seller_catalog import (
    SellerCatalog,
    categories_of,
    product_of_id,
    read_seller_catalog,
)
from mor.checkout.countries import countries_named, sold_into
from mor.checkout.records import CheckoutSession
from mor.config import Settings
from mor.db.connect import Connection, connect
from mor.hosts.names import without_port
from mor.hosts.serving import checkout_address, storefront_address
from mor.hosts.store import host_named
from mor.ids import HostName, StorefrontId, VariantId
from mor.markets.records import Country, MarketSet
from mor.markets.store import market_in_force
from mor.merchants.store import read_merchant
from mor.public_ids import parse_product_id, product_public_id, session_public_id
from mor.quote.inputs import Asked
from mor.quote.return_windows import return_window_for
from mor.shops import reading, registry
from mor.shops.store import media_origins_of
from mor.storefront.addresses import slug_at, storefront_origin
from mor.storefront.brands import brand_of
from mor.storefront.carts import (
    CartRefused,
    CartSet,
    cart_of,
    lock_cart,
    open_cart,
    set_quantity,
)
from mor.storefront.records import (
    CART_LIFETIME,
    MOST_LINES,
    MOST_OF_ONE,
    Cart,
    LockedCart,
    Storefront,
    StorefrontState,
)
from mor.storefront.selling import (
    EmptyCart,
    LinesRefused,
    NotSelling,
    NotSoldThere,
    TooHeavy,
    start_checkout,
)
from mor.storefront.showing import (
    View,
    ask_for_cart,
    shown_cart,
    shown_product,
    shown_products,
)
from mor.storefront.store import storefront_at, storefront_of
from mor.web import csp
from mor.web.brand_css import brand_css
from mor.web.forms import posted_form, same_origin
from mor.web.storefront_html import (
    LANGUAGE,
    InfoPage,
    Place,
    Said,
    Shop,
    cart_page,
    countries_page,
    country_path,
    home_page,
    info_page,
    message_page,
    product_page,
)


class LineForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    variant: VariantId
    quantity: Annotated[str, Meta(pattern="^[0-9]{1,3}$")]


def _page(page: Html, status: int = 200, *, csp_header: str | None = None) -> Response:
    # A cart is one person's, and a preview is private.
    headers = {"Cache-Control": "no-store"}
    if csp_header is not None:
        headers["Content-Security-Policy"] = csp_header
    return HTMLResponse(page.markup, status_code=status, headers=headers)


def _visit_page(visit: Visit, page: Html, status: int = 200) -> Response:
    origins = (*registry.image_origins(), *visit.media_origins)
    header = csp.storefront_policy(visit.checkout, origins)
    return _page(page, status, csp_header=header)


def _not_found() -> Response:
    return _page(message_page("Not found", "There is no such page here."), 404)


# --- whose shop, and from where ------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class Visit:
    shop: Shop
    market: MarketSet
    countries: tuple[Country, ...]  # we sell into, by name
    media_origins: tuple[str, ...]
    origin: str  # this storefront's address, its own or by its slug
    checkout: str  # where its cart goes on


@dataclass(frozen=True)
class _Entrance:
    base: str
    preview: bool


def _entrance(request: Request, found: Storefront) -> _Entrance | Response:
    """How the storefront is open to this visitor, or why it is not."""
    token = request.path_params.get("token")
    if token is not None:
        if not hmac.compare_digest(str(token).encode(), found.preview_token.encode()):
            return _not_found()
        match found.state:
            case StorefrontState.PREVIEW:
                return _Entrance(f"/preview/{token}", preview=True)
            case StorefrontState.LIVE | StorefrontState.PAUSED:
                return RedirectResponse("/", status_code=303)
            case StorefrontState.CLOSED:
                pass
    match found.state:
        case StorefrontState.LIVE | StorefrontState.PAUSED:
            return _Entrance("", preview=False)
        case StorefrontState.PREVIEW:
            if found.example:
                return _Entrance("", preview=True)
            return _page(
                message_page("Not open yet", "This shop has not opened yet."), 404
            )
        case StorefrontState.CLOSED:
            return _page(message_page("Closed", "This shop is closed."), 410)


async def _visit(
    conn: Connection, request: Request, settings: Settings, now: datetime
) -> Visit | Response:
    host = request.headers.get("host", "")
    slug = slug_at(settings, host)
    if slug is None:
        named = await host_named(conn, HostName(without_port(host)))
        assert named is not None, "only a storefront's host leads here (mor.web.hosts)"
        found = await storefront_of(conn, named.merchant_id)
    else:
        found = await storefront_at(conn, slug)
    if found is None:
        return _not_found()
    origin = await storefront_address(conn, settings, found)
    if slug is not None and origin != storefront_origin(settings, slug):
        moved = f"{origin}{request.url.path}"
        query = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse(f"{moved}{query}", status_code=303)
    entrance = _entrance(request, found)
    if isinstance(entrance, Response):
        return entrance
    market = await market_in_force(conn)
    seller = await read_merchant(conn, found.merchant_id)
    if market is None:
        return _page(message_page("Not available", "Please come back later."), 503)
    return Visit(
        shop=Shop(
            storefront=found,
            seller=seller,
            brand=await brand_of(conn, seller.id),
            base=entrance.base,
            preview=entrance.preview,
            selling=found.state == StorefrontState.LIVE,
        ),
        market=market,
        countries=countries_named(market, sold_into(market, now.date())),
        media_origins=await media_origins_of(conn, seller.id),
        origin=origin,
        checkout=await checkout_address(conn, settings, seller.id),
    )


def _country_in(visit: Visit, text: str) -> Country | None:
    for country in visit.countries:
        if country.iso2 == text:
            return country
    return None


@dataclass(frozen=True, kw_only=True)
class Stand:
    """A visit with its country, which every page but the first has in its address."""

    visit: Visit
    place: Place
    view: View
    catalog: SellerCatalog


async def _stand(
    conn: Connection, request: Request, settings: Settings, now: datetime
) -> Stand | Response:
    visit = await _visit(conn, request, settings, now)
    if isinstance(visit, Response):
        return visit
    country = _country_in(visit, str(request.path_params["country"]).upper())
    if country is None or request.path_params["language"] != LANGUAGE:
        return _not_found()
    catalog = await read_seller_catalog(
        conn, visit.shop.seller, categories_of(visit.market)
    )
    view = View(
        country=country.iso2,
        environment=settings.environment,
        now=now,
        preview=visit.shop.preview,
    )
    return Stand(
        visit=visit, place=Place(visit.shop, country), view=view, catalog=catalog
    )


# --- looking around ------------------------------------------------------------------


async def pick_country(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        visit = await _visit(conn, request, settings, now)
    if isinstance(visit, Response):
        return visit
    rest = ""
    if "product_id" in request.path_params:
        product_id = parse_product_id(request.path_params["product_id"])
        if product_id is None:
            return _not_found()
        rest = f"/products/{product_public_id(product_id)}"
    named = _country_in(visit, request.query_params.get("country", "").upper())
    if named is not None:
        path = country_path(visit.shop.base, named.iso2)
        return RedirectResponse(f"{path}{rest}", status_code=303)
    return _visit_page(visit, countries_page(visit.shop, visit.countries, rest))


async def home(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        stand = await _stand(conn, request, settings, now)
    if isinstance(stand, Response):
        return stand
    shown = shown_products(stand.catalog, stand.visit.market, stand.view)
    return _visit_page(stand.visit, home_page(stand.place, shown))


async def one_product(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    product_id = parse_product_id(request.path_params["product_id"])
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        stand = await _stand(conn, request, settings, now)
    if isinstance(stand, Response):
        return stand
    if product_id is None:
        return _not_found()
    product = product_of_id(stand.catalog, product_id)
    if product is None:
        return _not_found()
    shown = shown_product(stand.catalog, stand.visit.market, product, stand.view)
    if shown is None:
        return _not_found()
    return _visit_page(stand.visit, product_page(stand.place, shown))


async def info(
    request: Request,
    page: InfoPage,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
) -> Response:
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        stand = await _stand(conn, request, settings, now)
    if isinstance(stand, Response):
        return stand
    market = stand.visit.market
    window = return_window_for(market, stand.place.country.iso2, now.date())
    return _visit_page(stand.visit, info_page(stand.place, page, window))


async def brand_stylesheet(request: Request) -> Response:
    """Of any color: it says nothing of a shop, so it needs no look at one. A page's
    policy allows no style of its own (`mor.web.csp`)."""
    color = reading.brand_color(f"#{request.path_params['color']}")
    if color is None:
        return Response(status_code=404)
    return Response(
        brand_css(color),
        media_type="text/css",
        headers={"Cache-Control": "public, max-age=86400"},
    )


# --- the cart ------------------------------------------------------------------------


def _is_secure(settings: Settings) -> bool:
    return settings.storefront_origin.startswith("https://")


def _cookie_name(settings: Settings) -> str:
    # The prefix makes a browser refuse one that another storefront's host set for the
    # domain they share. It needs https, which a dev server has not.
    return "__Host-cart" if _is_secure(settings) else "cart"


def _keep_cart(response: Response, settings: Settings, token: str) -> None:
    """Strictly needed for the cart, so it asks for no consent."""
    response.set_cookie(
        _cookie_name(settings),
        token,
        max_age=int(CART_LIFETIME.total_seconds()),
        path="/",
        secure=_is_secure(settings),
        httponly=True,
        samesite="lax",
    )


async def _cart(
    conn: Connection,
    request: Request,
    settings: Settings,
    storefront_id: StorefrontId,
    now: datetime,
) -> Cart | None:
    token = request.cookies.get(_cookie_name(settings))
    return None if token is None else await cart_of(conn, storefront_id, token, now)


async def _cart_response(
    conn: Connection,
    stand: Stand,
    cart: Cart | None,
    said: Said | None = None,
    notice: str = "",
    status: int = 200,
) -> Response:
    shown = await shown_cart(conn, stand.visit.market, stand.catalog, cart, stand.view)
    return _visit_page(
        stand.visit, cart_page(stand.place, cart, shown, said, notice), status
    )


async def show_cart(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    said: Said | None = None
    if request.query_params.get("said") == "at_checkout":
        said = "at_checkout"
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        stand = await _stand(conn, request, settings, now)
        if isinstance(stand, Response):
            return stand
        cart = await _cart(conn, request, settings, stand.visit.shop.storefront.id, now)
        return await _cart_response(conn, stand, cart, said)


async def _work_out(
    conn: Connection, stand: Stand, cart: Cart | None, now: datetime, rng: random.Random
) -> str:
    """Asks for what the cart's estimate lacks, and gives the cart page's address."""
    page = f"{country_path(stand.place.shop.base, stand.place.country.iso2)}/cart"
    async with transaction(conn) as tx:
        shown = await shown_cart(
            conn, stand.visit.market, stand.catalog, cart, stand.view
        )
        asked = await ask_for_cart(conn, stand.catalog, shown, now, rng)
        if asked is None or isinstance(asked, Asked):
            return page
        tx.force_rollback = True
    return f"{page}?said=at_checkout"


def _why_not_set(refused: CartRefused) -> str:
    match refused.reason:
        case "too_many_lines":
            return f"A cart holds at most {MOST_LINES} different products."
        case "too_many_of_one":
            return f"You can order at most {MOST_OF_ONE} of one product."


@dataclass(frozen=True)
class _Changed:
    cart: Cart
    token: str


async def _change_line(
    conn: Connection,
    request: Request,
    settings: Settings,
    storefront_id: StorefrontId,
    line: LineForm,
    now: datetime,
    rng: random.Random,
) -> _Changed | CartRefused:
    """In the buyer's cart, or a new one where it has none in force."""
    async with transaction(conn) as tx:
        token = request.cookies.get(_cookie_name(settings))
        held = await _cart(conn, request, settings, storefront_id, now)
        locked: LockedCart | None = None
        if held is not None:
            locked = await lock_cart(conn, held.id, now)
        if locked is None or token is None:
            opened = await open_cart(conn, storefront_id, now, rng)
            token = opened.token
            locked = await lock_cart(conn, opened.id, now)
            assert locked is not None, "opened just now"
        quantity = int(line.quantity)
        result = await set_quantity(conn, locked, line.variant, quantity, now)
        match result:
            case CartRefused():
                tx.force_rollback = True
                return result
            case CartSet():
                pass
        changed = await cart_of(conn, storefront_id, token, now)
        assert changed is not None, "changed just now"
    return _Changed(changed, token)


async def post_line(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    line = await posted_form(request, LineForm)
    if isinstance(line, Response):
        return line
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        stand = await _stand(conn, request, settings, now)
        if isinstance(stand, Response):
            return stand
        storefront_id = stand.visit.shop.storefront.id
        changed = await _change_line(
            conn, request, settings, storefront_id, line, now, rng
        )
        if isinstance(changed, CartRefused):
            cart = await _cart(conn, request, settings, storefront_id, now)
            words = _why_not_set(changed)
            return await _cart_response(conn, stand, cart, notice=words, status=400)
        page = await _work_out(conn, stand, changed.cart, now, rng)
    response = RedirectResponse(page, status_code=303)
    _keep_cart(response, settings, changed.token)
    return response


async def post_total(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        stand = await _stand(conn, request, settings, now)
        if isinstance(stand, Response):
            return stand
        cart = await _cart(conn, request, settings, stand.visit.shop.storefront.id, now)
        page = await _work_out(conn, stand, cart, now, rng)
    return RedirectResponse(page, status_code=303)


async def post_checkout(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    """Decided under the locks (`mor.storefront.selling`): what the page showed may have
    changed since, and the cart's page then says how."""
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        async with transaction(conn):
            stand = await _stand(conn, request, settings, now)
            if isinstance(stand, Response):
                return stand
            shop = stand.visit.shop
            path = country_path(shop.base, stand.place.country.iso2)
            cart = await _cart(conn, request, settings, shop.storefront.id, now)
            locked = None if cart is None else await lock_cart(conn, cart.id, now)
            started = (
                EmptyCart()
                if locked is None
                else await start_checkout(
                    conn,
                    locked,
                    stand.place.country.iso2,
                    f"{stand.visit.origin}{path}/cart",
                    now,
                    rng,
                )
            )
        match started:
            case CheckoutSession(id=session_id):
                checkout = f"{stand.visit.checkout}/c/{session_public_id(session_id)}"
                return RedirectResponse(checkout, status_code=303)
            case EmptyCart() | LinesRefused() | TooHeavy():
                words = "Your cart has changed. Look at it again, please."
            case NotSoldThere():
                words = "Some of this cannot be sent to that country."
            case NotSelling():
                words = "This shop takes no new orders right now."
        # What the refusal was decided on is newer than what was read above.
        catalog = await read_seller_catalog(
            conn, shop.seller, categories_of(stand.visit.market)
        )
        cart = await _cart(conn, request, settings, shop.storefront.id, now)
        now_as_it_is = replace(stand, catalog=catalog)
        return await _cart_response(conn, now_as_it_is, cart, notice=words, status=409)
