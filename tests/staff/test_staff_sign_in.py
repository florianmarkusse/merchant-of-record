"""Two-factor staff sign-in: 6-digit email code + sealed TOTP authenticator
(docs/design-sign-in.md §6)."""

import asyncio
import random
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from email_kit.address import EmailAddress
from postgresql_kit.connection import transaction
from postgresql_kit.rows import one_value

from mor.audit import Actor, ActorKind
from mor.config import Environment
from mor.db.connect import Connection, connect
from mor.ids import ActorId, MerchantId, PersonId, StaffSignInCodeId
from mor.public_ids import merchant_public_id
from mor.staff.access import (
    AccessRestored,
    AlreadyEnrolled,
    NotStaff,
    StaffEnrolled,
    StaffRevoked,
    enroll_staff,
    revoke_staff,
    staff_members,
)
from mor.staff.signing_in import (
    STAFF_CODE_LIFETIME,
    STAFF_SESSION_LIFETIME,
    answer_staff_code,
)
from mor.staff.totp import (
    PERIOD_SECONDS,
    code_at,
    issuer_for,
    matching_step,
    new_secret,
    provisioning_uri,
    step_of,
)
from tests.helpers import KEYS, Wired, count_rows, wire
from tests.people.support import SITE, give, new_seller, sign_in
from tests.races import second_waits


NOW = datetime(2026, 12, 30, 10, 0, 0, tzinfo=UTC)
STAFF_EMAIL = EmailAddress("alex@example.com")
CLI_ACTOR = Actor(ActorKind.STAFF, ActorId("cli"))


@dataclass(frozen=True, kw_only=True)
class StaffSite:
    url: str
    wired: Wired
    clock: list[datetime]
    rng: random.Random
    person_id: PersonId
    totp_secret: str
    seller_id: MerchantId


async def _post(
    wired: Wired,
    path: str,
    data: dict[str, str],
    cookie: str | None = None,
):
    headers = {"Origin": SITE}
    if cookie is not None:
        headers["Cookie"] = cookie
    wired.control.cookies.clear()
    answer = await wired.control.post(f"{SITE}{path}", data=data, headers=headers)
    wired.control.cookies.clear()
    return answer


async def _get(wired: Wired, path: str, cookie: str | None = None):
    wired.control.cookies.clear()
    headers = {} if cookie is None else {"Cookie": cookie}
    return await wired.control.get(f"{SITE}{path}", headers=headers)


def _newest_staff_code(wired: Wired) -> str:
    found = re.search(r"sign-in code is (\d{6})", wired.mailbox[-1].body)
    assert found is not None, wired.mailbox[-1].body
    return found.group(1)


async def _sign_in_staff(site: StaffSite) -> str:
    asked = await _post(site.wired, "/staff/sign-in", {"email": str(STAFF_EMAIL)})
    assert asked.status_code == 303
    code_path = asked.headers["location"]
    email_code = _newest_staff_code(site.wired)
    totp_code = code_at(site.totp_secret, step_of(site.clock[0]))
    done = await _post(site.wired, code_path, {"code": email_code, "totp": totp_code})
    assert done.status_code == 303
    token = done.cookies.get("staff")
    assert token is not None
    return token


async def _setup(url: str, rng: random.Random) -> StaffSite:
    clock = [NOW]
    wired = wire(url, lambda: clock[0], lambda: rng, staff_sign_in_required=True)
    seller_id = await new_seller(url, "Linen House", NOW, rng)
    async with await connect(url) as conn, transaction(conn):
        enrolled = await enroll_staff(conn, STAFF_EMAIL, KEYS, CLI_ACTOR, NOW, rng)
    assert isinstance(enrolled, StaffEnrolled)
    return StaffSite(
        url=url,
        wired=wired,
        clock=clock,
        rng=rng,
        person_id=enrolled.person_id,
        totp_secret=enrolled.secret_b32,
        seller_id=seller_id,
    )


def test_totp_window_replay_and_environment_issuers(rng: random.Random) -> None:
    secret = new_secret(rng)
    step = step_of(NOW)
    assert matching_step(secret, code_at(secret, step - 1), NOW, None) == step - 1
    assert matching_step(secret, code_at(secret, step), NOW, None) == step
    assert matching_step(secret, code_at(secret, step + 1), NOW, None) == step + 1
    assert matching_step(secret, code_at(secret, step - 2), NOW, None) is None
    assert matching_step(secret, code_at(secret, step + 2), NOW, None) is None
    # Replay of the same or an earlier step is refused; the next step works.
    assert matching_step(secret, code_at(secret, step), NOW, step) is None
    assert matching_step(secret, code_at(secret, step - 1), NOW, step) is None
    assert matching_step(secret, code_at(secret, step + 1), NOW, step) == step + 1
    # Distinct issuer per environment so sandbox and prod entries are clear.
    assert issuer_for(Environment.PROD) == "BorderTabby"
    assert issuer_for(Environment.TEST) == "BorderTabby Sandbox"
    assert issuer_for(Environment.DEV) == "BorderTabby Dev"
    uri = provisioning_uri(secret, STAFF_EMAIL, Environment.TEST)
    assert "BorderTabby%20Sandbox" in uri and "issuer=BorderTabby+Sandbox" in uri


def test_staff_sign_in_guards_staff_and_fake_panel_and_records_actor(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        site = await _setup(database_url, rng)
        async with site.wired.http, site.wired.control:
            # Unauthenticated GET redirects to /staff/sign-in; POST returns 403.
            blocked_staff = await _get(site.wired, "/staff/merchants")
            assert blocked_staff.status_code == 303
            assert blocked_staff.headers["location"] == "/staff/sign-in"

            blocked_fake = await _get(site.wired, "/_fake/")
            assert blocked_fake.status_code == 303
            assert blocked_fake.headers["location"] == "/staff/sign-in?next=%2F_fake%2F"

            blocked_post = await _post(
                site.wired,
                f"/staff/merchants/{merchant_public_id(site.seller_id)}/people",
                {"email": "merchant@example.com"},
            )
            assert blocked_post.status_code == 403

            blocked_fake_post = await _post(
                site.wired, "/_fake/sandbox/bank-book", {"bank_account_id": "x"}
            )
            assert blocked_fake_post.status_code == 403

            # Fake PSP buyer-facing script stays public without a staff session.
            psp_js = await _get(site.wired, "/_fake/psp/js/fields.js")
            assert psp_js.status_code == 200

            # Sign in with email code + TOTP.
            token = await _sign_in_staff(site)
            cookie = f"staff={token}"

            # Both /staff/ and /_fake/ open now.
            assert (
                await _get(site.wired, "/staff/merchants", cookie)
            ).status_code == 200
            assert (await _get(site.wired, "/_fake/", cookie)).status_code == 200

            # A staff write records the signed-in staff person's id as actor.
            given = await _post(
                site.wired,
                f"/staff/merchants/{merchant_public_id(site.seller_id)}/people",
                {"email": "merchant@example.com"},
                cookie=cookie,
            )
            assert given.status_code == 303
            async with await connect(database_url) as conn:
                recorded_actor = await one_value(
                    conn,
                    "SELECT actor_id FROM merchant_access"
                    " WHERE merchant_id = %(merchant)s ORDER BY number DESC LIMIT 1",
                    {"merchant": site.seller_id},
                    str,
                )
            assert recorded_actor == str(site.person_id)

            # A 1-factor merchant session cookie does NOT open /staff/.
            merchant_token = await sign_in(site.wired, "merchant@example.com")
            merchant_cookie = f"session={merchant_token}"
            denied = await _get(site.wired, "/staff/merchants", merchant_cookie)
            assert denied.status_code == 303
            assert denied.headers["location"] == "/staff/sign-in"

            # Signing out ends the staff session.
            out = await _post(site.wired, "/staff/sign-out", {}, cookie=cookie)
            assert out.status_code == 303
            after_out = await _get(site.wired, "/staff/merchants", cookie)
            assert after_out.status_code == 303

    asyncio.run(body())


def test_wrong_totp_replay_expiry_and_revocation_are_refused(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        site = await _setup(database_url, rng)
        async with site.wired.http, site.wired.control:
            # Unknown address gets identical redirect and no email.
            unknown = await _post(
                site.wired, "/staff/sign-in", {"email": "nobody@example.com"}
            )
            assert unknown.status_code == 303
            assert len(site.wired.mailbox) == 0

            # Known staff gets email code; wrong TOTP is refused and counted.
            asked = await _post(
                site.wired, "/staff/sign-in", {"email": str(STAFF_EMAIL)}
            )
            code_path = asked.headers["location"]
            email_code = _newest_staff_code(site.wired)
            bad_totp = (
                "000000"
                if code_at(site.totp_secret, step_of(NOW)) != "000000"
                else "000001"
            )
            for _ in range(3):
                refused = await _post(
                    site.wired, code_path, {"code": email_code, "totp": bad_totp}
                )
                assert refused.status_code == 422
            # After 3 wrong answers, even the right codes are refused.
            right_totp = code_at(site.totp_secret, step_of(NOW))
            locked_out = await _post(
                site.wired, code_path, {"code": email_code, "totp": right_totp}
            )
            assert locked_out.status_code == 422

            # Fresh code succeeds; replaying the same TOTP step fails.
            token = await _sign_in_staff(site)
            asked_again = await _post(
                site.wired, "/staff/sign-in", {"email": str(STAFF_EMAIL)}
            )
            email_code_2 = _newest_staff_code(site.wired)
            replayed = await _post(
                site.wired,
                asked_again.headers["location"],
                {"code": email_code_2, "totp": right_totp},
            )
            assert replayed.status_code == 422

            # Session expires at exact boundary (`now >= expires_at`).
            site.clock[0] = NOW + STAFF_SESSION_LIFETIME
            expired = await _get(site.wired, "/staff/merchants", f"staff={token}")
            assert expired.status_code == 303

            # Expired email code is refused at `now >= expires_at`.
            site.clock[0] = NOW + timedelta(seconds=PERIOD_SECONDS * 2)
            asked_3 = await _post(
                site.wired, "/staff/sign-in", {"email": str(STAFF_EMAIL)}
            )
            email_code_3 = _newest_staff_code(site.wired)
            site.clock[0] = site.clock[0] + STAFF_CODE_LIFETIME
            late_totp = code_at(site.totp_secret, step_of(site.clock[0]))
            late = await _post(
                site.wired,
                asked_3.headers["location"],
                {"code": email_code_3, "totp": late_totp},
            )
            assert late.status_code == 422

            # Revoking staff access ends active sessions immediately.
            site.clock[0] = site.clock[0] + timedelta(seconds=PERIOD_SECONDS * 2)
            token_2 = await _sign_in_staff(site)
            assert (
                await _get(site.wired, "/staff/merchants", f"staff={token_2}")
            ).status_code == 200
            async with await connect(database_url) as conn, transaction(conn):
                revoked = await revoke_staff(
                    conn, STAFF_EMAIL, CLI_ACTOR, site.clock[0]
                )
            assert isinstance(revoked, StaffRevoked)
            assert (
                await _get(site.wired, "/staff/merchants", f"staff={token_2}")
            ).status_code == 303
            assert (
                await count_rows(database_url, "SELECT count(*) FROM staff_session")
                == 0
            )

            # Re-enrolling restores access keeping existing TOTP unless --rotate-totp.
            async with await connect(database_url) as conn, transaction(conn):
                restored = await enroll_staff(
                    conn, STAFF_EMAIL, KEYS, CLI_ACTOR, site.clock[0], rng
                )
                already = await enroll_staff(
                    conn, STAFF_EMAIL, KEYS, CLI_ACTOR, site.clock[0], rng
                )
                rotated = await enroll_staff(
                    conn,
                    STAFF_EMAIL,
                    KEYS,
                    CLI_ACTOR,
                    site.clock[0],
                    rng,
                    rotate_totp=True,
                )
                listed = await staff_members(conn)
                missing = await revoke_staff(
                    conn, EmailAddress("other@example.com"), CLI_ACTOR, site.clock[0]
                )
            assert isinstance(restored, AccessRestored)
            assert isinstance(already, AlreadyEnrolled)
            assert isinstance(rotated, StaffEnrolled)
            assert rotated.secret_b32 != site.totp_secret
            assert len(listed) == 1 and listed[0].email == STAFF_EMAIL
            assert isinstance(missing, NotStaff)

    asyncio.run(body())


def test_two_simultaneous_answers_open_only_one_staff_session(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        site = await _setup(database_url, rng)
        async with site.wired.http, site.wired.control:
            asked = await _post(
                site.wired, "/staff/sign-in", {"email": str(STAFF_EMAIL)}
            )
            code_id = StaffSignInCodeId(
                uuid.UUID(asked.headers["location"].rsplit("/", 1)[-1])
            )
            email_code = _newest_staff_code(site.wired)
            totp_code = code_at(site.totp_secret, step_of(NOW))

            opened: list[bool] = []

            async def answer(conn: Connection) -> None:
                token = await answer_staff_code(
                    conn, KEYS, code_id, email_code, totp_code, NOW, rng
                )
                opened.append(token is not None)

            await second_waits(database_url, answer, answer)
            assert opened == [True, False]
            assert (
                await count_rows(database_url, "SELECT count(*) FROM staff_session")
                == 1
            )

    asyncio.run(body())


def test_give_helper_still_works_when_staff_sign_in_is_off(
    database_url: str, rng: random.Random
) -> None:
    async def body() -> None:
        clock = [NOW]
        wired = wire(database_url, lambda: clock[0], lambda: rng)
        async with wired.http, wired.control:
            seller_id = await new_seller(database_url, "Linen House", NOW, rng)
            await give(wired, seller_id, "linh@example.com")
            assert (
                await count_rows(database_url, "SELECT count(*) FROM merchant_access")
                == 1
            )

    asyncio.run(body())
