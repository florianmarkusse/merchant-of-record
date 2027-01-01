"""Shops connected and their products kept under real concurrency
(docs/design-storefront.md §4, §5, §10; docs/design-architecture.md §10, layer 3): what
the serial connecting-flow and catalog-flow cannot show, such as a read written without
the product's lock, or two products that a SKU moves between, each read at once.

A run starts with three shops of one merchant that have products. Two have opened our
app, in one run of two read already, and changed since; the third opens it during the
run. In two runs of three goods of theirs sell abroad already: a checkout is quoted and
carts are full, and in half of those both shops have just removed our app, which we are
about to find out as the buyers go on. Up to eight workers, a monitor, the driver and
two people start on that at once.

The driver is the merchants' shops and the platform: products change, go and sell, with
the webhook sent once, twice or later; our app is removed, and installed again; a shop
asks for its data to be deleted, in some runs all of them at once; its prices include
tax from now, or no longer; calls fail, are refused or come too often; a worker dies at
its call or in a local step; a fact is met again; the clock moves, now and then to a
token's renewal or to the next night. The people open our app from a shop, also twice at
once, classify a product some turns after they read its page, ask for a comparison,
enter what a merchant does, some turns after they are shown the form, let its storefront
go live or pause, and buy there: a cart, a checkout from it, the pay step, and what they
do at the PSP. A shop that has just removed our app still gets an opening, from a page
opened before or with the credential its merchant holds. Where the shops do not leave,
there is one of the goods that sell abroad for two buyers with a checkout each, by the
merchant's number or by stock, which two variants may share, of one product or of two
that list the same good. As staff they give it another address, some turns after they
opened its page.

The monitor checks every connection's history, the rules of catalog_checks.py and that
nothing is left of a deleted shop, and those of storefront_checks.py,
taking_checks.py and confirming_checks.py, one snapshot at a time. Drained, every shop
that has our app is connected with a token it takes, and what we hold is what the shop
has: first with every webhook told and no comparison since, where nothing was missed,
then after a night, whatever got lost. Orders that wait for their merchant get no answer
here but the end of their 2 days (`test_confirming_runs.py` has the rest).
"""

import asyncio
import random
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import timedelta

from fuzz_check import parallel_run, postgresql_scheduler
from postgresql_kit.connection import transaction
from postgresql_kit.rows import one_value

from mor.catalog.classifying import ChangedSince, Classified
from mor.db.connect import Connection, connect
from mor.dev_vendors.shop import FLAVOURS
from mor.ids import (
    CartId,
    CheckoutSessionId,
    MerchantId,
    MerchantSku,
    ShopDomain,
    ShopProductId,
    ShopVariantId,
    StorefrontId,
    StorefrontSlug,
    VariantId,
)
from mor.messaging.routing import ConsumerName
from mor.orders.confirmations import TIME_TO_CONFIRM
from mor.shops.comparing import RunStarted, ask_for_run, next_night
from mor.shops.records import RedactionEnd, SyncMode, TokenMode
from tests.budget import Profile, examples
from tests.concurrent.actions import (
    a_due_fact_is_met_twice,
    a_fact_is_met_again,
    a_local_step_crashes,
    run_all_but,
)
from tests.concurrent.run import (
    LOOKS,
    Run,
    assert_replays,
    drain,
    due_now,
    idle,
    move_clock,
    open_ours,
    run_concurrently,
    run_reached,
    started,
    stream,
    until_people_left,
    until_quiet,
)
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
from tests.flow.confirming_checks import (
    check_confirmations,
    check_confirmations_ended,
    nothing_seen,
)
from tests.flow.connecting_checks import (
    CONNECTED,
    check_connections,
    check_every_connection,
    connections,
    token_is_of_this_install,
    unhandled_but_renewals,
)
from tests.flow.entering_actions import WHATS, open_form, send_form
from tests.flow.forgetting_checks import (
    check_forgotten,
    check_redactions,
    enter,
    has_entered,
    note_redaction,
)
from tests.flow.storefront_actions import (
    MOVES,
    STOREFRONT_MILESTONES,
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
    quoted_sessions,
    send_address_form,
    set_number,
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
    takings_reached,
)
from tests.helpers import (
    TEST_URL,
    RefusingTransport,
    Wired,
    WorkerCrash,
    shop_faults_off,
)
from tests.run_clock import RUN_START, check_moments
from tests.shops.catalog import (
    Goods,
    check_same_as_the_shop,
    delete,
    one_listing,
    put,
    set_stock,
    sharing,
    size,
)
from tests.shops.support import (
    PERSON,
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
    set_brand,
    set_taxes,
    uninstall,
)


SHOPS = (
    ShopDomain("linen.example"),
    ShopDomain("silk.example"),
    ShopDomain("wool.example"),
)
# Of what sells abroad: a product, or the two that list the same good.
LISTINGS = (ShopProductId("abroad"), ShopProductId("abroad-too"))
KINDS = ("alone", "a shared pool", "a shared pool", "two listings", "two listings")
LEAST_ACTIONS = 8
MOST_ACTIONS = 18
LEAST_VISITS = 5
MOST_VISITS = 11
# The platform's answer for a shop without our app.
NO_APP = 409
# How many turns pass between two changes at a shop that belong together.
TURNS_BETWEEN = (0, 1, 3, 10, 30)
READING_TURNS = (0, 1, 1, 8, 30)
PUSHES = ("once", "once", "once", "twice", "held")
STEPS = (
    ConsumerName.SHOP_INBOX_DECODE,
    ConsumerName.SHOP_NOTICE_MATCH,
    ConsumerName.SHOP_STOCK_MATCH,
    ConsumerName.CATALOG_RUN_START,
    ConsumerName.SHOP_REDACT,
)
# The driver's.
ACTIONS = (
    "a product changes",
    "a product changes",
    "a product changes",
    "a product changes twice",
    "a product changes twice",
    "a sku moves",
    "a sku moves",
    "a sku moves",
    "a new product sells at once",
    "a new product sells at once",
    "a product goes",
    "a product sells",
    "a product sells",
    "a shop removes our app",
    "a shop installs our app anew",
    "a shop leaves for good",
    "a shop leaves for good",
    "a shop leaves and comes back",
    "a shop leaves and comes back",
    "every shop leaves for good",
    "held webhooks come",
    "a call goes wrong",
    "a connection refused",
    "a worker dies at its call",
    "a step crashes",
    "a fact met again",
    "a stock match met twice",
    "the clock moves",
    "the clock moves",
    "a shop is opened as its token is due",
    "a shop is opened as its token is due",
    "the night comes",
)
# Drawn beside those, so that a run has as many of the others.
MOST_TAX_CHANGES = 3
MOST_ENTRIES = 3
# A person's.
VISITS = (
    "opens our app",
    "opens our app",
    "opens our app",
    "opens our app",
    "opens our app",
    "classifies",
    "classifies",
    "classifies",
    "asks for a comparison",
    "opens or pauses its storefront",
    "changes its address",
    "changes its address",
    "buys",
    "buys",
    "buys",
    "buys",
    "pays",
    "pays",
    "answers at the PSP",
    "answers at the PSP",
)
MILESTONES = (
    "a shop connected during the run",
    "opened while it was removed",
    "an opening died",
    "kept news matched",
    "a run replaced",
    "a run stopped",
    "a run of several pages",
    "a night's run",
    "a person asked for a run",
    "a run was under way already",
    "classified",
    "changed since it was shown",
    "a code withdrawn",
    "a code followed a SKU",
    "a product removed",
    "one good's listings have one code",
    "one good sold from two listings",
    "a new listing counted its good otherwise",
    "a token renewed",
    "a worker died at its call",
    "told and read, so the same",
    "never lost its access",
    "a shop with products deleted",
    "a shop deleted beside one that stays",
    "a shop asked, and has our app",
    "what the merchant entered went",
    "entered",
    "answered",
    "refused: the shop left",
    "refused: the setting changed",
    "a number set",
    "a task paused at a lock",
    *STOREFRONT_MILESTONES,
    "a cart ended",
)


@dataclass(kw_only=True)
class _World:
    """One run: what its tasks share."""

    run: Run
    shops: Shops
    network: RefusingTransport
    rng: random.Random  # the driver's picks
    installed: set[ShopDomain]
    # Changed while our app was away, which no webhook tells.
    untold: set[ShopDomain]
    # Never removed our app, so that only we could lose their access.
    faithful: set[ShopDomain]
    # No answer of the platform is lost in this run: one that is lost may have ended the
    # refresh token we hold, and the merchant must then open our app again. Nor does
    # the clock move under a call: a request for a token is signed for a minute only.
    calm: bool
    new_products: int
    install_asked: dict[str, int]  # `check_redactions`
    opening: int  # how many people are at it
    met: set[str]
    carts: list[CartId]  # full, for the buyers
    last_ones: list[CheckoutSessionId]  # each for the only one there is
    leaving: bool  # both shops removed our app before the tasks start
    static_tokens: dict[ShopDomain, str]
    # Of the page of ours a person last opened from each shop.
    sessions: dict[ShopDomain, str]


async def _install_shop(state: _World, shop: ShopDomain) -> None:
    token = await install(state.shops, shop)
    if token is not None:
        state.static_tokens[shop] = token


# --- the driver: the shops and the platform ------------------------------------------


async def _change(state: _World, shop: ShopDomain, times: int) -> None:
    product = state.rng.choice(PRODUCTS)
    for _ in range(times):
        push = state.rng.choice(PUSHES)
        await put(state.shops, new_goods(product, state.rng), push, shop)
    _changed(state, shop)


def _one_size(
    product: ShopProductId, sku: MerchantSku | None, rng: random.Random
) -> Goods:
    return replace(new_goods(product, rng), sizes=(size(product, "0", sku),))


async def _move_a_sku(state: _World, shop: ShopDomain) -> None:
    """From one product to another, of that shop or of the merchant's others: the two
    are read at once, and each decides the SKU's code from who carries it."""
    rng = state.rng
    first, second = rng.sample(PRODUCTS, 2)
    sku = rng.choice(SKUS)
    other = rng.choice(SHOPS)
    await put(state.shops, _one_size(first, sku, rng), "once", shop)
    _changed(state, shop)
    for _ in range(rng.choice(TURNS_BETWEEN)):
        await idle(state.run)
    await put(state.shops, _one_size(second, sku, rng), "once", other)
    await put(state.shops, _one_size(first, None, rng), "once", shop)
    _changed(state, other)


async def _sell_a_new_product(state: _World, shop: ShopDomain) -> None:
    """The news of its stock may come between the answer to its first read and the
    write of that, when we know no such variant, or only another listing of the good."""
    state.new_products += 1
    product = ShopProductId(f"n-{state.new_products}")
    goods = _one_size(product, None, state.rng)
    if state.rng.randrange(2) == 0:
        goods = one_listing(product, LISTED)
    await put(state.shops, goods, "once", shop)
    for _ in range(state.rng.choice(TURNS_BETWEEN)):
        await postgresql_scheduler.gate(state.run.schedule, "turn: before it sells")
    stock = goods.sizes[0].stock
    sold = 3 if stock is None else stock - 1  # or it is counted from now
    await set_stock(state.shops, goods.sizes[0].platform_variant_id, sold, "once", shop)
    _changed(state, shop)


async def _pass_time(state: _World, by: timedelta) -> None:
    if not state.calm:
        move_clock(state.run, by)
        return
    async with await open_ours(state.run) as conn:
        for _ in range(LOOKS):
            # No other task goes between this look and the move.
            if await due_now(conn, state.run.clock[0]) == 0 and state.opening == 0:
                move_clock(state.run, by)
                return
            await idle(state.run)
    raise AssertionError("somebody was always calling")


async def _open_as_the_token_is_due(state: _World, shop: ShopDomain) -> None:
    """A worker renews it at that moment."""
    await _pass_time(state, timedelta(minutes=55))
    if shop in state.installed:
        await _try_to_open(state, shop)


def _changed(state: _World, shop: ShopDomain) -> None:
    if shop not in state.installed:
        state.untold.add(shop)


async def _leave_for_good(state: _World, shop: ShopDomain) -> None:
    if shop in state.installed:
        state.installed.remove(shop)
        state.faithful.discard(shop)
        await uninstall(state.shops, state.rng.choice(PUSHES), shop)
    for _ in range(state.rng.choice(TURNS_BETWEEN)):
        await idle(state.run)
    if state.shops.app.sync_mode == SyncMode.POLLING:
        return
    await ask_redaction(state.shops, state.rng.choice(PUSHES), shop)
    async with await open_ours(state.run) as conn:
        await note_redaction(conn, state.install_asked, shop)


async def _act(state: _World, action: str) -> None:
    rng = state.rng
    shop = rng.choice(SHOPS)
    match action:
        case "a product changes":
            await _change(state, shop, 1)
        case "a product changes twice":
            await _change(state, shop, 2)
        case "a sku moves":
            await _move_a_sku(state, shop)
        case "a new product sells at once":
            await _sell_a_new_product(state, shop)
        case "a product goes":
            async with await open_ours(state.run) as conn:
                there = (await shop_has(conn, shop)).products
            if there:
                await delete(state.shops, rng.choice(there), rng.choice(PUSHES), shop)
                _changed(state, shop)
        case "a product sells":
            async with await open_ours(state.run) as conn:
                variants = (await shop_has(conn, shop)).variants
            if variants:
                await set_stock(
                    state.shops,
                    rng.choice(variants),
                    new_stock(rng),
                    rng.choice(PUSHES),
                    shop,
                )
                _changed(state, shop)
        case "a shop removes our app":
            if shop in state.installed:
                state.installed.remove(shop)
                state.faithful.discard(shop)
                await uninstall(state.shops, rng.choice(PUSHES), shop)
        case "a shop installs our app anew":
            state.faithful.discard(shop)
            if shop in state.installed:
                await uninstall(state.shops, rng.choice(PUSHES), shop)
            await _install_shop(state, shop)
            state.installed.add(shop)
        case "a shop leaves for good":
            await _leave_for_good(state, shop)
        case "a shop leaves and comes back":
            await _leave_for_good(state, shop)
            for _ in range(rng.choice(TURNS_BETWEEN)):
                await idle(state.run)
            await _install_shop(state, shop)
            state.installed.add(shop)
            await _try_to_open(state, shop)
        case "every shop leaves for good":
            for each in SHOPS:
                await _leave_for_good(state, each)
        case "a shop changes its tax setting and its look":
            await set_taxes(state.shops, included=rng.randrange(2) == 0, shop=shop)
            await set_brand(state.shops, rng.choice(BRANDS), shop)
        case "held webhooks come":
            await release_webhooks(state.shops)
        case "a call goes wrong":
            operation = rng.choice(("products", "products", "token"))
            kinds = ["fail_500"]
            if not state.calm:
                kinds.append("timeout_after_work")
            if operation == "products":
                kinds.append("rate_limited")
            await fault(state.shops, operation, rng.choice(kinds))
        case "a connection refused":
            state.network.refuse_next = min(state.network.refuse_next + 1, 2)
        case "a worker dies at its call":
            state.network.crash_next = (
                "before_send"
                if state.calm
                else rng.choice(("before_send", "after_answer"))
            )
        case "a step crashes":
            await a_local_step_crashes(state.run, rng, STEPS)
        case "a fact met again":
            await a_fact_is_met_again(state.run, rng, STEPS)
        case "a stock match met twice":
            await a_due_fact_is_met_twice(state.run, rng, ConsumerName.SHOP_STOCK_MATCH)
        case "the clock moves":
            await _pass_time(state, timedelta(seconds=rng.randint(0, 120)))
        case "a shop is opened as its token is due":
            await _open_as_the_token_is_due(state, rng.choice(SHOPS[:2]))
        case "the night comes":
            now = state.run.clock[0]
            await _pass_time(state, next_night(now) - now)
        case _:
            raise AssertionError(f"unknown action {action!r}")


async def _drive(state: _World, actions: Sequence[str]) -> None:
    for action in actions:
        await postgresql_scheduler.gate(state.run.schedule, f"turn: {action}")
        await _act(state, action)
    await until_people_left(state.run)
    state.network.refuse_next = 0
    state.network.crash_next = None
    await _faults_off(state)
    await release_webhooks(state.shops)
    await _settle(state)
    await _check_still_connected(state)
    # A shop whose app came back while nobody opened it stays away until someone does.
    for shop in SHOPS:
        if shop not in state.installed:
            await _install_shop(state, shop)
            state.installed.add(shop)
        assert await _open(state, shop) == 200, shop
    await _settle(state)
    await _check_told(state)
    move_clock(state.run, TIME_TO_CONFIRM)
    await _settle(state)
    now = state.run.clock[0]
    move_clock(state.run, next_night(now) - now)
    await _settle(state)


async def _settle(state: _World) -> None:
    """Past every retry and renewal, with no call under way as the clock moves."""
    await until_quiet(state.run)
    await drain(state.run, 14)


async def _check_still_connected(state: _World) -> None:
    """Every token was renewed since, which the platform refuses for one that we let an
    older answer overwrite."""
    if not state.calm:
        return
    async with await open_ours(state.run) as conn:
        for connection in await connections(conn):
            if connection.shop_domain in state.faithful:
                assert connection.state == CONNECTED, connection
                state.met.add("never lost its access")


async def _faults_off(state: _World) -> None:
    async with await open_ours(state.run) as conn, transaction(conn):
        await shop_faults_off(conn)


async def _check_told(state: _World) -> None:
    """Before any night's comparison could mend what a read missed."""
    if state.shops.app.sync_mode == SyncMode.POLLING:
        return
    async with await open_ours(state.run) as conn:
        for shop in SHOPS:
            if shop in state.untold or not await is_told_and_read(conn, shop):
                continue
            await check_same_as_the_shop(conn, shop)
            state.met.add("told and read, so the same")


# --- the people ----------------------------------------------------------------------


async def _open(state: _World, shop: ShopDomain) -> int | None:
    """What we answer; None if the person has nothing to open our app with. A shop
    that has just removed it gives no new session, but a page opened before sends its
    own, and a merchant still has the credential to paste."""
    if state.shops.app.token_mode == TokenMode.STATIC_CREDENTIAL:
        return await connect_static(
            state.shops,
            shop,
            state.static_tokens[shop],
            open_connection=state.run.open_connection,
        )
    url = f"{state.shops.app.base_url}/{shop}/open"
    clicked = await state.shops.wired.control.post(url, json={"person": PERSON})
    if clicked.status_code != NO_APP:
        assert clicked.status_code == 200, clicked.text
        state.sessions[shop] = clicked.json()["session_token"]
    token = state.sessions.get(shop)
    if token is None:
        return None
    return (await open_with(state.shops, token)).status_code


async def _opens_our_app(state: _World, rng: random.Random) -> None:
    shop = rng.choice(SHOPS)
    if shop in state.installed and rng.randrange(6) == 0:
        state.network.crash_next = "before_send"  # this opening's call, mostly
    await _try_to_open(state, shop)


async def _try_to_open(state: _World, shop: ShopDomain) -> None:
    state.opening += 1
    try:
        status = await _open(state, shop)
    except WorkerCrash:
        state.met.add("an opening died")
        return
    finally:
        state.opening -= 1
    # 401: the clock moved past the session's minute. 409: the shop removed our app.
    assert status in (None, 200, 401, 409, 503), status
    if status == 409:
        state.met.add("opened while it was removed")


async def _classifies(state: _World, rng: random.Random) -> None:
    async with await open_ours(state.run) as conn:
        known = await known_products(conn)
        if not known:
            return
        product_id = rng.choice(known)
        shown = await shown_now(conn, product_id)
        if shown is None:
            return
        for _ in range(rng.choice(READING_TURNS)):
            await postgresql_scheduler.gate(state.run.schedule, "turn: reads the page")
        # At times two people read one page, and each sends a code.
        for _ in range(rng.choice((1, 1, 1, 2))):
            match await classify(
                conn,
                product_id,
                rng.choice(CODES),
                shown,
                state.run.clock[0],
                stream(state.run),
            ):
                case Classified():
                    state.met.add("classified")
                case ChangedSince():
                    state.met.add("changed since it was shown")
                case None:
                    pass


async def _asks_for_a_comparison(state: _World, rng: random.Random) -> None:
    async with await open_ours(state.run) as conn:
        found = await connections(conn)
        if not found:
            return
        async with transaction(conn):
            asked = await ask_for_run(
                conn,
                rng.choice(found).id,
                STAFF,
                state.run.clock[0],
                stream(state.run),
            )
        if isinstance(asked, RunStarted):
            state.met.add("a person asked for a run")
        else:
            state.met.add("a run was under way already")


async def _enters_something(state: _World, rng: random.Random) -> None:
    async with await open_ours(state.run) as conn:
        found = await connections(conn)
        if not found:
            return
        shop = rng.choice(found)
        what = rng.choice(WHATS)
        form = await open_form(conn, shop.id, shop.merchant_id, what, rng)
        for _ in range(rng.choice(READING_TURNS)):
            await postgresql_scheduler.gate(state.run.schedule, "turn: fills it in")
        now = state.run.clock[0]
        state.met.add(
            await send_form(conn, form, rng, now, stream(state.run), alone=False)
        )


async def _moves_its_storefront(state: _World, rng: random.Random) -> None:
    async with await open_ours(state.run) as conn:
        found = await connections(conn)
        if found:
            shop, move = rng.choice(found), rng.choice(MOVES)
            now = state.run.clock[0]
            state.met.add(await move_storefront(conn, shop.id, move, now))


async def _changes_its_address(state: _World, rng: random.Random) -> None:
    async with await open_ours(state.run) as conn:
        sellers = await merchants_selling(conn)
        if not sellers:
            return
        seller = rng.choice(sellers)
        naming = await open_address_form(conn, seller, rng)
        for _ in range(rng.choice(READING_TURNS)):
            await postgresql_scheduler.gate(state.run.schedule, "turn: types it")
        now, ids = state.run.clock[0], stream(state.run)
        state.met.add(await send_address_form(conn, seller, naming, now, ids))


async def _buys(state: _World, rng: random.Random) -> None:
    async with await open_ours(state.run) as conn:
        now, ids = state.run.clock[0], stream(state.run)
        cart_id: CartId | None
        if state.carts:
            cart_id = state.carts.pop()
        else:
            sellers = await merchants_selling(conn)
            cart_id = await fill_a_cart(conn, rng.choice(sellers), rng, now, ids)
        if cart_id is None:
            return
        for _ in range(rng.choice(READING_TURNS)):
            await postgresql_scheduler.gate(state.run.schedule, "turn: looks around")
        state.met.add(
            await check_out(
                conn, cart_id, state.run.clock[0], ids, way=a_way(rng), alone=False
            )
        )


async def _pays(state: _World, rng: random.Random) -> None:
    async with await open_ours(state.run) as conn:
        sessions = await quoted_sessions(conn)
        if state.last_ones:
            sessions = [state.last_ones.pop()]
        if sessions:
            now, ids = state.run.clock[0], stream(state.run)
            session_id = rng.choice(sessions)
            state.met.add(await pay_for(conn, session_id, now, ids, alone=False))
            # Now, as a shop that is deleted later takes its variants along.
            state.met |= await takings_reached(conn)


async def _answers_at_the_psp(state: _World, rng: random.Random) -> None:
    async with await open_ours(state.run) as conn:
        await answer_payments(conn, state.shops.wired.control, rng)


async def _visit(state: _World, rng: random.Random) -> None:
    visits: list[str] = list(
        rng.choices(VISITS, k=rng.randint(LEAST_VISITS, MOST_VISITS))
    )
    visits.extend(["enters something"] * rng.randint(1, MOST_ENTRIES))
    rng.shuffle(visits)
    if state.leaving:
        visits.insert(0, rng.choice(("buys", "pays")))
    elif state.last_ones:
        visits.insert(0, "pays")
    for visit in visits:
        await postgresql_scheduler.gate(state.run.schedule, f"turn: {visit}")
        match visit:
            case "opens our app":
                await _opens_our_app(state, rng)
            case "classifies":
                await _classifies(state, rng)
            case "asks for a comparison":
                await _asks_for_a_comparison(state, rng)
            case "opens or pauses its storefront":
                await _moves_its_storefront(state, rng)
            case "changes its address":
                await _changes_its_address(state, rng)
            case "buys":
                await _buys(state, rng)
            case "pays":
                await _pays(state, rng)
            case "answers at the PSP":
                await _answers_at_the_psp(state, rng)
            case "enters something":
                await _enters_something(state, rng)
            case _:
                raise AssertionError(f"unknown visit {visit!r}")


# --- the run -------------------------------------------------------------------------


async def _read_setup_goods(state: _World, conn: Connection) -> None:
    """The setup changes products after the initial comparison may have finished.
    Polling shops have no webhook to trigger another read."""
    if state.shops.app.sync_mode == SyncMode.POLLING:
        for connection in await connections(conn):
            async with transaction(conn):
                await ask_for_run(
                    conn, connection.id, STAFF, state.run.clock[0], stream(state.run)
                )
    await run_all_but(state.run, conn, state.shops.wired.http, ())


async def _start_selling(state: _World, merchant_id: MerchantId) -> None:
    """Of each of the two shops one product that sells abroad, a checkout that can be
    paid and carts to check out."""
    rng = state.rng
    for shop in SHOPS[:2]:
        abroad = _one_size(LISTINGS[0], MerchantSku(f"ABROAD-{shop}"), rng)
        kind = rng.choice(KINDS)
        if kind == "a shared pool":
            other = size("abroad", "1", f"SECOND-PRINT-{shop}")
            abroad = sharing(replace(abroad, sizes=(*abroad.sizes, other)), 1)
        elif kind == "two listings":
            for product in LISTINGS:
                one = one_listing(product, f"ABROAD-{shop}", 1).sizes
                await put(
                    state.shops,
                    replace(abroad, platform_product_id=product, sizes=one),
                    "once",
                    shop,
                )
            continue
        await put(state.shops, abroad, "once", shop)
    async with await open_ours(state.run) as conn:
        await _read_setup_goods(state, conn)
        now, ids = state.run.clock[0], stream(state.run)
        for product_id in await known_products(conn):
            shown = await shown_now(conn, product_id)
            assert shown is not None, product_id
            await classify(conn, product_id, CODES[0], shown, now, ids)
        for connection in await connections(conn):
            await move_storefront(conn, connection.id, "go live", now)
        for _ in range(4):
            cart_id = await fill_a_cart(conn, merchant_id, rng, now, ids)
            if cart_id is not None:
                state.carts.append(cart_id)
        for cart_id in state.carts[:2]:
            state.met.add(await check_out(conn, cart_id, now, ids, way=a_way(rng)))
        state.leaving = rng.randrange(3) == 0
        if state.leaving:
            for shop in SHOPS[:2]:
                state.installed.remove(shop)
                state.faithful.discard(shop)
                await uninstall(state.shops, "once", shop)
            renewal = (ConsumerName.SHOP_ACCESS_RENEW,)
            await run_all_but(state.run, conn, state.shops.wired.http, renewal)
        else:
            await _leave_one(conn, state, merchant_id)


async def _leave_one(conn: Connection, state: _World, merchant_id: MerchantId) -> None:
    """One of the first shop's goods is left, and two buyers have a checkout for it, or
    each for another variant that draws on its pool, which may have one for each."""
    now, ids = state.run.clock[0], stream(state.run)
    shop = SHOPS[0]
    wanted: list[VariantId] = []
    for product in LISTINGS:
        product_id = await product_in(conn, shop, product)
        if product_id is not None:
            wanted.extend(await variants_of(conn, product_id))
    assert wanted, "read just now"
    if len(wanted) == 1 and state.rng.randrange(3) != 0:
        for connection in await connections(conn):
            if connection.shop_domain == shop:
                await set_number(conn, connection.id, wanted[0], 1, now, ids)
    else:
        platform = await one_value(
            conn,
            "SELECT platform_variant_id FROM variant WHERE id = %(variant)s",
            {"variant": wanted[0]},
            str,
        )
        left = 1 if len(wanted) == 1 else state.rng.choice((1, 2, 2))
        await set_stock(state.shops, ShopVariantId(platform), left, "once", shop)
        await _read_setup_goods(state, conn)
    before = set(await quoted_sessions(conn))
    for variant_id in (wanted[0], wanted[-1]):
        cart_id = await cart_of_one(conn, merchant_id, variant_id, now, ids)
        await check_out(conn, cart_id, now, ids, way=a_way(state.rng))
    for session_id in await quoted_sessions(conn):
        if session_id not in before:
            state.last_ones.append(session_id)


async def _start(state: _World) -> None:
    """Before the tasks start; see the module's docstring."""
    rng = state.rng
    sells_abroad = rng.randrange(3) != 0
    merchant_id = await new_merchant(state.shops)
    for shop in SHOPS:
        await link(state.shops, merchant_id, shop)
        await _install_shop(state, shop)
        included = not sells_abroad and rng.randrange(2) == 0
        await set_taxes(state.shops, included=included, shop=shop)
        for product in PRODUCTS[: rng.randint(2, 4)]:
            await put(state.shops, new_goods(product, rng), "once", shop)
    async with await open_ours(state.run) as conn:
        await enter(conn, merchant_id, state.run.clock[0], stream(state.run))
        now, ids = state.run.clock[0], stream(state.run)
        await open_for_business(
            conn, state.shops.wired.control, [merchant_id], now, ids
        )
    for shop in SHOPS[:2]:
        assert await _open(state, shop) == 200
    if rng.randrange(2) == 0:
        async with await open_ours(state.run) as conn:
            await run_all_but(state.run, conn, state.shops.wired.http, ())
            for product_id in await known_products(conn):
                shown = await shown_now(conn, product_id)
                assert shown is not None, product_id
                if rng.randrange(3) != 0:
                    code = rng.choice(CODES)
                    now, ids = state.run.clock[0], stream(state.run)
                    await classify(conn, product_id, code, shown, now, ids)
    if rng.randrange(4) != 0:
        async with await open_ours(state.run) as conn:
            shop = rng.choice(await connections(conn))
            await move_storefront(conn, shop.id, "go live", state.run.clock[0])
    if sells_abroad:
        await _start_selling(state, merchant_id)
        return
    for shop in SHOPS[:2]:
        await _change(state, shop, 2)


async def _check_drained(state: _World, wired: Wired) -> None:
    async with await connect(TEST_URL) as conn:
        assert await unhandled_but_renewals(conn) == 0
        await check_connections(conn)
        await check_catalog(conn)
        await check_forgotten(conn)
        ends = await check_redactions(conn, state.install_asked, all_ended=True)
        if RedactionEnd.STILL_INSTALLED in ends:
            state.met.add("a shop asked, and has our app")
        if not await has_entered(conn):
            state.met.add("what the merchant entered went")
        found = await connections(conn)
        assert [each.shop_domain for each in found] == list(SHOPS)
        for connection in found:
            assert connection.state == CONNECTED, connection
            assert await token_is_of_this_install(conn, connection), connection
            await check_same_as_the_shop(conn, connection.shop_domain)
            await check_tax_setting(conn, connection.shop_domain)
            await check_brand(conn, connection.shop_domain)
        await check_storefronts(conn)
        await check_takings(conn)
        await check_none_left_open(conn, state.run.clock[0])
        await check_confirmations_ended(conn)
        state.met |= await check_carts_end(conn, wired, state.run.clock, state.rng)
        await check_moments(conn, RUN_START, state.run.clock[0])


async def _reached(state: _World) -> set[str]:
    reached = set(state.met)
    async with await connect(TEST_URL) as conn:
        reached |= await catalog_reached(conn)
        reached |= await storefronts_reached(conn)
        reached |= await takings_reached(conn)
    reached |= run_reached(state.run)
    return reached & set(MILESTONES)


async def _one_run(seed: int) -> parallel_run.Ended:
    """The seed decides every step: the start, what each task picks, the turns and
    the ids."""
    rng = parallel_run.seeded(seed, "picks")
    actions: list[str] = list(
        rng.choices(ACTIONS, k=rng.randint(LEAST_ACTIONS, MOST_ACTIONS))
    )
    actions.extend(
        ["a shop changes its tax setting and its look"]
        * rng.randint(0, MOST_TAX_CHANGES)
    )
    rng.shuffle(actions)
    async with started(seed, people=True) as live:
        run = live.run
        wired = live.wired
        state = _World(
            run=run,
            shops=await register_app(
                TEST_URL, rng.choice(FLAVOURS), wired, run.clock, stream(run)
            ),
            network=wired.network,
            rng=rng,
            installed=set(SHOPS),
            untold=set(),
            faithful=set(SHOPS[:2]),
            calm=rng.randrange(2) == 0,
            new_products=0,
            install_asked={},
            opening=0,
            met=set(),
            carts=[],
            last_ones=[],
            leaving=False,
            static_tokens={},
            sessions={},
        )
        await _start(state)

        kept: dict[StorefrontSlug, StorefrontId] = {}
        seen = nothing_seen()

        async def every_moment(conn: Connection) -> None:
            await check_kept_slugs(conn, kept)
            await check_every_connection(conn)
            await check_catalog(conn)
            await check_forgotten(conn)
            await check_storefronts(conn)
            await check_takings(conn)
            await check_confirmations(conn, seen)

        async def drive() -> None:
            await _drive(state, actions)

        async def visit(picks: random.Random) -> None:
            await _visit(state, picks)

        await run_concurrently(run, wired.http, every_moment, drive, visit)
        await _check_drained(state, wired)
        return parallel_run.Ended(run.schedule["core"]["steps"], await _reached(state))


def test_shops_connect_and_are_synced_concurrently_and_end_as_they_are(
    migrated_test_database: str,
    hypothesis_profile: Profile,
) -> None:
    parallel_run.run_seeds(
        "shop-runs",
        MILESTONES,
        _one_run,
        examples=examples(hypothesis_profile, 15),
        reach_dir=reach.REACH_DIR,
    )


def test_a_shop_run_replays_the_same_steps_twice(migrated_test_database: str) -> None:
    assert_replays(_one_run)


def test_polling_shop_can_add_goods_after_the_first_comparison(
    migrated_test_database: str,
) -> None:
    asyncio.run(_one_run(387802))
