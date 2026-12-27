"""What a merchant enters from our app in its shop, for the serial and the concurrent
runs of the sync (docs/design-storefront.md §4, §9): a form it is shown now, and sends
now or some steps later."""

import random
from dataclasses import dataclass
from datetime import datetime
from fractions import Fraction
from typing import Literal

from postgresql_kit.connection import transaction

from mor.audit import Actor, ActorKind
from mor.catalog.boxes import Box, set_boxes
from mor.catalog.defaults import (
    MakerDetails,
    NoSuchMaker,
    NoSuchProduct,
    OwnFacts,
    add_maker,
    makers_of,
    remove_type_weight,
    set_own_facts,
    set_shop_defaults,
    set_type_weight,
)
from mor.catalog.entering import ShopLeft, lock_entry
from mor.catalog.shop_prices import (
    Answered,
    AsListed,
    SettingChanged,
    TaxTakenOut,
    answer_prices,
    shop_prices_of,
)
from mor.catalog.store import products_of
from mor.db.connect import Connection
from mor.ids import (
    ActorId,
    CountryCode,
    MakerId,
    MerchantId,
    ProductId,
    ShopConnectionId,
)


MERCHANT = Actor(ActorKind.MERCHANT_SHOP, ActorId("person-1"))
WEAVER = MakerDetails(
    name="Weaver Co.",
    line1="1 Loom Street",
    line2=None,
    city="Hue",
    region=None,
    postcode=None,
    country=CountryCode("VN"),
)
TYPES = ("Shirts", "Scarves")

type What = Literal[
    "defaults", "type weight", "no type weight", "own values", "boxes", "answer"
]
WHATS: tuple[What, ...] = (
    "defaults",
    "type weight",
    "no type weight",
    "own values",
    "own values",
    "boxes",
    "answer",
    "answer",
    "answer",
)
# How it ended.
type Ended = Literal[
    "entered",
    "answered",
    "refused: the shop left",
    "refused: the setting changed",
    "refused: its maker or product went",
]


@dataclass(frozen=True, kw_only=True)
class Form:
    """As the merchant was shown it."""

    connection_id: ShopConnectionId
    merchant_id: MerchantId
    what: What
    setting_number: int
    maker_id: MakerId | None  # None: a new one
    product_id: ProductId | None


async def open_form(
    conn: Connection,
    connection_id: ShopConnectionId,
    merchant_id: MerchantId,
    what: What,
    picks: random.Random,
) -> Form:
    makers = list(await makers_of(conn, merchant_id))
    products = [each.id for each in await products_of(conn, merchant_id)]
    prices = await shop_prices_of(conn, merchant_id)
    return Form(
        connection_id=connection_id,
        merchant_id=merchant_id,
        what=what,
        setting_number=prices[connection_id].setting_number,
        maker_id=picks.choice([None, *makers]),
        product_id=picks.choice(products) if products else None,
    )


async def send_form(
    conn: Connection,
    form: Form,
    picks: random.Random,
    now: datetime,
    rng: random.Random,
) -> Ended:
    async with transaction(conn) as tx:
        entry = await lock_entry(conn, form.connection_id)
        if isinstance(entry, ShopLeft):
            return "refused: the shop left"
        assert entry.merchant_id == form.merchant_id
        refused: NoSuchMaker | NoSuchProduct | None = None
        match form.what:
            case "defaults":
                maker_id = form.maker_id
                if maker_id is None:
                    maker_id = await add_maker(conn, entry, WEAVER, MERCHANT, now, rng)
                origin = picks.choice((CountryCode("VN"), CountryCode("TH"), None))
                refused = await set_shop_defaults(
                    conn, entry, origin, maker_id, MERCHANT, now
                )
            case "type weight":
                weight_g = picks.randint(100, 400)
                await set_type_weight(
                    conn, entry, picks.choice(TYPES), weight_g, MERCHANT, now
                )
            case "no type weight":
                await remove_type_weight(conn, entry, picks.choice(TYPES))
            case "own values":
                if form.product_id is None:
                    return "entered"  # there was none to open
                weight_g = picks.choice((250, None))
                own = OwnFacts(CountryCode("VN"), weight_g, form.maker_id)
                refused = await set_own_facts(
                    conn, entry, form.product_id, own, MERCHANT, now
                )
            case "boxes":
                box = Box(
                    name="Small",
                    length_mm=picks.randint(200, 210),
                    width_mm=150,
                    height_mm=50,
                    weight_g=40,
                    max_goods_g=900,
                )
                await set_boxes(conn, entry, (box,), MERCHANT, now, rng)
            case "answer":
                answer = picks.choice((AsListed(), TaxTakenOut(Fraction(1, 10))))
                answered = await answer_prices(
                    conn,
                    entry,
                    form.connection_id,
                    form.setting_number,
                    answer,
                    MERCHANT,
                    now,
                )
                prices = (await shop_prices_of(conn, form.merchant_id))[
                    form.connection_id
                ]
                as_shown = (
                    prices.include_tax is True
                    and prices.setting_number == form.setting_number
                )
                match answered:
                    case Answered():
                        assert as_shown, (form, prices)
                        assert prices.answer == answer, (form, prices)
                        return "answered"
                    case SettingChanged():
                        assert not as_shown, (form, prices)
                        return "refused: the setting changed"
        if refused is not None:
            tx.force_rollback = True
            return "refused: its maker or product went"
    return "entered"
