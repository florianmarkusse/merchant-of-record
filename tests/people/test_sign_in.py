"""A merchant signs in to us with a code by email (docs/design-sign-in.md)."""

import asyncio
import random
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx2
import postgresql_kit.connection
from postgresql_kit.rows import all_values

from mor.config import Environment
from mor.db.connect import Connection, connect
from mor.emails import into_mailbox
from mor.ids import MerchantId, SignInCodeId
from mor.people.signing_in import (
    CODE_LIFETIME,
    MOST_CODES,
    SESSION_LIFETIME,
    answer_code,
)
from mor.public_ids import merchant_public_id
from mor.web.main import make_app
from tests.helpers import NO_HTTP, Wired, count_rows, settings_at, wire
from tests.people.support import (
    SITE,
    answer_with,
    ask,
    give,
    home,
    new_seller,
    newest_code,
    post,
    sign_in,
)
from tests.races import second_waits


NOW = datetime(2026, 12, 30, 9, 0, tzinfo=UTC)
LINH = "linh@example.com"


@dataclass(frozen=True, kw_only=True)
class Site:
    url: str
    wired: Wired
    clock: list[datetime]
    rng: random.Random
    seller_id: MerchantId


def run_site(
    url: str, rng: random.Random, body: Callable[[Site], Awaitable[None]]
) -> None:
    """With one merchant, whose pages Linh has."""

    async def run() -> None:
        clock = [NOW]
        wired = wire(url, lambda: clock[0], lambda: rng)
        async with wired.http, wired.control:
            seller_id = await new_seller(url, "Linen House", NOW, rng)
            await give(wired, seller_id, LINH)
            await body(
                Site(url=url, wired=wired, clock=clock, rng=rng, seller_id=seller_id)
            )

    asyncio.run(run())


def wrong(code: str) -> str:
    return "000000" if code != "000000" else "000001"


def test_a_code_by_email_leads_to_the_merchants_of_the_person(
    database_url: str, rng: random.Random
) -> None:
    async def body(site: Site) -> None:
        assert (await home(site.wired, None)).headers["location"] == "/sign-in"
        token = await sign_in(site.wired, " Linh@Example.com ")
        shown = await home(site.wired, token)
        assert shown.status_code == 200
        assert "Linen House" in shown.text and LINH in shown.text
        assert site.wired.mailbox[-1].to == LINH

    run_site(database_url, rng, body)


def test_an_unknown_address_gets_the_same_answers_and_no_email(
    database_url: str, rng: random.Random
) -> None:
    async def body(site: Site) -> None:
        known = await ask(site.wired, LINH)
        code = newest_code(site.wired)
        unknown = await ask(site.wired, "nobody@example.com")
        assert len(site.wired.mailbox) == 1
        pages: list[str] = []
        for path in (known, unknown):
            page = await site.wired.control.get(f"{SITE}{path}")
            refused = await post(site.wired, path, {"code": wrong(code)})
            assert (page.status_code, refused.status_code) == (200, 422)
            pages.append((page.text + refused.text).replace(path, "…"))
        assert pages[0] == pages[1]

    run_site(database_url, rng, body)


def test_a_code_works_once_and_only_on_the_page_it_was_asked_on(
    database_url: str, rng: random.Random
) -> None:
    async def body(site: Site) -> None:
        first = await ask(site.wired, LINH)
        first_code = newest_code(site.wired)
        second = await ask(site.wired, LINH)
        assert newest_code(site.wired) != first_code
        assert await answer_with(site.wired, second, first_code) is None
        assert await answer_with(site.wired, first, first_code) is not None
        assert await answer_with(site.wired, first, first_code) is None

    run_site(database_url, rng, body)


def test_a_code_ends_with_the_third_wrong_answer(
    database_url: str, rng: random.Random
) -> None:
    async def body(site: Site) -> None:
        for wrong_answers, works in ((2, True), (3, False)):
            page = await ask(site.wired, LINH)
            code = newest_code(site.wired)
            for _ in range(wrong_answers):
                assert await answer_with(site.wired, page, wrong(code)) is None
            assert (await answer_with(site.wired, page, code) is not None) == works

    run_site(database_url, rng, body)


def test_a_code_ends_after_ten_minutes(database_url: str, rng: random.Random) -> None:
    async def body(site: Site) -> None:
        moment = timedelta(microseconds=1)
        for later, works in ((CODE_LIFETIME - moment, True), (CODE_LIFETIME, False)):
            page = await ask(site.wired, LINH)
            site.clock[0] += later
            token = await answer_with(site.wired, page, newest_code(site.wired))
            assert (token is not None) == works

    run_site(database_url, rng, body)


def test_no_more_codes_a_day_than_the_limit(
    database_url: str, rng: random.Random
) -> None:
    async def body(site: Site) -> None:
        for _ in range(MOST_CODES + 3):
            await ask(site.wired, LINH)
        assert len(site.wired.mailbox) == MOST_CODES
        site.clock[0] += timedelta(days=1)
        await sign_in(site.wired, LINH)
        assert len(site.wired.mailbox) == MOST_CODES + 1

    run_site(database_url, rng, body)


def test_who_loses_access_is_out_at_once_and_gets_no_code(
    database_url: str, rng: random.Random
) -> None:
    async def body(site: Site) -> None:
        token = await sign_in(site.wired, LINH)
        async with await connect(site.url) as conn:
            people = await all_values(
                conn, "SELECT id::text FROM person ORDER BY id", {}, str
            )
        end = f"/staff/merchants/{merchant_public_id(site.seller_id)}/people/end"
        given = f"/staff/merchants/{merchant_public_id(site.seller_id)}"
        page = await site.wired.control.get(f"{SITE}{given}")
        assert "30-Dec-2026 09:00 UTC" in page.text
        for note in ("access+ended", "no+access+any+more"):
            ended = await post(site.wired, end, {"person": people[0]})
            assert note in ended.headers["location"]
        shown = await home(site.wired, token)
        assert "Linen House" not in shown.text
        assert "pages any more. Ask the merchant" in shown.text
        sent = len(site.wired.mailbox)
        await ask(site.wired, LINH)
        assert len(site.wired.mailbox) == sent
        await give(site.wired, site.seller_id, LINH)
        assert "Linen House" in (await home(site.wired, token)).text

    run_site(database_url, rng, body)


def test_a_session_ends_after_its_days_or_as_the_person_signs_out(
    database_url: str, rng: random.Random
) -> None:
    async def body(site: Site) -> None:
        one, other = await sign_in(site.wired, LINH), await sign_in(site.wired, LINH)
        left = await post(site.wired, "/sign-out", {}, one)
        assert left.headers["location"] == "/sign-in"
        assert 'session="";' in left.headers["set-cookie"]
        assert (await home(site.wired, one)).status_code == 303
        site.clock[0] += SESSION_LIFETIME - timedelta(microseconds=1)
        assert (await home(site.wired, other)).status_code == 200
        site.clock[0] += timedelta(microseconds=1)
        assert (await home(site.wired, other)).status_code == 303

    run_site(database_url, rng, body)


def test_the_database_holds_no_token_that_opens_anything(
    database_url: str, rng: random.Random
) -> None:
    async def body(site: Site) -> None:
        token = await sign_in(site.wired, LINH)
        async with await connect(site.url) as conn:
            stored = await all_values(
                conn,
                "SELECT encode(token_sha256, 'hex') AS digest FROM sign_in_session"
                " ORDER BY token_sha256",
                {},
                str,
            )
        assert len(stored) == 1 and stored[0] != token
        assert (await home(site.wired, stored[0])).status_code == 303

    run_site(database_url, rng, body)


def test_forms_from_another_site_are_refused(
    database_url: str, rng: random.Random
) -> None:
    async def body(site: Site) -> None:
        token = await sign_in(site.wired, LINH)
        page = await ask(site.wired, LINH)
        staff = f"/staff/merchants/{merchant_public_id(site.seller_id)}/people"
        for path in ("/sign-in", page, "/sign-out", staff, f"{staff}/end"):
            answer = await site.wired.control.post(
                f"{SITE}{path}",
                data={},
                headers={"origin": "http://evil.example", "cookie": f"session={token}"},
            )
            assert answer.status_code == 403, path
        assert (await home(site.wired, token)).status_code == 200

    run_site(database_url, rng, body)


def test_what_is_no_address_is_refused_and_kept(
    database_url: str, rng: random.Random
) -> None:
    async def body(site: Site) -> None:
        for typed in ("linh@example.com, other@example.com", "linh"):
            answer = await post(site.wired, "/sign-in", {"email": typed})
            assert answer.status_code == 422 and f'value="{typed}"' in answer.text
            staff = f"/staff/merchants/{merchant_public_id(site.seller_id)}/people"
            answer = await post(site.wired, staff, {"email": typed})
            assert answer.status_code == 422
        assert not site.wired.mailbox

    run_site(database_url, rng, body)


def test_two_right_answers_at_once_open_one_session(
    database_url: str, rng: random.Random
) -> None:
    async def body(site: Site) -> None:
        page = await ask(site.wired, LINH)
        code = newest_code(site.wired)
        code_id = SignInCodeId(uuid.UUID(page.rpartition("/")[2]))
        opened: list[bool] = []

        async def answer(conn: Connection) -> None:
            token = await answer_code(conn, code_id, code, NOW, site.rng)
            opened.append(token is not None)

        await second_waits(site.url, answer, answer)
        assert opened == [True, False]
        sessions = "SELECT count(*) FROM sign_in_session"
        assert await count_rows(site.url, sessions) == 1

    run_site(database_url, rng, body)


def test_prods_cookie_is_for_https_and_our_host_alone(
    database_url: str, rng: random.Random
) -> None:
    async def body(site: Site) -> None:
        page = await ask(site.wired, LINH)
        prod = make_app(
            settings_at(site.url, Environment.PROD),
            None,
            lambda: NOW,
            lambda: rng,
            postgresql_kit.connection.connect,
            NO_HTTP,
            into_mailbox([]),
        )
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=prod)
        ) as client:
            answer = await client.post(
                f"{SITE}{page}",
                data={"code": newest_code(site.wired)},
                headers={"origin": SITE},
            )
        cookie = answer.headers["set-cookie"]
        assert cookie.startswith("__Host-session=")
        for part in ("; Secure", "; HttpOnly", "; Path=/", "; SameSite=lax"):
            assert part in cookie
        assert "domain" not in cookie.lower()

    run_site(database_url, rng, body)
