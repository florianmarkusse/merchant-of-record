"""Connecting a shop (docs/design-storefront.md §9), through our app and the fake
platform in every way it gives tokens: opening, renewing, uninstalling."""

import asyncio
import random
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
from messaging_kit.outcome import NoCall, Stale
from messaging_kit.postgresql_sql import lock_name
from postgresql_kit.rows import one_value

from mor.db.connect import Connection, connect
from mor.dev_vendors.shop import Flavour
from mor.ids import ShopConnectionId, new_uuid7
from mor.messaging.delivery import Candidate
from mor.messaging.facts import AggregateType, ShopAccessDueV1
from mor.messaging.routing import ConsumerName
from mor.public_ids import merchant_public_id
from mor.shops.records import ConnectionState
from mor.shops.renewing import Renewal, prepare_renew
from mor.shops.store import (
    Linked,
    ShopHasMerchant,
    connection_lock,
    end_access,
    lock_connection,
    renewed_at,
)
from tests.flow.payment_checks import handled_locally, meet_again
from tests.helpers import KEYS, Wired, count_rows, empty_tables, wire
from tests.races import (
    Race,
    new_race,
    run_race,
    second_stops_at,
    second_waits,
    turns_from,
    waited_at_a_lock,
    work_until_idle,
)
from tests.shops.support import (
    EMBEDDED_FLAVOURS,
    NOW,
    SHOP,
    SHOP_NAME,
    STAFF,
    Shops,
    ask_redaction,
    fault,
    install,
    link,
    new_merchant,
    open_app,
    open_with,
    release_webhooks,
    sellers,
    session_token,
    states,
    the_connection,
    token_works,
    uninstall,
    with_shops,
    work,
    work_after,
)


CONNECTED = ConnectionState.CONNECTED
NEEDS_RECONNECT = ConnectionState.NEEDS_RECONNECT
UNINSTALLED = ConnectionState.UNINSTALLED
# The fake's tokens last an hour, so the next is due ten minutes before.
UNTIL_DUE = timedelta(minutes=50)
# Longer than the first few waits of a delivery tried again.
RETRY = timedelta(minutes=1)

every_flavour = pytest.mark.parametrize("flavour", EMBEDDED_FLAVOURS)


@every_flavour
def test_a_shop_that_opens_our_app_becomes_a_new_merchant_awaiting_kyb(
    database_url: str, flavour: Flavour, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await install(shops)
        opened = await open_app(shops)
        assert opened.status_code == 200, opened.text
        [seller] = await sellers(shops)
        assert opened.json() == {"merchant": merchant_public_id(seller.id)}
        assert (seller.legal_name, seller.display_name) == (SHOP_NAME, SHOP_NAME)
        assert (seller.country, seller.kyb_state) == ("VN", "pending")
        assert seller.actor_kind == "merchant_shop"
        assert seller.actor_id == f"{SHOP}/person-1"
        connection = await the_connection(shops)
        assert connection.state == CONNECTED
        assert connection.merchant_id == seller.id
        assert await token_works(shops, connection)

    asyncio.run(with_shops(database_url, flavour, body, rng))


@every_flavour
def test_tokens_and_keys_are_stored_encrypted(
    database_url: str, flavour: Flavour, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await install(shops)
        await open_app(shops)
        connection = await the_connection(shops)
        assert connection.access is not None
        assert shops.app.client_secret is not None
        plain = [connection.access.token, shops.app.client_secret]
        if connection.access.refresh_token is not None:
            plain.append(connection.access.refresh_token)
        async with await connect(shops.url) as conn:
            for secret in plain:
                in_the_open = await one_value(
                    conn,
                    """
                    SELECT count(*) FROM shop_connection c JOIN shop_app a
                      ON a.id = c.app_id
                    WHERE position(%(secret)s::bytea IN c.access_token) > 0
                       OR position(%(secret)s::bytea IN
                            coalesce(c.refresh_token, ''::bytea)) > 0
                       OR position(%(secret)s::bytea IN a.client_secret) > 0
                    """,
                    {"secret": secret.encode()},
                    int,
                )
                assert in_the_open == 0
        assert connection.access.token not in repr(connection)

    asyncio.run(with_shops(database_url, flavour, body, rng))


def test_a_shop_staff_linked_opens_as_that_merchant_and_the_newest_link_holds(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        wrong = await new_merchant(shops)
        right = await new_merchant(shops)
        assert await link(shops, wrong) == Linked()
        assert await link(shops, right) == Linked()
        await install(shops)
        opened = await open_app(shops)
        assert opened.json() == {"merchant": merchant_public_id(right)}
        assert len(await sellers(shops)) == 2

    asyncio.run(with_shops(database_url, "signed", body, rng))


def test_a_connected_shop_cannot_be_linked_to_another_merchant(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await install(shops)
        await open_app(shops)
        [owner] = await sellers(shops)
        refused = await link(shops, await new_merchant(shops))
        assert refused == ShopHasMerchant(owner.id)

    asyncio.run(with_shops(database_url, "signed", body, rng))


@every_flavour
def test_opening_again_keeps_the_merchant_and_takes_a_new_token(
    database_url: str, flavour: Flavour, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await install(shops)
        first = await open_app(shops)
        again = await open_app(shops)
        assert again.json() == first.json()
        assert len(await sellers(shops)) == 1
        connection = await the_connection(shops)
        assert connection.access_number == 2
        assert await token_works(shops, connection)
        assert await states(shops) == [CONNECTED]

    asyncio.run(with_shops(database_url, flavour, body, rng))


@every_flavour
def test_a_session_that_is_not_the_platforms_opens_nothing(
    database_url: str, flavour: Flavour, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await install(shops)
        good = await session_token(shops)
        header, claims, signature = good.split(".")
        forged = f"{header}.{claims}.{signature[::-1]}"
        assert (await open_with(shops, forged)).status_code == 401
        assert (await open_with(shops, "")).status_code == 401
        shops.clock[0] += timedelta(minutes=2)
        assert (await open_with(shops, good)).status_code == 401
        missing = await shops.wired.control.post(
            f"http://mor/shops/{shops.app.id}/open"
        )
        assert missing.status_code == 401
        unknown = await shops.wired.control.post(
            f"http://mor/shops/{new_uuid7(NOW, shops.rng)}/open",
            headers={"authorization": f"Bearer {good}"},
        )
        assert unknown.status_code == 404
        assert await sellers(shops) == []

    asyncio.run(with_shops(database_url, flavour, body, rng))


@every_flavour
def test_a_shop_that_removed_our_app_meanwhile_is_not_connected(
    database_url: str, flavour: Flavour, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await install(shops)
        token = await session_token(shops)
        await uninstall(shops, "held")
        refused = await open_with(shops, token)
        assert (refused.status_code, refused.json()) == (
            409,
            {"error": "not_installed"},
        )
        assert await sellers(shops) == []

    asyncio.run(with_shops(database_url, flavour, body, rng))


@every_flavour
@pytest.mark.parametrize("operation", ["token", "shop"])
@pytest.mark.parametrize("kind", ["fail_500", "timeout_after_work"])
def test_no_answer_at_the_first_opening_leaves_nothing_and_the_next_one_works(
    database_url: str, flavour: Flavour, operation: str, kind: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await install(shops)
        await fault(shops, operation, kind)
        assert (await open_app(shops)).status_code == 503
        assert await sellers(shops) == []
        assert (await open_app(shops)).status_code == 200
        assert len(await sellers(shops)) == 1

    asyncio.run(with_shops(database_url, flavour, body, rng))


@every_flavour
def test_a_connected_shop_opens_while_the_platform_gives_no_answer(
    database_url: str, flavour: Flavour, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await install(shops)
        first = await open_app(shops)
        await fault(shops, "token", "fail_500")
        again = await open_app(shops)
        assert (again.status_code, again.json()) == (200, first.json())
        assert await token_works(shops, await the_connection(shops))

    asyncio.run(with_shops(database_url, flavour, body, rng))


@every_flavour
def test_a_token_is_renewed_before_it_ends_time_after_time(
    database_url: str, flavour: Flavour, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await install(shops)
        await open_app(shops)
        await work(shops)
        assert (await the_connection(shops)).access_number == 1
        for number in (2, 3, 4):
            await work_after(shops, UNTIL_DUE)
            connection = await the_connection(shops)
            assert (connection.state, connection.access_number) == (CONNECTED, number)
            assert await token_works(shops, connection)
        assert await states(shops) == [CONNECTED]

    asyncio.run(with_shops(database_url, flavour, body, rng))


@every_flavour
def test_a_renewal_of_a_token_no_longer_in_force_asks_nothing(
    database_url: str, flavour: Flavour, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await install(shops)
        await open_app(shops)
        shops.clock[0] += timedelta(minutes=1)
        await open_app(shops)
        # Only the first token's renewal is due, and the second is in force.
        await work_after(shops, UNTIL_DUE - timedelta(minutes=1))
        assert (await the_connection(shops)).access_number == 2
        await work_after(shops, timedelta(minutes=1))
        assert (await the_connection(shops)).access_number == 3

    asyncio.run(with_shops(database_url, flavour, body, rng))


def test_a_token_that_lasts_shortly_is_renewed_halfway() -> None:
    assert renewed_at(NOW, timedelta(hours=1)) == NOW + UNTIL_DUE
    assert renewed_at(NOW, timedelta(minutes=8)) == NOW + timedelta(minutes=4)


@pytest.mark.parametrize("flavour", ["signed", "rotating"])
def test_a_lost_answer_to_a_renewal_costs_nothing_where_the_platform_allows(
    database_url: str, flavour: Flavour, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await install(shops)
        await open_app(shops)
        await work(shops)
        await fault(shops, "token", "timeout_after_work")
        await work_after(shops, UNTIL_DUE)
        assert (await the_connection(shops)).access_number == 1
        await work_after(shops, RETRY)
        connection = await the_connection(shops)
        assert (connection.state, connection.access_number) == (CONNECTED, 2)
        assert await token_works(shops, connection)
        # What it holds now is good for the next one too.
        await work_after(shops, UNTIL_DUE)
        assert (await the_connection(shops)).access_number == 3

    asyncio.run(with_shops(database_url, flavour, body, rng))


def test_a_refresh_token_lost_at_its_only_use_asks_the_merchant_to_open_the_app(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        await install(shops)
        await open_app(shops)
        await work(shops)
        await fault(shops, "token", "timeout_after_work")
        await work_after(shops, UNTIL_DUE)
        await work_after(shops, RETRY)
        connection = await the_connection(shops)
        assert (connection.state, connection.access) == (NEEDS_RECONNECT, None)
        assert (await open_app(shops)).status_code == 200
        await work(shops)
        connection = await the_connection(shops)
        assert connection.state == CONNECTED
        assert await token_works(shops, connection)
        assert await states(shops) == [CONNECTED, NEEDS_RECONNECT, CONNECTED]

    asyncio.run(with_shops(database_url, "strict", body, rng))


@every_flavour
def test_a_shop_that_says_it_removed_our_app_is_asked_and_then_uninstalled(
    database_url: str, flavour: Flavour, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await install(shops)
        await open_app(shops)
        await work(shops)
        await uninstall(shops)
        await work(shops)
        connection = await the_connection(shops)
        assert (connection.state, connection.access) == (UNINSTALLED, None)
        # Its renewal, still scheduled, finds nothing to do.
        await work_after(shops, UNTIL_DUE)
        assert await states(shops) == [CONNECTED, UNINSTALLED]
        # Installed again, it is the same merchant's.
        await install(shops)
        assert (await open_app(shops)).status_code == 200
        assert len(await sellers(shops)) == 1
        assert await states(shops) == [CONNECTED, UNINSTALLED, CONNECTED]

    asyncio.run(with_shops(database_url, flavour, body, rng))


@every_flavour
def test_a_lost_uninstalled_webhook_shows_at_the_next_renewal(
    database_url: str, flavour: Flavour, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await install(shops)
        await open_app(shops)
        await work(shops)
        await uninstall(shops, "held")
        await work_after(shops, UNTIL_DUE)
        assert await states(shops) == [CONNECTED, NEEDS_RECONNECT]
        # The webhook comes after all: now it is known which.
        assert await release_webhooks(shops) == 1
        await work(shops)
        assert await states(shops) == [CONNECTED, NEEDS_RECONNECT, UNINSTALLED]

    asyncio.run(with_shops(database_url, flavour, body, rng))


@every_flavour
def test_an_uninstalled_webhook_that_comes_late_disconnects_nobody(
    database_url: str, flavour: Flavour, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await install(shops)
        await open_app(shops)
        await work(shops)
        await uninstall(shops, "held")
        await install(shops)
        await open_app(shops)
        assert await release_webhooks(shops) == 1
        await work(shops)
        connection = await the_connection(shops)
        assert connection.state == CONNECTED
        assert await token_works(shops, connection)
        assert await states(shops) == [CONNECTED]

    asyncio.run(with_shops(database_url, flavour, body, rng))


@every_flavour
def test_a_webhook_of_a_shop_not_connected_yet_is_kept_and_matched_once_it_is(
    database_url: str, flavour: Flavour, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await install(shops)
        token = await session_token(shops)
        await uninstall(shops)
        await work(shops)
        kept = "SELECT count(*) FROM shop_notice_unmatched"
        assert await count_rows(shops.url, kept) == 1
        assert (await open_with(shops, token)).status_code == 409
        await install(shops)
        assert (await open_app(shops)).status_code == 200
        await work(shops)
        # The kept notice made us ask, and the shop still has our app.
        connection = await the_connection(shops)
        assert (connection.state, connection.access_number) == (CONNECTED, 2)

    asyncio.run(with_shops(database_url, flavour, body, rng))


def test_a_webhook_sent_twice_is_stored_once_and_a_badly_signed_one_never(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(shops: Shops) -> None:
        stored = "SELECT count(*) FROM shop_inbox"
        await install(shops)
        await uninstall(shops, "bad_signature")
        assert await count_rows(shops.url, stored) == 0
        assert await release_webhooks(shops) == 1
        assert await count_rows(shops.url, stored) == 1
        await install(shops)
        # The same bytes as before, and another delivery id: it counts.
        await uninstall(shops, "twice")
        assert await count_rows(shops.url, stored) == 2

    asyncio.run(with_shops(database_url, "signed", body, rng))


def test_the_connections_lock_is_the_one_the_worker_takes(rng: random.Random) -> None:
    """Opening the app and renewing keep each other out by one name."""
    connection_id = new_uuid7(NOW, rng)
    candidate = Candidate(
        message_id=new_uuid7(NOW, rng),
        consumer=ConsumerName.SHOP_ACCESS_RENEW,
        aggregate_type=AggregateType.SHOP_CONNECTION,
        aggregate_id=connection_id,
    )
    assert connection_lock(ShopConnectionId(connection_id)) == lock_name(candidate)


def test_an_opening_reaches_the_platform_by_our_own_client(
    database_url: str, rng: random.Random
) -> None:
    """And not by the one the fakes send their webhooks with."""

    async def body(shops: Shops) -> None:
        await install(shops)
        shops.wired.network.refuse_next = 1
        refused = await open_app(shops)
        assert (refused.status_code, refused.json()) == (503, {"error": "no_answer"})
        assert shops.wired.network.refuse_next == 0

    asyncio.run(with_shops(database_url, "signed", body, rng))


def test_an_unmatched_notice_decoded_again_is_kept_once(
    database_url: str, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await install(shops)
        await uninstall(shops)
        await work(shops)
        async with await connect(shops.url) as conn:
            handled = await handled_locally(conn)
        for delivery in handled:
            if delivery.consumer == ConsumerName.SHOP_INBOX_DECODE:
                await meet_again(delivery, shops.clock[0], shops.rng)
        await work(shops)
        kept = "SELECT count(*) FROM shop_notice_unmatched"
        assert await count_rows(shops.url, kept) == 1
        told = (
            "SELECT count(*) FROM outbox WHERE message_type = 'shop_notice_unmatched'"
        )
        assert await count_rows(shops.url, told) == 1

    asyncio.run(with_shops(database_url, "signed", body, rng))


# --- two at once ----------------------------------------------------------------------


@asynccontextmanager
async def _racing(shops: Shops, race: Race) -> AsyncGenerator[Wired]:
    """Our app and the platform, on the race's connections."""
    racing = wire(
        shops.url,
        lambda: shops.clock[0],
        lambda: shops.rng,
        open_connection=race.open_connection,
        open_at_fakes=race.open_at_fakes,
    )
    async with racing.http, racing.control:
        yield racing


async def _opening(shops: Shops, racing: Wired, token: str) -> None:
    answer = await racing.control.post(
        f"http://mor/shops/{shops.app.id}/open",
        headers={"authorization": f"Bearer {token}"},
    )
    assert answer.status_code == 200, answer.text


async def _renewing(shops: Shops, racing: Wired, race: Race) -> None:
    async with await connect(shops.url, open_connection=race.open_connection) as worker:
        await work_until_idle(worker, racing.http, shops.clock[0], shops.rng, [])


async def _race_opening_and_renewing(shops: Shops, rng: random.Random) -> bool:
    """True if one waited for the other."""
    shops.clock[0] += UNTIL_DUE
    before = await the_connection(shops)
    token = await session_token(shops)
    race = new_race(turns_from(rng))
    async with _racing(shops, race) as racing:
        await run_race(
            shops.url,
            race,
            [_opening(shops, racing, token), _renewing(shops, racing, race)],
        )
    await work(shops)
    after = await the_connection(shops)
    assert after.state == CONNECTED
    assert after.access_number - before.access_number in (1, 2)
    assert await token_works(shops, after)
    return waited_at_a_lock(race)


@every_flavour
def test_opening_and_renewing_at_once_leave_the_newest_token(
    database_url: str, flavour: Flavour, rng: random.Random
) -> None:
    """Whoever asks last is written last: an older answer stored over a newer one
    would leave a refresh token the platform has ended."""

    async def body(shops: Shops) -> None:
        await install(shops)
        await open_app(shops)
        await work(shops)
        waited = 0
        for _ in range(12):
            waited += await _race_opening_and_renewing(shops, rng)
        assert waited > 0, "the two never met"
        assert await states(shops) == [CONNECTED]

    asyncio.run(with_shops(database_url, flavour, body, rng))


@every_flavour
def test_two_first_openings_at_once_make_one_merchant(
    database_url: str, flavour: Flavour, rng: random.Random
) -> None:
    async def body(shops: Shops) -> None:
        await install(shops)
        tokens = [await session_token(shops), await session_token(shops)]
        race = new_race(turns_from(rng))
        async with _racing(shops, race) as racing:
            await run_race(
                shops.url,
                race,
                [
                    _opening(shops, racing, tokens[0]),
                    _opening(shops, racing, tokens[1]),
                ],
            )
        assert waited_at_a_lock(race)
        assert len(await sellers(shops)) == 1
        connection = await the_connection(shops)
        assert connection.access_number == 2
        assert await token_works(shops, connection)

    asyncio.run(with_shops(database_url, flavour, body, rng))


async def _notified(shops: Shops, racing: Wired, race: Race) -> None:
    """The held webhook arrives, and a worker reads it."""
    answer = await racing.control.post(f"{shops.app.base_url}/webhooks/release")
    assert answer.json() == {"delivered": 1}
    await _renewing(shops, racing, race)


async def _uninstalled_beside_a_first_opening(shops: Shops, rng: random.Random) -> None:
    """The notice of an install before this one, read while the shop connects."""
    await install(shops)
    await uninstall(shops, "held")
    await install(shops)
    token = await session_token(shops)
    race = new_race(turns_from(rng))
    async with _racing(shops, race) as racing:
        await run_race(
            shops.url,
            race,
            [
                _opening(shops, racing, token),
                _notified(shops, racing, race),
            ],
        )
    await work(shops)


def test_a_notice_read_while_its_shop_connects_is_never_left_unmatched(
    database_url: str, rng: random.Random
) -> None:
    """Each commits with the fact that runs the match, so the shop is always asked."""
    for _ in range(12):
        asyncio.run(empty_tables(database_url))

        async def body(shops: Shops) -> None:
            await _uninstalled_beside_a_first_opening(shops, rng)
            connection = await the_connection(shops)
            assert connection.state == CONNECTED
            assert connection.access_number >= 2, "nobody asked the shop"

        asyncio.run(with_shops(database_url, "signed", body, rng))


async def _opening_or_not(shops: Shops, racing: Wired, token: str) -> None:
    """503: the shop asked for its deletion while we asked for a token."""
    answer = await racing.control.post(
        f"http://mor/shops/{shops.app.id}/open",
        headers={"authorization": f"Bearer {token}"},
    )
    assert answer.status_code in (200, 503), answer.text


@pytest.mark.parametrize("stop", range(30))
def test_a_redaction_read_while_its_shop_connects_never_waits_for_a_later_uninstall(
    database_url: str, stop: int, rng: random.Random
) -> None:
    """The shop has our app again. Left open, it would delete the shop's data the next
    time our app is removed, though nobody asked for it then."""

    async def body(shops: Shops) -> None:
        await install(shops)
        # Lost: matched to the connection, it would have the shop asked once more.
        await uninstall(shops, "bad_signature")
        await ask_redaction(shops)
        await install(shops)
        token = await session_token(shops)
        race = new_race(second_stops_at(stop))
        async with _racing(shops, race) as racing:
            await run_race(
                shops.url,
                race,
                [
                    _opening_or_not(shops, racing, token),
                    _renewing(shops, racing, race),
                ],
            )
        await work(shops)
        left = "SELECT count(*) FROM shop_redaction WHERE ended IS NULL"
        assert await count_rows(shops.url, left) == 0

    asyncio.run(with_shops(database_url, "signed", body, rng))


@pytest.mark.parametrize("flavour", ["rotating", "strict"])
def test_a_session_that_expires_before_token_exchange_asks_for_a_new_one(
    database_url: str, flavour: Flavour, rng: random.Random
) -> None:
    """When our check passes (leeway or waiting on a lock) and the platform then
    refuses the expired ID token, we answer 401 with its retry header, not 409."""

    async def body(shops: Shops) -> None:
        await install(shops)
        token = await session_token(shops)
        # First read: `open_app` (`read_session` passes). Second read: the platform's
        # `/token`, after the session's minute has passed.
        times = iter([shops.clock[0], shops.clock[0] + timedelta(minutes=2)])
        late = shops.clock[0] + timedelta(minutes=2)
        wired = wire(
            shops.url,
            lambda: next(times, late),
            lambda: shops.rng,
        )
        async with wired.http, wired.control:
            answer = await wired.control.post(
                f"http://mor/shops/{shops.app.id}/open",
                headers={"authorization": f"Bearer {token}"},
            )
        assert (answer.status_code, answer.json()) == (
            401,
            {"error": "session_refused"},
        )
        assert answer.headers.get("shop-retry-session") == "1"

    asyncio.run(with_shops(database_url, flavour, body, rng))


def test_a_renewal_waits_for_the_shops_leaving_and_asks_nothing(
    database_url: str, rng: random.Random
) -> None:
    """Pinned: the connection's state is read under its lock."""

    async def body(shops: Shops) -> None:
        await install(shops)
        await open_app(shops)
        held = await the_connection(shops)
        due = ShopAccessDueV1(
            shop_connection_id=held.id, access_number=held.access_number
        )
        now = shops.clock[0]
        prepared: list[object] = []

        async def leaves(conn: Connection) -> None:
            connection = await lock_connection(conn, KEYS, held.id)
            await end_access(
                conn, connection, ConnectionState.UNINSTALLED, STAFF, now, shops.rng
            )

        async def renews(conn: Connection) -> None:
            prepared.append(
                await prepare_renew(conn, Renewal(due, KEYS), now, shops.rng)
            )

        await second_waits(shops.url, leaves, renews)
        assert prepared == [NoCall(Stale())]

    asyncio.run(with_shops(database_url, "signed", body, rng))
