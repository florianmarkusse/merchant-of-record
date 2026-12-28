"""Our pages in a shop's admin (docs/design-storefront.md §9), fetched by the shell's
script (`ts/shop_app.ts`) with the platform's session as the bearer:

    GET  /shops/{app_id}/products                        what each still needs
    GET  /shops/{app_id}/products/{product_id}           one, with its prices abroad
    POST /shops/{app_id}/products/{product_id}/own       {"origin", "weight_g", "maker"}
    POST /shops/{app_id}/products/{product_id}/ask       {"variant", "country"}
    GET  /shops/{app_id}/defaults
    POST /shops/{app_id}/defaults                        {"origin", "maker"}
    POST /shops/{app_id}/makers                          a maker, and "as_default"
    POST /shops/{app_id}/type-weights                    {"product_type", "weight_g"}
    POST /shops/{app_id}/prices                          {"setting_number", "reading",
                                                         "rate"}
    GET  /shops/{app_id}/boxes
    POST /shops/{app_id}/boxes                           one box, by its name
    POST /shops/{app_id}/boxes/remove                    {"name"}

What a form leaves empty is taken away. One that did its work leads to a page, whose
address says what was done (`Said`); one we cannot read is answered with 422, and the
script keeps what was typed. Every form is written under `lock_entry`, which refuses it
once the shop is uninstalled. `ask` enters nothing: it starts lookups of ours. The
storefront's pages are in `mor.web.shop_storefront`, and how many it sells in
`mor.web.shop_quantities`."""

import random
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from typing import Annotated, Literal

import msgspec
from msgspec import Meta
from postgresql_kit.connection import Connect, transaction
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from mor.catalog.abroad import abroad
from mor.catalog.asking import CannotPrice, NoSuchChoice, NothingToAsk, ask_abroad
from mor.catalog.boxes import Box, boxes_in_force, set_boxes
from mor.catalog.defaults import (
    MakerDetails,
    NoSuchMaker,
    NoSuchProduct,
    OwnFacts,
    add_maker,
    catalog_defaults,
    remove_type_weight,
    set_own_facts,
    set_shop_defaults,
    set_type_weight,
)
from mor.catalog.entering import LockedEntry, lock_entry
from mor.catalog.seller_catalog import (
    categories_of,
    chosen_category,
    product_of_id,
    read_seller_catalog,
)
from mor.catalog.shop_prices import (
    Answered,
    AsListed,
    SettingChanged,
    TaxAnswer,
    TaxTakenOut,
    answer_prices,
)
from mor.config import Settings
from mor.db.connect import Connection, connect
from mor.ids import CountryCode, MakerId, VariantId
from mor.markets.store import market_in_force
from mor.public_ids import parse_product_id, product_public_id
from mor.quote.estimates import LimitReached
from mor.quote.inputs import Asked
from mor.quote.refusals import Refusal
from mor.shops.store import platform_products_of
from mor.web.forms import read_form
from mor.web.shop_html import (
    EMPTY_BOX_GRAMS,
    GRAMS,
    MILLIMETRES,
    MOST_BOXES,
    NAME_MAX,
    PERCENT,
    Said,
    View,
    boxes_page,
    defaults_page,
    product_page,
    products_page,
)
from mor.web.shop_layout import base_of, not_connected, not_found, refused_form
from mor.web.shop_session import Visitor, actor_of, visitor_of


# Something to read, and no NUL, which PostgreSQL stores in no text.
type Name = Annotated[
    str, Meta(pattern=r"^[^\x00]*[^\s\x00][^\x00]*$", max_length=NAME_MAX)
]
# As the shop gave it, so longer than a name of ours.
type ProductType = Annotated[str, Meta(pattern=r"^[^\x00]+$", max_length=1000)]
type Country = Annotated[str, Meta(pattern="^[A-Z]{2}$")]
type Grams = Annotated[str, Meta(pattern=f"^({GRAMS})$")]
type Millimetres = Annotated[str, Meta(pattern=f"^({MILLIMETRES})$")]


# `read_form` leaves an empty field out.
class DefaultsForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    origin: Country | None = None
    maker: MakerId | None = None


class OwnForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    origin: Country | None = None
    weight_g: Grams | None = None
    maker: MakerId | None = None


class AskForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    variant: VariantId
    country: Country


class MakerForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    name: Name
    line1: Name
    city: Name
    country: Country
    line2: Name | None = None
    region: Name | None = None
    postcode: Name | None = None
    as_default: Literal["yes"] | None = None


class TypeWeightForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    product_type: ProductType
    weight_g: Grams | None = None


class PricesForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    setting_number: Annotated[str, Meta(pattern="^[0-9]{1,9}$")]
    reading: Literal["as_listed", "tax_taken_out"]
    rate: Annotated[str, Meta(pattern=f"^({PERCENT})$")] | None = None


class BoxForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    name: Name
    length_mm: Millimetres
    width_mm: Millimetres
    height_mm: Millimetres
    weight_g: Annotated[str, Meta(pattern=f"^({EMPTY_BOX_GRAMS})$")]
    max_goods_g: Grams


class RemoveBoxForm(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    name: Name


UNREADABLE = "Not saved: check that each field is filled in as it says."


# --- the pages -----------------------------------------------------------------------


async def view_of(conn: Connection, request: Request, visitor: Visitor) -> View:
    market = await market_in_force(conn)
    said: Said | None = None
    for each in Said:
        if request.query_params.get("said") == each.value:
            said = each
    return View(
        visitor=visitor,
        market=market,
        catalog=await read_seller_catalog(conn, visitor.seller, categories_of(market)),
        in_shop=await platform_products_of(conn, visitor.connection_id),
        said=said,
    )


async def page(
    request: Request,
    which: Literal["products", "defaults", "boxes"],
    settings: Settings,
    open_connection: Connect,
    now: datetime,
) -> Response:
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        visitor = await visitor_of(conn, request, settings, now)
        if isinstance(visitor, Response):
            return visitor
        view = await view_of(conn, request, visitor)
    match which:
        case "products":
            return products_page(view)
        case "defaults":
            return defaults_page(view)
        case "boxes":
            return boxes_page(view)


async def one_product(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    async with await connect(
        settings.database_url, open_connection=open_connection
    ) as conn:
        visitor = await visitor_of(conn, request, settings, now)
        if isinstance(visitor, Response):
            return visitor
        product_id = parse_product_id(request.path_params["product_id"])
        if product_id is None:
            return not_found()
        view = await view_of(conn, request, visitor)
        product = product_of_id(view.catalog, product_id)
        if product is None:
            return not_found()
        prices = None
        if view.market is not None:
            prices = await abroad(
                conn,
                view.market,
                view.catalog.facts,
                product,
                chosen_category(view.catalog, product),
                settings.environment,
                now,
            )
    return product_page(view, product, prices)


# --- the forms -----------------------------------------------------------------------


def lead_to(visitor: Visitor, path: str, said: Said) -> Response:
    return RedirectResponse(
        f"{base_of(visitor.app.id)}/{path}?said={said}", status_code=303
    )


@dataclass(frozen=True)
class Entering[Form]:
    visitor: Visitor
    entry: LockedEntry
    sent: Form


async def read_entering[Form](
    conn: Connection,
    request: Request,
    form_type: type[Form],
    settings: Settings,
    now: datetime,
) -> Entering[Form] | Response:
    """What every form that enters something begins its transaction with."""
    visitor = await visitor_of(conn, request, settings, now)
    if isinstance(visitor, Response):
        return visitor
    sent = await read_form(request, form_type)
    if sent is None:
        return refused_form(UNREADABLE)
    entry = await lock_entry(conn, visitor.connection_id)
    if not isinstance(entry, LockedEntry):
        return not_connected()
    return Entering(visitor, entry, sent)


async def _is_country(conn: Connection, code: str | None) -> bool:
    """Whether the form offered it; leaving it empty is always offered."""
    if code is None:
        return True
    market = await market_in_force(conn)
    if market is None:
        return False
    return any(country.iso2 == code for country in market.countries)


def _country(code: str | None) -> CountryCode | None:
    return None if code is None else CountryCode(code)


async def post_defaults(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        entering = await read_entering(conn, request, DefaultsForm, settings, now)
        if isinstance(entering, Response):
            return entering
        sent = entering.sent
        if not await _is_country(conn, sent.origin):
            return refused_form(UNREADABLE)
        actor = actor_of(entering.visitor.opened)
        refused = await set_shop_defaults(
            conn, entering.entry, _country(sent.origin), sent.maker, actor, now
        )
    said = Said.SAVED if refused is None else Said.MAKER_GONE
    return lead_to(entering.visitor, "defaults", said)


async def post_own(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    product_id = parse_product_id(request.path_params["product_id"])
    if product_id is None:
        return not_found()
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        entering = await read_entering(conn, request, OwnForm, settings, now)
        if isinstance(entering, Response):
            return entering
        sent = entering.sent
        if not await _is_country(conn, sent.origin):
            return refused_form(UNREADABLE)
        own = OwnFacts(
            _country(sent.origin),
            None if sent.weight_g is None else int(sent.weight_g),
            sent.maker,
        )
        actor = actor_of(entering.visitor.opened)
        refused = await set_own_facts(conn, entering.entry, product_id, own, actor, now)
    path = f"products/{product_public_id(product_id)}"
    match refused:
        case None:
            return lead_to(entering.visitor, path, Said.SAVED)
        case NoSuchMaker():
            return lead_to(entering.visitor, path, Said.MAKER_GONE)
        case NoSuchProduct():
            return not_found()


def _stripped(text: str | None) -> str | None:
    return None if text is None else text.strip()


async def post_maker(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        entering = await read_entering(conn, request, MakerForm, settings, now)
        if isinstance(entering, Response):
            return entering
        sent, entry = entering.sent, entering.entry
        if not await _is_country(conn, sent.country):
            return refused_form(UNREADABLE)
        actor = actor_of(entering.visitor.opened)
        maker = MakerDetails(
            name=sent.name.strip(),
            line1=sent.line1.strip(),
            line2=_stripped(sent.line2),
            city=sent.city.strip(),
            region=_stripped(sent.region),
            postcode=_stripped(sent.postcode),
            country=CountryCode(sent.country),
        )
        maker_id = await add_maker(conn, entry, maker, actor, now, rng)
        if sent.as_default is not None:
            defaults = await catalog_defaults(conn, entry.merchant_id)
            refused = await set_shop_defaults(
                conn, entry, defaults.origin_country, maker_id, actor, now
            )
            assert refused is None, "the maker was added above"
    return lead_to(entering.visitor, "defaults", Said.SAVED)


async def post_type_weight(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        entering = await read_entering(conn, request, TypeWeightForm, settings, now)
        if isinstance(entering, Response):
            return entering
        sent, entry = entering.sent, entering.entry
        if sent.weight_g is None:
            await remove_type_weight(conn, entry, sent.product_type)
            return lead_to(entering.visitor, "defaults", Said.REMOVED)
        actor = actor_of(entering.visitor.opened)
        await set_type_weight(
            conn, entry, sent.product_type, int(sent.weight_g), actor, now
        )
    return lead_to(entering.visitor, "defaults", Said.SAVED)


def _tax_answer(sent: PricesForm) -> TaxAnswer | None:
    """None: no rate, or none above zero, where one is needed."""
    match sent.reading:
        case "as_listed":
            return AsListed()
        case "tax_taken_out":
            if sent.rate is None:
                return None
            rate = Fraction(sent.rate.replace(",", ".")) / 100
            return TaxTakenOut(rate) if rate > 0 else None


async def post_prices(
    request: Request, settings: Settings, open_connection: Connect, now: datetime
) -> Response:
    """For the shop it is sent from, and no other of the merchant's."""
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        entering = await read_entering(conn, request, PricesForm, settings, now)
        if isinstance(entering, Response):
            return entering
        answer = _tax_answer(entering.sent)
        if answer is None:
            return refused_form("Not saved: name the tax your prices include.")
        answered = await answer_prices(
            conn,
            entering.entry,
            entering.visitor.connection_id,
            int(entering.sent.setting_number),
            answer,
            actor_of(entering.visitor.opened),
            now,
        )
    match answered:
        case Answered():
            return lead_to(entering.visitor, "products", Said.ANSWERED)
        case SettingChanged():
            return lead_to(entering.visitor, "products", Said.SETTING_CHANGED)


async def post_box(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    """In the place of the one with its name, or after the others."""
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        entering = await read_entering(conn, request, BoxForm, settings, now)
        if isinstance(entering, Response):
            return entering
        sent, entry = entering.sent, entering.entry
        given = Box(
            name=sent.name.strip(),
            length_mm=int(sent.length_mm),
            width_mm=int(sent.width_mm),
            height_mm=int(sent.height_mm),
            weight_g=int(sent.weight_g),
            max_goods_g=int(sent.max_goods_g),
        )
        boxes: list[Box] = []
        is_known = False
        for box in await boxes_in_force(conn, entry.merchant_id):
            if box.name == given.name:
                is_known = True
                boxes.append(given)
            else:
                boxes.append(box)
        if not is_known:
            if len(boxes) >= MOST_BOXES:
                return refused_form(
                    f"Not saved: {MOST_BOXES} boxes at most. Remove one first."
                )
            boxes.append(given)
        actor = actor_of(entering.visitor.opened)
        await set_boxes(conn, entry, tuple(boxes), actor, now, rng)
    return lead_to(entering.visitor, "boxes", Said.SAVED)


async def post_box_removal(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn),
    ):
        entering = await read_entering(conn, request, RemoveBoxForm, settings, now)
        if isinstance(entering, Response):
            return entering
        boxes: list[Box] = []
        for box in await boxes_in_force(conn, entering.entry.merchant_id):
            if box.name != entering.sent.name:
                boxes.append(box)
        actor = actor_of(entering.visitor.opened)
        await set_boxes(conn, entering.entry, tuple(boxes), actor, now, rng)
    return lead_to(entering.visitor, "boxes", Said.REMOVED)


async def post_ask(
    request: Request,
    settings: Settings,
    open_connection: Connect,
    now: datetime,
    rng: random.Random,
) -> Response:
    """Ask for what one estimate lacks; the worker makes the calls."""
    product_id = parse_product_id(request.path_params["product_id"])
    if product_id is None:
        return not_found()
    async with (
        await connect(settings.database_url, open_connection=open_connection) as conn,
        transaction(conn) as tx,
    ):
        visitor = await visitor_of(conn, request, settings, now)
        if isinstance(visitor, Response):
            return visitor
        sent = await read_form(request, AskForm)
        if sent is None:
            return refused_form(UNREADABLE)
        asked = await ask_abroad(
            conn,
            visitor.seller,
            product_id,
            sent.variant,
            CountryCode(sent.country),
            settings.environment,
            actor_of(visitor.opened),
            now,
            rng,
        )
        if not isinstance(asked, Asked):
            tx.force_rollback = True
    match asked:
        case Asked():
            said = Said.ASKED
        case NoSuchChoice():
            return not_found()
        case CannotPrice():
            said = Said.CANNOT_PRICE
        case NothingToAsk():
            said = Said.NOTHING_TO_ASK
        case LimitReached():
            said = Said.LIMIT_REACHED
        case Refusal():
            said = Said.CANNOT_ASK
    return lead_to(visitor, f"products/{product_public_id(product_id)}", said)
