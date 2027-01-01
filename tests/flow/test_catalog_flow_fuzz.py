"""A shop's products kept as the shop has them (docs/design-storefront.md §5, §10) as a
Hypothesis state machine against mor_test, the fake platform and the worker.

The run draws in which of its three ways the platform gives tokens. It starts with two
connected shops of one merchant, or of two, that have products not read yet. Actions:
the merchant changes, deletes or sells a product, with the webhook sent once, twice,
badly signed or held back; it removes our app, asks for its data to be deleted or not,
and installs it again, and changes products in between, which tells us nothing; it says
now and then that its prices include tax, or no longer, and changes its logo and
color, enters what our app asks and
says how to read its prices, on a form it was shown now or before; staff classify a
product on what they saw now or some steps ago, and ask for a comparison; a call fails,
loses its answer, is refused or comes too often; webhooks come late, the newest first;
run a delivery, crash around a read or in a local step, let one meet its fact again; the
clock moves, now and then to the next night. While a read waits for its answer, the
merchant changes the same product, removes our app, asks for its deletion too, or the
worker runs. Its storefront goes live or pauses, and a buyer fills a cart there, starts
a checkout from it and pays, then or some steps later; the PSP says how that ended, or
its buyer leaves it open. Two buyers want the last one, or each another variant of one
stock pool, of one product or of two that list the same good, and the shop then counts
them otherwise. The merchant sets how many it
lets us sell, on a form it was shown now or before. Staff change its address, on what
they saw now or before. An order from the shop's own stock waits for its merchant, which
has it or not; it or the buyer cancels, 2 days pass, or the buyer's bank takes the money
first, and whoever comes second is told so. What it does not have it may sell again.

After every action: the rules of `catalog_checks.py`, `storefront_checks.py`,
`taking_checks.py` and `confirming_checks.py`, and no refund beside an open dispute.
Whenever a shop told us all and nothing is left to do, what we hold is what it has.
After draining with faults off: it is so for every shop that has our app, its tax
setting and its look too, once a night has passed, whatever got lost. Of a shop we
deleted nothing is left, and what its merchant entered goes with its last. Past the 2
days of each order and the end of each dispute, it has its shipment or its buyer the
money.
"""

import asyncio
import random
from collections import Counter
from collections.abc import Coroutine
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Literal

from fuzz_check import replay
from hypothesis import settings, strategies
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
)
from messaging_kit.outcome import Failed, Ran
from postgresql_kit.connection import transaction
from postgresql_kit.rows import has_row, one_value

from mor.catalog.classifying import ChangedSince, Classified
from mor.db.connect import Connection, connect
from mor.dev_vendors.shop import FLAVOURS, Flavour
from mor.ids import (
    CartId,
    CheckoutSessionId,
    HsCode,
    MerchantId,
    MerchantSku,
    OrderId,
    ProductId,
    ShopConnectionId,
    ShopDomain,
    ShopProductId,
    ShopVariantId,
    StorefrontId,
    StorefrontSlug,
    VariantId,
)
from mor.messaging.delivery import Candidate
from mor.messaging.guard import DuplicateGuard
from mor.messaging.routing import ConsumerName
from mor.messaging.worker import drain_once
from mor.order_copies.records import Keeping
from mor.orders.confirmations import TIME_TO_CONFIRM
from mor.payments.attempts import TIME_TO_PAY
from mor.shops.comparing import AlreadyRunning, RunStarted, ask_for_run, next_night
from mor.shops.port import ShopBrand
from mor.shops.records import CopyStock, OrderCopies, SyncMode, TokenMode
from mor.storefront.approving import Naming
from tests.budget import Profile, examples
from tests.flow import reach
from tests.flow.catalog_actions import (
    BRANDS,
    CODES,
    LISTED,
    PRODUCTS,
    SKUS,
    STAFF,
    classify,
    known_products,
    new_goods,
    new_stock,
    product_in,
    shop_has,
    shown_now,
)
from tests.flow.catalog_checks import (
    catalog_reached,
    check_brand,
    check_catalog,
    check_tax_setting,
    is_told_and_read,
)
from tests.flow.confirming_actions import (
    ANSWERS,
    BANKS_WORDS,
    CANCELS,
    CONFIRMING_MILESTONES,
    WORDS,
    WaitedOrder,
    Word,
    bank_decides,
    dispute_order,
    disputes_open,
    end_every_dispute,
    give_word,
    held_variants,
    is_held_back,
    order_of,
    orders_that_waited,
    pay_at_the_psp,
    pick_order,
    sell_it_again,
    shop_of,
)
from tests.flow.confirming_checks import (
    check_confirmations,
    check_confirmations_ended,
    confirmations_reached,
    nothing_seen,
)
from tests.flow.connecting_checks import (
    CONNECTED,
    UNINSTALLED,
    check_connections,
    connections,
    merchant_ids,
    unhandled_but_renewals,
)
from tests.flow.copy_actions import (
    COPY_KINDS,
    ON_THE_WAY,
    STILL_DUE,
    OnTheWay,
    a_keeping,
    a_person_ends_what_is_left,
)
from tests.flow.copy_checks import (
    COPY_MILESTONES,
    check_copies,
    check_copies_ended,
    copies_reached,
)
from tests.flow.dispute_checks import (
    BEGINNING,
    check_no_refund_started_beside_a_dispute,
    moment_now,
)
from tests.flow.entering_actions import (
    WHATS,
    Form,
    What,
    enter_what_sells,
    open_form,
    send_form,
)
from tests.flow.forgetting_checks import (
    check_forgotten,
    check_redactions,
    enter,
    is_forgotten,
    note_redaction,
    still_entered,
)
from tests.flow.payment_checks import (
    catch_up,
    crash_in_a_local_step,
    handled_locally,
    meet_again,
)
from tests.flow.run_rng import run_rngs
from tests.flow.storefront_actions import (
    MOVES,
    STOREFRONT_MILESTONES,
    Move,
    a_way,
    answer_payments,
    cart_of_one,
    check_out,
    fill_a_cart,
    merchants_selling,
    move_storefront,
    open_address_form,
    open_for_business,
    pay_for,
    put_in_the_cart,
    quoted_sessions,
    send_address_form,
    set_number,
    stock_for,
    variants_of,
)
from tests.flow.storefront_checks import (
    check_carts_end,
    check_kept_slugs,
    check_storefronts,
    storefronts_reached,
)
from tests.flow.taking_checks import (
    check_none_left_open,
    check_takings,
    check_what_is_left,
    takings_reached,
)
from tests.helpers import (
    ENV,
    KEYS,
    TEST_URL,
    crash_around_a_call,
    deliver,
    due_of,
    empty_tables,
    run_all_but,
    shop_faults_off,
    shop_faults_waiting,
    trace_state,
    wire,
)
from tests.run_clock import RUN_START, check_moments
from tests.shops.catalog import (
    Goods,
    Size,
    check_same_as_the_shop,
    delete,
    one_listing,
    put,
    set_stock,
    size,
)
from tests.shops.copies import keep_copies
from tests.shops.support import (
    Shops,
    ask_redaction,
    connect_static,
    fault,
    install,
    link,
    new_merchant,
    open_with,
    register_app,
    release_webhooks,
    session_token,
    set_brand,
    set_taxes,
    uninstall,
)


SHOPS = (ShopDomain("linen.example"), ShopDomain("silk.example"))

type Push = Literal["once", "twice", "bad_signature", "held"]
PUSHES: tuple[Push, ...] = ("once", "once", "once", "twice", "bad_signature", "held")
# What happens between the platform's answer to a read and our code.
type Meanwhile = Literal[
    "nothing", "changed", "deleted", "sold", "removed", "gone", "worked"
]
MEANWHILES: tuple[Meanwhile, ...] = (
    "nothing",
    "changed",
    "changed",
    "deleted",
    "sold",
    "removed",
    "gone",
    "worked",
)
READS = (
    ConsumerName.SHOP_PRODUCT_READ,
    ConsumerName.CATALOG_PAGE_READ,
    ConsumerName.SHOP_BRAND_READ,
)
LOCAL_STEPS = (
    ConsumerName.SHOP_INBOX_DECODE,
    ConsumerName.SHOP_STOCK_MATCH,
    ConsumerName.CATALOG_RUN_START,
    ConsumerName.SHOP_REDACT,
    ConsumerName.ORDER_CREATE,
    ConsumerName.ORDER_CONFIRMATION_EXPIRE,
    ConsumerName.SHIPMENT_CREATE,
    ConsumerName.DISPUTE_REFUNDS_RESUME,
    ConsumerName.ORDER_COPY_END,
    ConsumerName.ORDER_CONFIRM_TAKEN,
)
# What may follow the word of an order, in the same run.
type Then = Literal[
    "nothing",
    "another word",
    "it is answered again",
    "it is cancelled",
    "its time is up",
    "its product changes",
    "sold again",
    "another buyer pays",
]
# What there is one of: by the merchant's number, or as its shop counts it.
type How = Literal[
    "its number",
    "its shop's number",
    "stock",
    "a shared pool",
    "a pool each",
    "two listings",
]
FROM_POOLS: tuple[How, ...] = (
    "stock",
    "a shared pool",
    "a shared pool",
    "a pool each",
    "two listings",
    "two listings",
)
HOWS: tuple[How, ...] = ("its number", "its shop's number", *FROM_POOLS)
# What an order may meet in a step of its own.
type Event = Literal["a word", "its time is up", "sold again", "its bank moves"]
EVENTS: tuple[Event, ...] = (
    "a word",
    "a word",
    "its time is up",
    "sold again",
    "its bank moves",
)
MILESTONES = (
    "product_doubted",
    "product_variants_added",
    "shop_stock_unmatched",
    "kept news matched",
    "a run finished",
    "a run stopped",
    "a run replaced",
    "a run of several pages",
    "a run found what was missing",
    "a night's run",
    "a person asked for a run",
    "a product removed",
    "a code withdrawn",
    "a code followed a SKU",
    "a SKU given twice",
    "one good's listings have one code",
    "one good sold from two listings",
    "a new listing counted its good otherwise",
    "a choice given twice",
    "classified",
    "changed since it was shown",
    "changed during a read",
    "deleted during a read",
    "sold during a read",
    "our app removed during a read",
    "read with an old token",
    "told and read, so the same",
    "changed while our app was away",
    "crash around shop_product_read",
    "crash around catalog_page_read",
    "crash around shop_brand_read",
    "crash in shop_inbox_decode",
    "crash in shop_stock_match",
    "crash in catalog_run_start",
    "met again: shop_inbox_decode",
    "met again: shop_stock_match",
    "met again: catalog_run_start",
    "a shop with products deleted",
    "a shop deleted beside one that stays",
    "what the merchant entered went",
    "a shop deleted during a read",
    "a person decided on a deleted product",
    "entered",
    "answered",
    "refused: the shop left",
    "refused: the setting changed",
    "refused: its maker or product went",
    "a number set",
    "refused: a buyer took some since",
    "refused: its variant went",
    "an answer lapsed",
    "an answer went with its shop",
    "crash in shop_redact",
    "met again: shop_redact",
    *STOREFRONT_MILESTONES,
    *CONFIRMING_MILESTONES,
    *COPY_MILESTONES,
    "crash around shop_order_copy",
    "crash in order_copy_end",
    "a word before its shop's taking confirms it",
    "crash in order_confirm_taken",
    "a word before its copy",
    "a word before the stock its copy took is read",
    "crash in order_confirmation_expire",
    "crash in shipment_create",
    "held back though its product changed",
    "sold what a payment gave back",
    "counted otherwise while one is paid for",
    "gone while it is paid for",
    "two of a pool were too many",
    "refused: the address is another's",
    "refused: the address changed since",
    "a sold maker outlived its shop",
    "a cart ended",
)
TALLY: Counter[str] = Counter()


@dataclass(frozen=True)
class _Page:
    """A product's page that a person has open."""

    product_id: ProductId
    shown: str


@dataclass(frozen=True)
class _AddressPage:
    """A merchant's staff page that a person has open."""

    merchant_id: MerchantId
    naming: Naming


@dataclass(kw_only=True)
class _Shop:
    installed: bool = False
    # Changed while our app was away, which no webhook tells, and maybe not read since.
    untold: bool = False


def _for_sale(
    shop: ShopDomain, how: How, stock: int, picks: random.Random
) -> list[Goods]:
    """What its storefront sells, whose SKUs nothing else has: a product, or the two
    that list one good."""
    small = size(PRODUCTS[0], "0", MerchantSku(f"ABROAD-{shop}"))
    medium = size(PRODUCTS[0], "1", MerchantSku(f"ABROAD-M-{shop}"))
    sizes: tuple[Size, ...]
    match how:
        case "its number" | "its shop's number" | "stock":
            sizes = (replace(small, stock=stock),)
        case "a shared pool":
            sizes = (
                replace(small, pool="all", stock=stock),
                replace(medium, pool="all", stock=stock),
            )
        case "a pool each":
            sizes = (replace(small, stock=stock), replace(medium, stock=stock))
        case "two listings":
            listings: list[Goods] = []
            for product in PRODUCTS[:2]:
                one = replace(
                    size(product, "0", small.sku),
                    pool="abroad",
                    across=True,
                    stock=stock,
                )
                drawn = new_goods(product, picks)
                listings.append(replace(drawn, active=True, sizes=(one,)))
            return listings
    return [replace(new_goods(PRODUCTS[0], picks), active=True, sizes=sizes)]


def _what_may_follow(word: Word | Literal["its time is up"]) -> tuple[Then, ...]:
    """What meets the state that the word left."""
    match word:
        case "it has it":
            return ("it is cancelled", "it is cancelled", "it is answered again")
        case "it is out of stock":
            return (
                "its product changes",
                "its product changes",
                "sold again",
                "sold again",
                "another buyer pays",
                "another buyer pays",
                "another word",
            )
        case "its buyer cancels" | "it cancels" | "its time is up":
            return (
                "another word",
                "another word",
                "its time is up",
                "another buyer pays",
            )


class CatalogFlow(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.run(empty_tables(TEST_URL))
        self.clock = [RUN_START]
        self.rng: random.Random  # drawn by the run's first action
        self.wired = wire(
            TEST_URL, lambda: self.clock[0], lambda: self.rng, answered=self._answered
        )
        self.worker: Connection = self.run(connect(TEST_URL))
        self.world: Shops  # made by the run's first action
        self.started = False
        self.shops: dict[ShopDomain, _Shop] = {}
        for shop in SHOPS:
            self.shops[shop] = _Shop()
        self.during: Meanwhile = "nothing"
        self.picks = random.Random(0)  # of what happens during a call
        self.shop_during: ShopDomain | None = None  # None: any
        self.product_during = PRODUCTS[0]
        self.open_page: _Page | None = None
        self.open_form: Form | None = None
        self.open_cart: CartId | None = None
        self.open_address: _AddressPage | None = None
        self.kept_slugs: dict[StorefrontSlug, StorefrontId] = {}
        self.answered: set[ShopConnectionId] = set()  # who said how to read its prices
        self.install_asked: dict[str, int] = {}  # `check_redactions`
        self.entered: set[MerchantId] = set()  # who has what it entered in our app
        self.seen = nothing_seen()  # `check_confirmations`
        self.moment = BEGINNING  # `check_no_refund_started_beside_a_dispute`
        self.static_tokens: dict[ShopDomain, str] = {}
        self.met: set[str] = set()

    def run[T](self, step: Coroutine[object, object, T]) -> T:
        return self.loop.run_until_complete(step)

    def teardown(self) -> None:
        try:
            if self.started:
                self.run(self._drain_and_check())
                reach.record(TALLY, self.run(self._reached()))
        finally:
            self.run(self.wired.http.aclose())
            self.run(self.wired.control.aclose())
            self.run(self.worker.close())
            self.loop.close()

    @initialize(
        rng=run_rngs(),
        picks=run_rngs(),
        flavour=strategies.sampled_from(FLAVOURS),
        copies=strategies.sampled_from(COPY_KINDS),
        one_merchant=strategies.booleans(),
        ran=strategies.booleans(),
    )
    def shops_are_connected(
        self,
        rng: random.Random,
        picks: random.Random,
        flavour: Flavour,
        copies: OrderCopies | None,
        one_merchant: bool,
        ran: bool,
    ) -> None:
        """`ran`: their products are read already."""
        self.rng = rng

        async def step() -> None:
            self.world = await register_app(
                TEST_URL, flavour, self.wired, self.clock, rng, copies
            )
            if one_merchant:
                merchant_id = await new_merchant(self.world)
                for shop in SHOPS:
                    await link(self.world, merchant_id, shop)
            for shop in SHOPS:
                await self._install(shop)
                await set_taxes(self.world, included=picks.random() < 0.5, shop=shop)
                for product in PRODUCTS[: picks.randint(1, 3)]:
                    await put(self.world, new_goods(product, picks), "once", shop)
                await self._open(shop)
            for merchant_id in await merchant_ids(self.worker):
                await enter(self.worker, merchant_id, self.clock[0], rng)
                self.entered.add(merchant_id)
            sellers = sorted(await merchant_ids(self.worker))
            await open_for_business(
                self.worker, self.wired.control, sellers, self.clock[0], rng
            )
            if ran:
                await catch_up(self.worker, self.wired.http, self.clock[0], rng)

        self.run(step())
        self.started = True

    # --- the merchant and its shop ---------------------------------------

    @rule(
        shop=strategies.sampled_from(SHOPS),
        product=strategies.sampled_from(PRODUCTS),
        picks=run_rngs(),
        push=strategies.sampled_from(PUSHES),
    )
    def a_merchant_changes_a_product(
        self,
        shop: ShopDomain,
        product: ShopProductId,
        picks: random.Random,
        push: Push,
    ) -> None:
        self.run(self._change(shop, product, picks, push))

    @rule(
        shop=strategies.sampled_from(SHOPS),
        picks=run_rngs(),
        push=strategies.sampled_from(PUSHES),
    )
    def a_merchant_deletes_a_product(
        self, shop: ShopDomain, picks: random.Random, push: Push
    ) -> None:
        self.run(self._delete(shop, picks, push))

    @rule(
        shop=strategies.sampled_from(SHOPS),
        picks=run_rngs(),
        push=strategies.sampled_from(PUSHES),
    )
    def a_shop_sells(self, shop: ShopDomain, picks: random.Random, push: Push) -> None:
        self.run(self._sell(shop, picks, push))

    @rule(
        shop=strategies.sampled_from(SHOPS),
        product=strategies.sampled_from(PRODUCTS),
        picks=run_rngs(),
        dies=strategies.booleans(),
    )
    def news_of_stock_overtakes_its_product(
        self,
        shop: ShopDomain,
        product: ShopProductId,
        picks: random.Random,
        dies: bool,
    ) -> None:
        """Walked whole: a variant's stock is told of before its product is, and the
        worker may die at the match."""

        async def step() -> None:
            await self._change(shop, product, picks, "held")
            await self._sell(shop, picks, "once")
            for candidate in await self._due_now((ConsumerName.SHOP_INBOX_DECODE,)):
                await self._deliver(candidate)
            matches = await self._due_now((ConsumerName.SHOP_STOCK_MATCH,))
            if dies and matches:
                self.met.add("crash in shop_stock_match")
                await crash_in_a_local_step(matches[0], self.clock[0], self.rng)

        self.run(step())

    @rule(
        shop=strategies.sampled_from(SHOPS),
        product=strategies.sampled_from(PRODUCTS),
        picks=run_rngs(),
    )
    def a_shop_installs_our_app_anew(
        self, shop: ShopDomain, product: ShopProductId, picks: random.Random
    ) -> None:
        """Walked whole: the product is read with the token of the install before, which
        the shop refuses, and no later connecting reads the catalog again."""

        async def step() -> None:
            await self._catch_up()
            if not self.shops[shop].installed:
                return
            await self._uninstall(shop, "once")
            await self._install(shop)
            await self._change(shop, product, picks, "once")
            for candidate in await self._due_now((ConsumerName.SHOP_INBOX_DECODE,)):
                await self._deliver(candidate)
            for read in await self._due_now((ConsumerName.SHOP_PRODUCT_READ,)):
                await self._deliver(read)
                self.met.add("read with an old token")
            self.clock[0] += timedelta(minutes=1)
            await self._catch_up()

        self.run(step())

    @rule(
        shop=strategies.sampled_from(SHOPS),
        sku=strategies.sampled_from(SKUS),
        code=strategies.sampled_from(CODES),
        other_classified=strategies.booleans(),
        picks=run_rngs(),
    )
    def a_classified_sku_moves(
        self,
        shop: ShopDomain,
        sku: MerchantSku,
        code: HsCode,
        other_classified: bool,
        picks: random.Random,
    ) -> None:
        """Walked whole: it goes from a product with a code to another, both of them
        carrying it for a while in some runs."""

        async def step() -> None:
            first, second = picks.sample(PRODUCTS, 2)
            await self._put_one_size(shop, first, sku, picks)
            await self._classify_the_shops(shop, first, code)
            if other_classified:
                await self._put_one_size(shop, second, None, picks)
                await self._classify_the_shops(shop, second, picks.choice(CODES))
            if picks.random() < 0.5:
                await delete(self.world, first, "once", shop)
                await self._catch_up()
                await self._put_one_size(shop, second, sku, picks)
            else:
                await self._put_one_size(shop, second, sku, picks)
                await delete(self.world, first, "once", shop)
                await self._catch_up()

        self.run(step())

    @rule(
        shop=strategies.sampled_from(SHOPS),
        product=strategies.sampled_from(PRODUCTS),
        picks=run_rngs(),
    )
    def a_new_product_sells_while_it_is_first_read(
        self, shop: ShopDomain, product: ShopProductId, picks: random.Random
    ) -> None:
        """Walked whole: the news of its stock names a variant we do not know yet, and
        the read's answer is from before the sale. Nothing else tells of it."""

        async def step() -> None:
            if product in (await shop_has(self.worker, shop)).products:
                await delete(self.world, product, "once", shop)
                self._changed(shop)
            await self._catch_up()
            await put(
                self.world,
                replace(
                    new_goods(product, picks),
                    sizes=(size(product, "0", None),),
                ),
                "once",
                shop,
            )
            self._changed(shop)
            for candidate in await self._due_now((ConsumerName.SHOP_INBOX_DECODE,)):
                await self._deliver(candidate)
            for read in await self._due_now((ConsumerName.SHOP_PRODUCT_READ,)):
                self.during, self.picks = "sold", picks
                self.shop_during, self.product_during = shop, product
                await self._deliver(read)
                self.during, self.shop_during = "nothing", None
            await self._catch_up()

        self.run(step())

    @rule(shop=strategies.sampled_from(SHOPS), picks=run_rngs())
    def a_good_sells_while_another_listing_of_it_is_first_read(
        self, shop: ShopDomain, picks: random.Random
    ) -> None:
        """Walked whole: the news of its stock finds the listing that we know, and the
        answer about the new one is from before the sale."""

        async def step() -> None:
            known, new = picks.sample(PRODUCTS, 2)
            if new in (await shop_has(self.worker, shop)).products:
                await delete(self.world, new, "once", shop)
                self._changed(shop)
            await put(self.world, one_listing(known, LISTED), "once", shop)
            self._changed(shop)
            await self._catch_up()
            await put(self.world, one_listing(new, LISTED), "once", shop)
            for candidate in await self._due_now((ConsumerName.SHOP_INBOX_DECODE,)):
                await self._deliver(candidate)
            for read in await self._due_now((ConsumerName.SHOP_PRODUCT_READ,)):
                self.during, self.picks = "sold", picks
                self.shop_during, self.product_during = shop, new
                await self._deliver(read)
                self.during, self.shop_during = "nothing", None
            await self._catch_up()

        self.run(step())

    @rule(
        shop=strategies.sampled_from(SHOPS),
        product=strategies.sampled_from(PRODUCTS),
        during=strategies.sampled_from(MEANWHILES),
        picks=run_rngs(),
    )
    def a_product_changes_while_it_is_read(
        self,
        shop: ShopDomain,
        product: ShopProductId,
        during: Meanwhile,
        picks: random.Random,
    ) -> None:
        """Walked whole: the read that its webhook starts meets the next change."""

        async def step() -> None:
            await self._change(shop, product, picks, "once")
            for candidate in await self._due_now((ConsumerName.SHOP_INBOX_DECODE,)):
                await self._deliver(candidate)
            reads = await self._due_now((ConsumerName.SHOP_PRODUCT_READ,))
            if reads:
                self.during, self.picks = during, picks
                self.shop_during, self.product_during = shop, product
                await self._deliver(reads[-1])
                self.during, self.shop_during = "nothing", None

        self.run(step())

    @rule(shop=strategies.sampled_from(SHOPS), push=strategies.sampled_from(PUSHES))
    def a_shop_removes_our_app(self, shop: ShopDomain, push: Push) -> None:
        if self.shops[shop].installed:
            self.run(self._uninstall(shop, push))

    @rule(shop=strategies.sampled_from(SHOPS), crash=strategies.booleans())
    def a_shop_leaves_for_good(self, shop: ShopDomain, crash: bool) -> None:
        """Walked whole, and it dies at the deletion in some runs."""

        async def step() -> None:
            if self.shops[shop].installed:
                await self._uninstall(shop, "once")
            await self._redact(shop)
            for _ in range(3):  # its webhooks, the token asked for, the deletion
                for candidate in await self._due_now((ConsumerName.SHOP_REDACT,)):
                    if crash:
                        self.met.add("crash in shop_redact")
                        await crash_in_a_local_step(candidate, self.clock[0], self.rng)
                for candidate in await self._due_now(
                    (ConsumerName.SHOP_INBOX_DECODE, ConsumerName.SHOP_ACCESS_RENEW)
                ):
                    await self._deliver(candidate)
            await self._catch_up()

        self.run(step())

    @rule(
        shop=strategies.sampled_from(SHOPS),
        code=strategies.sampled_from(CODES),
        picks=run_rngs(),
    )
    def a_shop_leaves_while_a_person_looks_at_its_product(
        self, shop: ShopDomain, code: HsCode, picks: random.Random
    ) -> None:
        async def step() -> None:
            product_id = await product_in(self.worker, shop, picks.choice(PRODUCTS))
            if product_id is None or not self.shops[shop].installed:
                return
            shown = await shown_now(self.worker, product_id)
            await self._uninstall(shop, "once")
            await self._redact(shop)
            await self._catch_up()
            if shown is not None:
                await self._classify(_Page(product_id, shown), code)
                self.met.add("a person decided on a deleted product")

        self.run(step())

    @rule(shop=strategies.sampled_from(SHOPS))
    def a_merchant_opens_our_app(self, shop: ShopDomain) -> None:
        """Which it installs first, if it is not there."""

        async def step() -> None:
            await self._install(shop)
            await self._open(shop)

        self.run(step())

    @rule(
        shop=strategies.sampled_from(SHOPS),
        included=strategies.booleans(),
        brand=strategies.sampled_from(BRANDS),
    )
    def a_shop_changes_whether_its_prices_include_tax_and_how_it_looks(
        self, shop: ShopDomain, included: bool, brand: ShopBrand
    ) -> None:
        async def step() -> None:
            await set_taxes(self.world, included=included, shop=shop)
            await set_brand(self.world, brand, shop)

        self.run(step())

    @rule(
        shop=strategies.sampled_from(SHOPS),
        what=strategies.sampled_from(WHATS),
        picks=run_rngs(),
        at_once=strategies.booleans(),
    )
    def a_merchant_is_shown_a_form(
        self, shop: ShopDomain, what: What, picks: random.Random, at_once: bool
    ) -> None:
        """And sends it at once, or with `a_merchant_sends_what_it_was_shown`."""

        async def step() -> None:
            form = await self._form_of(shop, what, picks)
            if form is not None and at_once:
                await self._send(form, picks)
            elif form is not None:
                self.open_form = form

        self.run(step())

    @precondition(lambda self: self.open_form is not None)
    @rule(picks=run_rngs())
    def a_merchant_sends_what_it_was_shown(self, picks: random.Random) -> None:
        form = self.open_form
        assert form is not None
        self.open_form = None
        self.run(self._send(form, picks))

    @rule(
        shop=strategies.sampled_from(SHOPS),
        picks=run_rngs(),
        then=strategies.sampled_from(("the setting changes", "the shop leaves")),
    )
    def a_merchant_answers_as_something_changes(
        self, shop: ShopDomain, picks: random.Random, then: str
    ) -> None:
        """Walked whole: it says how to read its prices, the shop's setting goes to and
        fro or the shop goes, and it sends the same form again."""

        async def step() -> None:
            await self._install(shop)
            await self._open(shop)
            await self._compare_with(shop, taxed=True)
            form = await self._form_of(shop, "answer", picks)
            assert form is not None, shop
            await self._send(form, picks)
            if then == "the shop leaves":
                await self._uninstall(shop, "once")
                await self._redact(shop)
                await self._catch_up()
            else:
                await self._compare_with(shop, taxed=False)
                await self._compare_with(shop, taxed=True)
            await self._send(form, picks)

        self.run(step())

    @rule(shop=strategies.sampled_from(SHOPS), picks=run_rngs())
    def a_product_goes_as_its_merchant_fills_in_its_values(
        self, shop: ShopDomain, picks: random.Random
    ) -> None:
        async def step() -> None:
            form = await self._form_of(shop, "own values", picks)
            for product in (await shop_has(self.worker, shop)).products:
                await delete(self.world, product, "once", shop)
                self._changed(shop)
            await self._catch_up()
            if form is not None:
                await self._send(form, picks)

        self.run(step())

    # --- the storefront and its buyers -----------------------------------

    @rule(shop=strategies.sampled_from(SHOPS), move=strategies.sampled_from(MOVES))
    def a_merchant_opens_or_pauses_its_storefront(
        self, shop: ShopDomain, move: Move
    ) -> None:
        self.run(self._move_storefront(shop, move))

    @rule(picks=run_rngs(), shown_before=strategies.booleans())
    def staff_change_an_address(self, picks: random.Random, shown_before: bool) -> None:
        """`shown_before`: on the page of an earlier step, if one is open."""

        async def step() -> None:
            page = self.open_address if shown_before else None
            seller = picks.choice(await merchants_selling(self.worker))
            shown = await open_address_form(self.worker, seller, picks)
            self.open_address = _AddressPage(seller, shown)
            if page is None:
                page = self.open_address
            self.met.add(
                await send_address_form(
                    self.worker, page.merchant_id, page.naming, self.clock[0], self.rng
                )
            )

        self.run(step())

    @rule(picks=run_rngs())
    def a_buyer_fills_a_cart(self, picks: random.Random) -> None:
        async def step() -> None:
            seller = picks.choice(await merchants_selling(self.worker))
            now = self.clock[0]
            self.open_cart = await fill_a_cart(
                self.worker, seller, picks, now, self.rng
            )

        self.run(step())

    @precondition(lambda self: self.open_cart is not None)
    @rule(picks=run_rngs())
    def a_buyer_checks_out(self, picks: random.Random) -> None:
        cart_id = self.open_cart
        assert cart_id is not None
        way = a_way(picks)
        self.met.add(
            self.run(check_out(self.worker, cart_id, self.clock[0], self.rng, way=way))
        )

    @rule(picks=run_rngs())
    def a_buyer_pays(self, picks: random.Random) -> None:
        self.run(self._pay(picks))

    @rule(picks=run_rngs())
    def a_buyer_answers_at_the_psp(self, picks: random.Random) -> None:
        self.run(answer_payments(self.worker, self.wired.control, picks))

    @rule(
        shop=strategies.sampled_from(SHOPS),
        picks=run_rngs(),
        how=strategies.sampled_from(HOWS),
        then=strategies.sampled_from(
            (
                "answered",
                "answered",
                "left open",
                "nothing",
                "taken away",
                "one of its variants goes",
                "one of its variants goes",
                "counted otherwise",
                "counted otherwise",
                "another came in",
            )
        ),
    )
    def two_buyers_want_the_last_one(
        self, shop: ShopDomain, picks: random.Random, how: How, then: str
    ) -> None:
        """Walked whole: both check out, one pays, and the other can only once that
        payment ended without money or its shop got another, or no more once the shop
        took it away or counts it otherwise. Of a shared pool each wants another
        variant, and a third buyer both at once. A form for its number was open all the
        while."""

        async def step() -> None:
            wanted = await self._sells_one(shop, how)
            if not wanted:
                return
            now = self.clock[0]
            for connection in await connections(self.worker):
                if connection.shop_domain == shop:
                    shown = await open_form(
                        self.worker,
                        connection.id,
                        connection.merchant_id,
                        "a number",
                        picks,
                    )
                    sessions: list[CheckoutSessionId] = []
                    for variant_id in (wanted[0], wanted[-1]):
                        before = set(await quoted_sessions(self.worker))
                        cart_id = await cart_of_one(
                            self.worker,
                            connection.merchant_id,
                            variant_id,
                            now,
                            self.rng,
                        )
                        self.met.add(
                            await check_out(
                                self.worker, cart_id, now, self.rng, way=a_way(picks)
                            )
                        )
                        after = await quoted_sessions(self.worker)
                        sessions.extend(each for each in after if each not in before)
                    if len(wanted) > 1:
                        await self._wants_both(connection.merchant_id, wanted)
                    for session_id in sessions:
                        self.met.add(
                            await pay_for(self.worker, session_id, now, self.rng)
                        )
                    await self._catch_up()
                    if then == "answered":
                        await answer_payments(self.worker, self.wired.control, picks)
                    if then == "left open":
                        self.clock[0] += TIME_TO_PAY
                    if then == "taken away":
                        await delete(self.world, PRODUCTS[0], "once", shop)
                        self._changed(shop)
                    if then == "one of its variants goes":
                        await self._lose_the_first(shop, how, wanted)
                    if then == "counted otherwise":
                        await self._count_otherwise(shop, how, wanted[0])
                    if then == "another came in":
                        left = await stock_for(self.worker, wanted[0], 1)
                        platform = ShopVariantId(f"{PRODUCTS[0]}-0")
                        await set_stock(self.world, platform, left, "once", shop)
                        await self._read_the_change(shop)
                    await self._catch_up()
                    now = self.clock[0]
                    for session_id in sessions:
                        if session_id in await quoted_sessions(self.worker):
                            self.met.add(
                                await pay_for(self.worker, session_id, now, self.rng)
                            )
                    await self._send(replace(shown, variant_id=wanted[-1]), picks)

        self.run(step())

    @rule(
        shop=strategies.sampled_from(SHOPS),
        picks=run_rngs(),
        then=strategies.sampled_from(
            (
                "nothing",
                "every shop leaves",
                "every shop is deleted",
                "every shop is deleted",
                "it alone leaves",
                "it pauses",
                "it changes",
                "it sells",
            )
        ),
        before_checkout=strategies.booleans(),
    )
    def a_shop_sells_abroad(
        self, shop: ShopDomain, picks: random.Random, then: str, before_checkout: bool
    ) -> None:
        """Walked whole: all it has is classified, it goes live, a buyer fills a cart
        and pays, and something happens on the way."""

        async def step() -> None:
            await self._install(shop)
            await self._open(shop)
            await self._compare_with(shop, taxed=False)
            sku = MerchantSku(f"ABROAD-{shop}")  # that nothing else has
            await self._put_one_size(shop, PRODUCTS[0], sku, picks)
            for product_id in await known_products(self.worker):
                shown = await shown_now(self.worker, product_id)
                assert shown is not None, product_id
                await self._classify(_Page(product_id, shown), CODES[0])
            await self._move_storefront(shop, "go live")
            cart_id: CartId | None = None
            for connection in await connections(self.worker):
                if connection.shop_domain == shop:
                    seller, now = connection.merchant_id, self.clock[0]
                    cart_id = await fill_a_cart(
                        self.worker, seller, picks, now, self.rng
                    )
            if before_checkout:
                await self._happens(shop, then, picks)
            if cart_id is not None:
                self.met.add(
                    await check_out(
                        self.worker, cart_id, self.clock[0], self.rng, way=a_way(picks)
                    )
                )
            if not before_checkout:
                await self._happens(shop, then, picks)
            self.met |= await storefronts_reached(self.worker)
            await self._pay(picks)

        self.run(step())

    # --- orders that wait for their merchant -------------------------------

    @rule(
        shop=strategies.sampled_from(SHOPS),
        picks=run_rngs(),
        how=strategies.sampled_from(FROM_POOLS),
        disputed=strategies.booleans(),
        word=strategies.sampled_from((*WORDS, "its time is up")),
        crash=strategies.booleans(),
        on_the_way=strategies.sampled_from(ON_THE_WAY),
    )
    def an_order_waits_for_its_merchant(
        self,
        shop: ShopDomain,
        picks: random.Random,
        how: How,
        disputed: bool,
        word: Word | Literal["its time is up"],
        crash: bool,
        on_the_way: OnTheWay,
    ) -> None:
        """Walked whole: a buyer has paid for what the shop has. Its bank may
        dispute that first; somebody decides the order, or nobody in time, and then
        another comes, or the fact that would make its label comes again. The other
        buyer may want another variant of the same pool. `on_the_way`: what meets the
        copy of the order that its shop is asked to keep."""

        async def step() -> None:
            wanted = await self._sells_one(shop, how)
            if not wanted:
                return
            variant_id = wanted[0]
            if on_the_way == "too few there" and picks.random() < 0.75:
                await self._wants_labels_at_once(shop)
            rival = await self._checked_out(shop, wanted[-1])
            session_id = await self._checked_out(shop, variant_id)
            order_id = (
                None
                if session_id is None
                else await self._ordered(session_id, shop, on_the_way)
            )
            if order_id is None:
                return
            if disputed:
                await dispute_order(self.worker, self.wired.control, order_id)
            if disputed and on_the_way not in STILL_DUE:
                await self._catch_up()
            if self.world.app.copies is not None and picks.random() < 0.3:
                kind = picks.choice(("fail_500", "timeout_after_work", "rate_limited"))
                await fault(self.world, "orders", kind)
            said = word
            if on_the_way in ("too few there", *STILL_DUE) and picks.random() < 0.5:
                said = "it has it"  # which goes before the shop's count
            if said == "its time is up":
                await self._time_is_up(order_id, crash=crash)
            else:
                await self._give_word(order_id, said, picks)
            await check_what_is_left(self.worker)  # before the rest catches up
            for candidate in await self._due_now((ConsumerName.ORDER_CONFIRM_TAKEN,)):
                if crash:
                    self.met.add("crash in order_confirm_taken")
                    await crash_in_a_local_step(candidate, self.clock[0], self.rng)
            for candidate in await self._due_now((ConsumerName.SHIPMENT_CREATE,)):
                if crash:
                    self.met.add("crash in shipment_create")
                    await crash_in_a_local_step(candidate, self.clock[0], self.rng)
            for candidate in await self._due_now((ConsumerName.ORDER_COPY_END,)):
                if crash:
                    self.met.add("crash in order_copy_end")
                    await crash_in_a_local_step(candidate, self.clock[0], self.rng)
            if picks.random() < 0.7:
                await self._catch_up()
            match picks.choice(_what_may_follow(said)):
                case "nothing":
                    pass
                case "another word":
                    await self._give_word(order_id, picks.choice(WORDS), picks)
                case "it is answered again":
                    await self._give_word(order_id, picks.choice(ANSWERS), picks)
                case "it is cancelled":
                    await self._give_word(order_id, picks.choice(CANCELS), picks)
                case "its time is up":
                    await self._time_is_up(order_id, crash=False)
                case "its product changes":
                    await self._change_all_but_its_stock(shop, how, variant_id, picks)
                case "sold again":
                    await self._sell_again(picks)
                case "another buyer pays":  # who wanted the same one all along
                    if rival is not None:
                        now = self.clock[0]
                        self.met.add(await pay_for(self.worker, rival, now, self.rng))
            for delivery in await handled_locally(self.worker):
                if delivery.consumer == ConsumerName.SHIPMENT_CREATE:
                    await meet_again(delivery, self.clock[0], self.rng)
            await self._catch_up()

        self.run(step())

    @rule(picks=run_rngs(), event=strategies.sampled_from(EVENTS))
    def something_happens_to_an_order(self, picks: random.Random, event: Event) -> None:
        async def step() -> None:
            order = await pick_order(self.worker, picks)
            match event:
                case "a word":
                    if order is not None:
                        await self._give_word(order.id, picks.choice(WORDS), picks)
                case "its time is up":
                    if order is not None:
                        await self._time_is_up(order.id, crash=picks.random() < 0.5)
                case "sold again":
                    await self._sell_again(picks)
                case "its bank moves":
                    await self._a_bank_moves(order, picks)

        self.run(step())

    # --- staff -----------------------------------------------------------

    @rule(picks=run_rngs())
    def a_person_opens_a_products_page(self, picks: random.Random) -> None:
        async def step() -> None:
            known = await known_products(self.worker)
            if known:
                product_id = picks.choice(known)
                shown = await shown_now(self.worker, product_id)
                assert shown is not None, product_id
                self.open_page = _Page(product_id, shown)

        self.run(step())

    @precondition(lambda self: self.open_page is not None)
    @rule(code=strategies.sampled_from(CODES))
    def a_person_classifies_what_they_saw(self, code: HsCode) -> None:
        page = self.open_page
        assert page is not None
        self.open_page = None
        self.run(self._classify(page, code))

    @rule(picks=run_rngs())
    def a_person_classifies_every_product(self, picks: random.Random) -> None:
        async def step() -> None:
            for product_id in await known_products(self.worker):
                shown = await shown_now(self.worker, product_id)
                assert shown is not None, product_id
                if picks.random() < 0.7:
                    await self._classify(_Page(product_id, shown), picks.choice(CODES))

        self.run(step())

    @rule(
        shop=strategies.sampled_from(SHOPS),
        product=strategies.sampled_from(PRODUCTS),
        code=strategies.sampled_from(CODES),
        picks=run_rngs(),
    )
    def a_product_changes_while_a_person_looks_at_it(
        self,
        shop: ShopDomain,
        product: ShopProductId,
        code: HsCode,
        picks: random.Random,
    ) -> None:
        async def step() -> None:
            product_id = await product_in(self.worker, shop, product)
            if product_id is None:
                return
            shown = await shown_now(self.worker, product_id)
            await self._change(shop, product, picks, "once")
            await self._catch_up()
            if shown is not None:
                await self._classify(_Page(product_id, shown), code)

        self.run(step())

    @rule(shop=strategies.sampled_from(SHOPS))
    def a_person_asks_for_a_comparison(self, shop: ShopDomain) -> None:
        async def step() -> None:
            for connection in await connections(self.worker):
                if connection.shop_domain != shop:
                    continue
                async with transaction(self.worker):
                    asked = await ask_for_run(
                        self.worker, connection.id, STAFF, self.clock[0], self.rng
                    )
                if isinstance(asked, RunStarted):
                    self.met.add("a person asked for a run")

        self.run(step())

    # --- the platform ----------------------------------------------------

    @rule()
    def the_platform_sends_what_it_held(self) -> None:
        self.run(release_webhooks(self.world))

    @precondition(lambda self: self.run(shop_faults_waiting(self.worker)) < 2)
    @rule(
        kind=strategies.sampled_from(
            ("fail_500", "timeout_after_work", "rate_limited", "rate_limited")
        ),
        operation=strategies.sampled_from(("products", "products", "orders")),
    )
    def the_next_call_goes_wrong(self, kind: str, operation: str) -> None:
        self.run(fault(self.world, operation, kind))

    @rule()
    def the_next_connection_is_refused(self) -> None:
        self.wired.network.refuse_next = 1

    # --- the worker and the clock ----------------------------------------

    @rule(data=strategies.data())
    def run_a_delivery(self, data: strategies.DataObject) -> None:
        due = self._due(tuple(ConsumerName))
        if due:
            self.run(self._deliver(data.draw(strategies.sampled_from(due))))

    @rule()
    def the_worker_catches_up(self) -> None:
        self.run(self._catch_up())

    @precondition(lambda self: self._due(READS) != [])
    @rule(
        data=strategies.data(),
        during=strategies.sampled_from(MEANWHILES),
        picks=run_rngs(),
    )
    def a_read_is_made(
        self, data: strategies.DataObject, during: Meanwhile, picks: random.Random
    ) -> None:
        candidate = data.draw(strategies.sampled_from(self._due(READS)))
        self.during = during
        self.picks = picks
        self.run(self._deliver(candidate))
        self.during = "nothing"  # it may have made no call

    @rule(
        data=strategies.data(),
        shop=strategies.sampled_from(SHOPS),
        picks=run_rngs(),
        with_call=strategies.booleans(),
    )
    def crash_around_a_read(
        self,
        data: strategies.DataObject,
        shop: ShopDomain,
        picks: random.Random,
        with_call: bool,
    ) -> None:
        """Of any kind alike: a product changed and a comparison starts, so that each
        may be due."""
        self.run(self._start_reading(shop, picks))
        due = self._due(READS)
        if not due:
            return
        consumer = data.draw(
            strategies.sampled_from(sorted({each.consumer for each in due}))
        )
        candidate = data.draw(
            strategies.sampled_from([each for each in due if each.consumer == consumer])
        )
        died = self.run(
            crash_around_a_call(
                candidate,
                with_call,
                self.wired.http,
                self.wired.network,
                self.clock[0],
                self.rng,
            )
        )
        if died:
            self.met.add(f"crash around {candidate.consumer.value}")

    @precondition(lambda self: self._due(LOCAL_STEPS) != [])
    @rule(data=strategies.data())
    def crash_inside_a_step(self, data: strategies.DataObject) -> None:
        candidate = data.draw(strategies.sampled_from(self._due(LOCAL_STEPS)))
        self.met.add(f"crash in {candidate.consumer.value}")
        self.run(crash_in_a_local_step(candidate, self.clock[0], self.rng))

    @precondition(lambda self: self.run(handled_locally(self.worker)) != [])
    @rule(data=strategies.data())
    def a_step_meets_its_fact_again(self, data: strategies.DataObject) -> None:
        handled = self.run(handled_locally(self.worker))
        consumer = data.draw(
            strategies.sampled_from(sorted({each.consumer for each in handled}))
        )
        chosen = data.draw(
            strategies.sampled_from(
                [each for each in handled if each.consumer == consumer]
            )
        )
        self.met.add(f"met again: {chosen.consumer}")
        self.run(meet_again(chosen, self.clock[0], self.rng))

    @rule(seconds=strategies.integers(min_value=0, max_value=600))
    def clock_moves(self, seconds: int) -> None:
        self.clock[0] += timedelta(seconds=seconds)

    @rule()
    def the_next_night_comes(self) -> None:
        self.clock[0] = next_night(self.clock[0])

    # --- checks ----------------------------------------------------------

    @invariant()
    def every_stored_moment_lies_within_the_run(self) -> None:
        self.run(check_moments(self.worker, RUN_START, self.clock[0]))

    @invariant()
    def the_trace_holds_the_state(self) -> None:
        self.run(trace_state(self.worker))

    @precondition(lambda self: self.started)
    @invariant()
    def the_rules_hold(self) -> None:
        self.run(self._check_now())

    async def _check_now(self) -> None:
        await check_connections(self.worker)
        await check_catalog(self.worker)
        await check_forgotten(self.worker)
        await check_storefronts(self.worker)
        await check_kept_slugs(self.worker, self.kept_slugs)
        await check_takings(self.worker)
        await check_what_is_left(self.worker)
        await check_copies(self.worker)
        await check_confirmations(self.worker, self.seen)
        moment = await moment_now(self.worker)
        await check_no_refund_started_beside_a_dispute(self.worker, self.moment, moment)
        self.moment = moment
        await check_redactions(self.worker, self.install_asked, all_ended=False)
        entered = await still_entered(self.worker, self.entered)
        if entered != self.entered:
            self.met.add("what the merchant entered went")
        self.entered = entered
        for connection_id in sorted(self.answered):
            if await is_forgotten(self.worker, connection_id):
                self.met.add("an answer went with its shop")
                self.answered.remove(connection_id)
        for shop, model in self.shops.items():
            if (
                self.world.app.sync_mode == SyncMode.POLLING
                or model.untold
                or not await is_told_and_read(self.worker, shop)
            ):
                continue
            await check_same_as_the_shop(self.worker, shop)
            self.met.add("told and read, so the same")

    # --- helpers ---------------------------------------------------------

    async def _install(self, shop: ShopDomain) -> None:
        token = await install(self.world, shop)
        if token is not None:
            self.static_tokens[shop] = token
        self.shops[shop].installed = True

    async def _uninstall(self, shop: ShopDomain, push: Push) -> None:
        self.shops[shop].installed = False
        await uninstall(self.world, push, shop)

    async def _redact(self, shop: ShopDomain) -> None:
        if self.world.app.sync_mode == SyncMode.POLLING:
            return
        await ask_redaction(self.world, "once", shop)
        await note_redaction(self.worker, self.install_asked, shop)

    async def _open(self, shop: ShopDomain) -> None:
        if self.world.app.token_mode == TokenMode.STATIC_CREDENTIAL:
            status = await connect_static(self.world, shop, self.static_tokens[shop])
            assert status in (200, 503), status
        else:
            token = await session_token(self.world, shop)
            answer = await open_with(self.world, token)
            assert answer.status_code in (200, 503), answer.text
        if self.world.app.copies is None:
            return
        for connection in await connections(self.worker):
            if connection.shop_domain == shop and connection.state == CONNECTED:
                keeping = a_keeping(self.world.app.copies, self.picks)
                await keep_copies(self.world, shop, keeping)

    async def _wants_labels_at_once(self, shop: ShopDomain) -> None:
        """Its merchant books each label as its shop takes the goods, where the shop
        takes any."""
        copies = self.world.app.copies
        if copies is None or copies.stock != CopyStock.TAKES_STOCK:
            return
        for connection in await connections(self.worker):
            if connection.shop_domain == shop and connection.state == CONNECTED:
                await keep_copies(self.world, shop, Keeping.ONCE_TAKEN)

    async def _form_of(
        self, shop: ShopDomain, what: What, picks: random.Random
    ) -> Form | None:
        """None before the shop ever opened our app."""
        for connection in await connections(self.worker):
            if connection.shop_domain == shop:
                return await open_form(
                    self.worker, connection.id, connection.merchant_id, what, picks
                )
        return None

    async def _send(self, form: Form, picks: random.Random) -> None:
        states = {each.id: each.state for each in await connections(self.worker)}
        ended = await send_form(self.worker, form, picks, self.clock[0], self.rng)
        self.met.add(ended)
        left = states[form.connection_id] == UNINSTALLED
        assert (ended == "refused: the shop left") == left, (form, ended)
        if ended == "answered":
            self.answered.add(form.connection_id)
        if ended == "entered" and form.what == "defaults":
            self.entered.add(form.merchant_id)

    async def _move_storefront(self, shop: ShopDomain, move: Move) -> None:
        for connection in await connections(self.worker):
            if connection.shop_domain == shop:
                self.met.add(
                    await move_storefront(
                        self.worker, connection.id, move, self.clock[0]
                    )
                )

    async def _pay(self, picks: random.Random) -> None:
        sessions = await quoted_sessions(self.worker)
        if sessions:
            session_id = picks.choice(sessions)
            self.met.add(
                await pay_for(self.worker, session_id, self.clock[0], self.rng)
            )

    async def _checked_out(
        self, shop: ShopDomain, variant_id: VariantId
    ) -> CheckoutSessionId | None:
        """A buyer's checkout of one of it. None: it is not to be had."""
        now = self.clock[0]
        for connection in await connections(self.worker):
            if connection.shop_domain != shop:
                continue
            before = set(await quoted_sessions(self.worker))
            cart_id = await cart_of_one(
                self.worker, connection.merchant_id, variant_id, now, self.rng
            )
            way = a_way(self.picks)
            self.met.add(await check_out(self.worker, cart_id, now, self.rng, way=way))
            for session_id in await quoted_sessions(self.worker):
                if session_id not in before:
                    return session_id
        return None

    async def _ordered(
        self, session_id: CheckoutSessionId, shop: ShopDomain, on_the_way: OnTheWay
    ) -> OrderId | None:
        """The buyer pays, and the facts of its order are handled, but for its copy
        where the merchant's word comes first."""
        now = self.clock[0]
        self.met.add(await pay_for(self.worker, session_id, now, self.rng))
        await self._catch_up()
        await pay_at_the_psp(self.worker, self.wired.control, session_id)
        if self.world.app.copies is not None:
            await self._meets(shop, on_the_way)
        if on_the_way not in STILL_DUE:
            await self._catch_up()
        return await order_of(self.worker, session_id)

    async def _meets(self, shop: ShopDomain, on_the_way: OnTheWay) -> None:
        """Up to the first request for a copy, which meets it."""
        match on_the_way:
            case "fail_500" | "timeout_after_work" | "rate_limited":
                await fault(self.world, "orders", on_the_way)
            case "too few there":  # sold a moment ago, and we have not heard
                platform = ShopVariantId(f"{PRODUCTS[0]}-0")
                await set_stock(self.world, platform, 0, "held", shop)
            case "nothing":
                pass
            case "a word before its stock is read":
                await run_all_but(
                    self.worker,
                    self.wired.http,
                    (ConsumerName.SHOP_PRODUCT_READ,),
                    self.clock[0],
                    self.rng,
                )
                if await self._due_now((ConsumerName.SHOP_PRODUCT_READ,)):
                    self.met.add("a word before the stock its copy took is read")
            case "a word before that confirms it":
                await run_all_but(
                    self.worker,
                    self.wired.http,
                    (ConsumerName.ORDER_CONFIRM_TAKEN,),
                    self.clock[0],
                    self.rng,
                )
                if await self._due_now((ConsumerName.ORDER_CONFIRM_TAKEN,)):
                    self.met.add("a word before its shop's taking confirms it")
            case "the worker dies before" | "the worker dies after" | "a word first":
                await run_all_but(
                    self.worker,
                    self.wired.http,
                    (ConsumerName.SHOP_ORDER_COPY,),
                    self.clock[0],
                    self.rng,
                )
                due = await self._due_now((ConsumerName.SHOP_ORDER_COPY,))
                if due and on_the_way == "a word first":
                    self.met.add("a word before its copy")
                    return
                for candidate in due:
                    died = await crash_around_a_call(
                        candidate,
                        on_the_way == "the worker dies after",
                        self.wired.http,
                        self.wired.network,
                        self.clock[0],
                        self.rng,
                    )
                    if died:
                        self.met.add("crash around shop_order_copy")

    async def _give_word(
        self, order_id: OrderId, word: Word, picks: random.Random
    ) -> None:
        for order in await orders_that_waited(self.worker):
            if order.id == order_id:
                shop = await shop_of(self.worker, order.merchant_id, picks)
                now = self.clock[0]
                self.met.add(
                    await give_word(self.worker, shop, order_id, word, now, self.rng)
                )

    async def _time_is_up(self, order_id: OrderId, *, crash: bool) -> None:
        for order in await orders_that_waited(self.worker):
            if order.id == order_id:
                before = order.expires_at - timedelta(minutes=1)
                if self.clock[0] < before:  # it waits until then
                    self.clock[0] = before
                    await self._catch_up()
                self.clock[0] = max(self.clock[0], order.expires_at)
        for candidate in await self._due_now((ConsumerName.ORDER_CONFIRMATION_EXPIRE,)):
            if crash:
                self.met.add("crash in order_confirmation_expire")
                await crash_in_a_local_step(candidate, self.clock[0], self.rng)
            await self._deliver(candidate)

    async def _change_all_but_its_stock(
        self, shop: ShopDomain, how: How, variant_id: VariantId, picks: random.Random
    ) -> None:
        """The product is read anew, and its stock is as it was: that corrects
        nothing."""
        await self._catch_up()
        if not await is_held_back(self.worker, variant_id):
            return
        for changed in _for_sale(shop, how, await self._count_of(variant_id), picks):
            again = replace(changed, title="Sold as before")
            await put(self.world, again, "once", shop)
        self._changed(shop)
        await self._read_the_change(shop)
        assert await is_held_back(self.worker, variant_id), "sold on, uncorrected"
        self.met.add("held back though its product changed")

    async def _count_of(self, variant_id: VariantId) -> int:
        """What its shop counts in the pool the variant draws on."""
        return await one_value(
            self.worker,
            """
            SELECT s.quantity FROM variant v JOIN stock_pool s ON s.id = v.stock_pool_id
            WHERE v.id = %(variant)s
            """,
            {"variant": variant_id},
            int,
        )

    async def _wants_both(
        self, merchant_id: MerchantId, wanted: list[VariantId]
    ) -> None:
        """One of each in one cart, whose pool may have one for the two."""
        now = self.clock[0]
        cart_id = await cart_of_one(self.worker, merchant_id, wanted[0], now, self.rng)
        await put_in_the_cart(self.worker, cart_id, wanted[-1], 1, now)
        way = a_way(self.picks)
        started = await check_out(self.worker, cart_id, now, self.rng, way=way)
        if started == "no checkout: a line cannot be sold":
            self.met.add("two of a pool were too many")

    async def _lose_the_first(
        self, shop: ShopDomain, how: How, wanted: list[VariantId]
    ) -> None:
        """While somebody may be paying for it. The others stay as they are counted, in
        its product or in the other listing of the good."""
        if len(wanted) == 1:
            return
        count = await self._count_of(wanted[0])
        first = _for_sale(shop, how, count, random.Random(0))[0]
        rest = replace(first, sizes=first.sizes[1:])
        await put(self.world, rest, "once", shop)
        self._changed(shop)
        await self._read_the_change(shop)
        still_counts = await has_row(
            self.worker,
            """
            SELECT 1 FROM stock_taking t JOIN payment_attempt a ON a.id = t.attempt_id
            JOIN variant v ON v.stock_pool_id = t.stock_pool_id
            WHERE t.variant_id = %(gone)s AND a.state = 'action_required'
              AND NOT EXISTS (SELECT 1 FROM variant w WHERE w.id = t.variant_id)
            """,
            {"gone": wanted[0]},
        )
        if still_counts:
            self.met.add("gone while it is paid for")

    async def _count_otherwise(
        self, shop: ShopDomain, how: How, variant_id: VariantId
    ) -> None:
        """Each variant alone from now, or both together, and as many as before."""
        count = await self._count_of(variant_id)
        other: How = "a pool each" if how == "a shared pool" else "a shared pool"
        if how == "two listings":
            for listing in _for_sale(shop, how, count, random.Random(0)):
                alone = replace(listing.sizes[0], pool=None)
                await put(self.world, replace(listing, sizes=(alone,)), "once", shop)
        else:
            for counted in _for_sale(shop, other, count, random.Random(0)):
                await put(self.world, counted, "once", shop)
        self._changed(shop)
        await self._read_the_change(shop)
        moved = await has_row(
            self.worker,
            """
            SELECT 1 FROM stock_taking t JOIN variant v ON v.id = t.variant_id
            JOIN payment_attempt a ON a.id = t.attempt_id
            WHERE t.variant_id = %(variant)s AND t.stock_pool_id <> v.stock_pool_id
              AND a.state = 'action_required'
            """,
            {"variant": variant_id},
        )
        if moved:
            self.met.add("counted otherwise while one is paid for")

    async def _a_bank_moves(
        self, order: WaitedOrder | None, picks: random.Random
    ) -> None:
        """It decides a dispute, or opens one where there is none."""
        theirs = await disputes_open(self.worker)
        if theirs:
            outcome = picks.choice(BANKS_WORDS)
            await bank_decides(self.wired.control, picks.choice(theirs), outcome)
        elif order is not None:
            await dispute_order(self.worker, self.wired.control, order.id)

    async def _sell_again(self, picks: random.Random) -> None:
        held = await held_variants(self.worker)
        if held:
            chosen = picks.choice(held)
            shop = await shop_of(self.worker, chosen.merchant_id, picks)
            self.met.add(
                await sell_it_again(self.worker, shop, chosen.id, self.clock[0])
            )

    async def _sells_one(self, shop: ShopDomain, how: How) -> list[VariantId]:
        """The shop's storefront is live with one of a variant, by the merchant's number
        or the shop's stock, or one of two that share it, in one product or two.
        Empty: something else keeps it from being sold."""
        await self._faults_off()
        await self._install(shop)
        await self._open(shop)
        await self._compare_with(shop, taxed=False)
        for connection in await connections(self.worker):
            if connection.shop_domain == shop:
                there = await enter_what_sells(
                    self.worker, connection.id, self.clock[0], self.rng
                )
                if not there:
                    return []
                self.entered.add(connection.merchant_id)
        on_sale = _for_sale(shop, how, 5, random.Random(0))
        for product in on_sale:
            await put(self.world, product, "once", shop)
        self._changed(shop)
        await self._read_the_change(shop)
        for product in on_sale:
            platform_product_id = product.platform_product_id
            await self._classify_the_shops(shop, platform_product_id, CODES[0])
        await self._move_storefront(shop, "go live")
        found: list[VariantId] = []
        for product in on_sale:
            product_id = await product_in(
                self.worker, shop, product.platform_product_id
            )
            if product_id is None:
                return []
            variants = await variants_of(self.worker, product_id)
            if len(variants) != len(product.sizes):
                return []
            found.extend(variants)
        variant_id = found[0]
        for connection in await connections(self.worker):
            if connection.shop_domain != shop:
                continue
            match how:
                case "its number":
                    own, whole_shops = 1, None
                case "its shop's number":
                    own, whole_shops = None, 1
                case "stock" | "a shared pool" | "a pool each" | "two listings":
                    own, whole_shops = None, None
                    left = await stock_for(self.worker, variant_id, 1)
                    platform = ShopVariantId(f"{PRODUCTS[0]}-0")
                    await set_stock(self.world, platform, left, "once", shop)
                    await self._read_the_change(shop)
            now, rng = self.clock[0], self.rng
            await set_number(self.worker, connection.id, None, whole_shops, now, rng)
            await set_number(self.worker, connection.id, variant_id, own, now, rng)
        return found

    async def _happens(self, shop: ShopDomain, what: str, picks: random.Random) -> None:
        match what:
            case "nothing":
                return
            case "it alone leaves":  # of a merchant with another, in some runs
                await self._uninstall(shop, "once")
            case "every shop leaves" | "every shop is deleted":
                for each in SHOPS:
                    if self.shops[each].installed:
                        await self._uninstall(each, "once")
                    if what == "every shop is deleted":
                        await self._redact(each)
            case "it pauses":
                await self._move_storefront(shop, "pause")
            case "it changes":
                await self._change(shop, PRODUCTS[0], picks, "once")
            case "it sells":  # so that one is left
                variant = ShopVariantId(f"{PRODUCTS[0]}-0")
                await set_stock(self.world, variant, 1, "once", shop)
            case _:
                raise AssertionError(what)
        await self._catch_up()

    async def _start_reading(self, shop: ShopDomain, picks: random.Random) -> None:
        """A product and the whole catalog, up to the reads, which are due now."""
        await self._change(shop, picks.choice(PRODUCTS), picks, "once")
        for connection in await connections(self.worker):
            if connection.shop_domain == shop:
                async with transaction(self.worker):
                    await ask_for_run(
                        self.worker, connection.id, STAFF, self.clock[0], self.rng
                    )
        starts = (ConsumerName.SHOP_INBOX_DECODE, ConsumerName.CATALOG_RUN_START)
        for candidate in await self._due_now(starts):
            await self._deliver(candidate)

    async def _compare_with(self, shop: ShopDomain, *, taxed: bool) -> None:
        """The shop's setting is so, and read."""
        await set_taxes(self.world, included=taxed, shop=shop)
        await self._compare(shop)

    async def _compare(self, shop: ShopDomain) -> None:
        """By a comparison that begins now. One under way may have read its pages before
        what the scene changed, or wait to be retried: it ends first."""
        await self._catch_up()
        for connection in await connections(self.worker):
            if connection.shop_domain != shop:
                continue
            for _ in range(8):  # past every retry, as in `_settle`
                async with transaction(self.worker):
                    asked = await ask_for_run(
                        self.worker, connection.id, STAFF, self.clock[0], self.rng
                    )
                if not isinstance(asked, AlreadyRunning):
                    break
                self.clock[0] += timedelta(minutes=10)
                await self._catch_up()
            else:
                raise AssertionError("a comparison never ended")
        await self._catch_up()

    async def _read_the_change(self, shop: ShopDomain) -> None:
        """A shop that is polled tells of none: a scene that goes on from the change
        would go on from what we held before."""
        match self.world.app.sync_mode:
            case SyncMode.WEBHOOKS:
                await self._catch_up()
            case SyncMode.POLLING:
                await self._compare(shop)

    def _changed(self, shop: ShopDomain) -> None:
        if not self.shops[shop].installed:
            self.shops[shop].untold = True
            self.met.add("changed while our app was away")

    async def _change(
        self, shop: ShopDomain, product: ShopProductId, picks: random.Random, push: Push
    ) -> None:
        await put(self.world, new_goods(product, picks), push, shop)
        self._changed(shop)

    async def _delete(self, shop: ShopDomain, picks: random.Random, push: Push) -> None:
        there = (await shop_has(self.worker, shop)).products
        if there:
            await delete(self.world, picks.choice(there), push, shop)
            self._changed(shop)

    async def _sell(
        self,
        shop: ShopDomain,
        picks: random.Random,
        push: Push,
        product: ShopProductId | None = None,
    ) -> None:
        """One of the product's variants, or of any."""
        there: list[ShopVariantId] = []
        for variant in (await shop_has(self.worker, shop)).variants:
            if product is None or variant.startswith(f"{product}-"):
                there.append(variant)
        if there:
            variant, stock = picks.choice(there), new_stock(picks)
            await set_stock(self.world, variant, stock, push, shop)
            self._changed(shop)

    async def _classify(self, page: _Page, code: HsCode) -> None:
        shown = await shown_now(self.worker, page.product_id)
        match await classify(
            self.worker, page.product_id, code, page.shown, self.clock[0], self.rng
        ):
            case Classified():
                assert shown == page.shown, "decided on what is no longer so"
                self.met.add("classified")
            case ChangedSince():
                assert shown != page.shown, "refused for nothing"
                self.met.add("changed since it was shown")
            case None:
                assert shown is None, "it is there"

    async def _answered(self) -> None:
        """The platform answered a read of ours, and our code has not heard it."""
        during, self.during = self.during, "nothing"
        picks = self.picks
        if during == "nothing":
            return
        shop, product = self.shop_during, self.product_during
        if shop is None:
            shop, product = picks.choice(SHOPS), picks.choice(PRODUCTS)
        match during:
            case "changed":
                await self._change(shop, product, picks, "once")
                self.met.add("changed during a read")
            case "deleted":
                await self._delete(shop, picks, "once")
                self.met.add("deleted during a read")
            case "sold":
                await self._sell(shop, picks, "once", product)
                self.met.add("sold during a read")
            case "removed":
                if self.shops[shop].installed:
                    await self._uninstall(shop, "once")
                    self.met.add("our app removed during a read")
            case "gone":
                if self.shops[shop].installed:
                    await self._uninstall(shop, "once")
                    await self._redact(shop)
                    self.met.add("a shop deleted during a read")
            case "worked":
                pass
        await self._another_worker_runs()

    async def _another_worker_runs(self) -> None:
        """Until all it can take is done: what the caller holds is busy."""
        async with await connect(TEST_URL) as other:
            for _ in range(100):
                results = await drain_once(
                    other, self.wired.http, ENV, KEYS, self.clock[0], self.rng
                )
                ran = False
                for result in results:
                    assert not isinstance(result, Failed), result
                    ran = ran or isinstance(result, Ran)
                if not ran:
                    return
        raise AssertionError("the other worker never came to an end")

    async def _deliver(self, candidate: Candidate) -> None:
        await deliver(self.worker, self.wired.http, candidate, self.clock[0], self.rng)

    async def _catch_up(self) -> None:
        await catch_up(self.worker, self.wired.http, self.clock[0], self.rng)

    async def _put_one_size(
        self,
        shop: ShopDomain,
        product: ShopProductId,
        sku: MerchantSku | None,
        picks: random.Random,
    ) -> None:
        one = replace(
            new_goods(product, picks),
            sizes=(size(product, "0", sku),),
        )
        await put(self.world, one, "once", shop)
        self._changed(shop)
        await self._read_the_change(shop)

    async def _classify_the_shops(
        self, shop: ShopDomain, product: ShopProductId, code: HsCode
    ) -> None:
        """If we have read it."""
        product_id = await product_in(self.worker, shop, product)
        if product_id is None:
            return
        shown = await shown_now(self.worker, product_id)
        if shown is not None:
            await self._classify(_Page(product_id, shown), code)

    def _due(self, among: tuple[ConsumerName, ...]) -> list[Candidate]:
        return self.run(self._due_now(among))

    async def _due_now(self, among: tuple[ConsumerName, ...]) -> list[Candidate]:
        return await due_of(self.worker, self.clock[0], among)

    # --- the drain -------------------------------------------------------

    async def _faults_off(self) -> None:
        async with transaction(self.worker):
            await shop_faults_off(self.worker)
        self.wired.network.refuse_next = 0

    async def _drain_and_check(self) -> None:
        """What the platform still holds stays lost: only the comparison finds it."""
        await self._faults_off()
        await self._settle()
        for shop, model in self.shops.items():
            if model.installed:
                await self._open(shop)
        await self._settle()
        await end_every_dispute(self.worker, self.wired.control, self.picks)
        self.clock[0] += TIME_TO_CONFIRM
        await self._settle()
        for _ in range(3):  # what it asks again may wait for it once more
            asked = await a_person_ends_what_is_left(
                self.worker, self.clock[0], self.rng
            )
            if asked == 0:
                break
            self.met.add("a copy waited for a person")
            await self._settle()
        self.clock[0] = next_night(self.clock[0])
        await self._settle()
        await self._check_now()
        await check_confirmations_ended(self.worker)
        await check_copies_ended(self.worker)
        for connection in await connections(self.worker):
            shop = connection.shop_domain
            if self.shops[shop].installed:
                assert connection.state == CONNECTED, connection
                await check_same_as_the_shop(self.worker, shop)
                await check_tax_setting(self.worker, shop)
                await check_brand(self.worker, shop)
        await check_redactions(self.worker, self.install_asked, all_ended=True)
        await check_none_left_open(self.worker, self.clock[0])
        self.met |= await check_carts_end(self.worker, self.wired, self.clock, self.rng)
        await check_moments(self.worker, RUN_START, self.clock[0])
        await trace_state(self.worker)

    async def _settle(self) -> None:
        """Past every retry, of which one may wait an hour."""
        for _ in range(8):
            self.clock[0] += timedelta(minutes=10)
            await self._catch_up()
        assert await unhandled_but_renewals(self.worker) == 0

    async def _reached(self) -> set[str]:
        reached = self.met | await reach.facts_sent(self.worker)
        reached |= await catalog_reached(self.worker)
        reached |= await storefronts_reached(self.worker)
        reached |= await takings_reached(self.worker)
        reached |= await confirmations_reached(self.worker)
        reached |= await copies_reached(self.worker)
        return reached & set(MILESTONES)


def test_what_we_hold_is_what_the_shop_has_through_lost_webhooks_and_crashes(
    migrated_test_database: str,
    hypothesis_profile: Profile,
) -> None:
    TALLY.clear()
    replay.run_rounds(
        "catalog-flow",
        CatalogFlow,
        MILESTONES,
        TALLY,
        settings(deadline=None),
        examples=examples(hypothesis_profile, 30),
        reach_dir=reach.REACH_DIR,
    )


def test_a_scene_goes_on_from_its_change_though_a_comparison_waits_to_be_retried(
    migrated_test_database: str,
) -> None:
    """Of the soak of 30-Dec-2026: a comparison that the shop failed to answer was
    still under way, so that no other began, and two buyers wanted what we had read of
    the product before."""
    shop = SHOPS[0]
    flow = CatalogFlow()
    try:
        flow.shops_are_connected(
            rng=random.Random(0),
            picks=random.Random(0),
            flavour="static",
            copies=None,
            one_merchant=False,
            ran=True,
        )
        uncounted = replace(size(PRODUCTS[0], "0", None), stock=None)
        before = replace(new_goods(PRODUCTS[0], random.Random(0)), sizes=(uncounted,))
        flow.run(put(flow.world, before, "once", shop))
        flow.a_person_asks_for_a_comparison(shop=shop)
        flow.the_worker_catches_up()
        flow.the_next_call_goes_wrong(kind="fail_500", operation="products")
        flow.a_person_asks_for_a_comparison(shop=shop)
        flow.the_worker_catches_up()
        flow.two_buyers_want_the_last_one(
            shop=shop,
            picks=random.Random(0),
            how="its number",
            then="counted otherwise",
        )
    finally:
        flow.teardown()


def test_a_copy_may_stay_in_a_shop_that_left_without_telling_us(
    migrated_test_database: str,
) -> None:
    """Of a fuzz run of 30-Dec-2026: the shop's word that it removed our app was held,
    so we still had its key as the order timed out, and the check wanted the copy
    cancelled there."""
    shop = SHOPS[0]
    flow = CatalogFlow()
    try:
        flow.shops_are_connected(
            rng=random.Random(0),
            picks=random.Random(0),
            flavour="signed",
            copies=OrderCopies(CopyStock.TAKES_STOCK, DuplicateGuard.VENDOR_CONSTRAINT),
            one_merchant=False,
            ran=True,
        )
        flow.two_buyers_want_the_last_one(
            shop=shop, picks=random.Random(0), how="stock", then="nothing"
        )
        flow.the_worker_catches_up()
        flow.a_buyer_answers_at_the_psp(picks=random.Random(2))  # who pays
        flow.the_worker_catches_up()
        assert "a copy made" in flow.run(copies_reached(flow.worker))
        flow.a_shop_removes_our_app(shop=shop, push="held")
    finally:
        flow.teardown()
