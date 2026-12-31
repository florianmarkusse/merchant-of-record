"""Signing in as a Hypothesis state machine against mor_test (docs/design-sign-in.md):
people given and losing merchants' pages, by staff and by each other, codes asked for
and answered rightly, wrongly and late, sessions left and outlived. The model says who
may see what, from the times it was told; after every action each session ever opened
is tried."""

import asyncio
import hashlib
import random
import uuid
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx2
from fuzz_check import replay
from fuzz_check.login_sessions import SessionTimes, assert_session_stored
from hypothesis import settings, strategies
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
)
from postgresql_kit.rows import fetch_one, maybe_value, one_value

from mor.db.connect import Connection, connect
from mor.ids import MerchantId
from mor.people.signing_in import (
    CODE_LIFETIME,
    CODES_COUNTED_FOR,
    MOST_CODES,
    MOST_WRONG_ANSWERS,
    SESSION_LIFETIME,
)
from mor.public_ids import merchant_public_id
from tests.budget import Profile, examples
from tests.flow.run_rng import run_rngs
from tests.helpers import TEST_URL, Wired, empty_tables, trace_state, wire
from tests.people.support import (
    answer_with,
    ask,
    give,
    home,
    new_seller,
    newest_code,
    post,
)
from tests.run_clock import RUN_START, check_moments


EMAILS = ("an@example.com", "binh@example.com")
STRANGER = "stranger@example.com"
SHOPS = ("Shop One", "Shop Two")
MOMENT = timedelta(microseconds=1)


@dataclass(frozen=True, order=True)
class _Access:
    shop: str
    email: str


@dataclass(kw_only=True)
class _Code:
    email: str
    page: str
    code: str | None  # None: no email was due
    asked_at: datetime
    wrong_answers: int = 0
    used: bool = False


@dataclass(kw_only=True)
class _Session:
    email: str
    token: str
    issued_at: datetime
    swept_at: datetime | None = None
    left: bool = False


class SignInFlow(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.run(empty_tables(TEST_URL))
        self.conn: Connection = self.run(connect(TEST_URL))
        self.now = RUN_START
        self.rng: random.Random  # drawn by the run's first action
        self.wired: Wired = wire(TEST_URL, lambda: self.now, lambda: self.rng)
        self.sellers: dict[str, MerchantId] = {}
        self.access: set[_Access] = set()
        self.codes: list[_Code] = []
        self.sessions: list[_Session] = []

    def run[T](self, step: Coroutine[object, object, T]) -> T:
        return self.loop.run_until_complete(step)

    def teardown(self) -> None:
        async def close() -> None:
            await self.wired.http.aclose()
            await self.wired.control.aclose()
            await self.conn.close()

        try:
            if self.sellers:
                self.run(check_moments(self.conn, RUN_START, self.now))
                self.run(trace_state(self.conn))
        finally:
            self.run(close())
            self.loop.close()

    @initialize(rng=run_rngs())
    def two_merchants(self, rng: random.Random) -> None:
        self.rng = rng
        for name in SHOPS:
            self.sellers[name] = self.run(new_seller(TEST_URL, name, self.now, rng))
        self.run(give(self.wired, self.sellers[SHOPS[0]], EMAILS[0]))
        self.access.add(_Access(SHOPS[0], EMAILS[0]))

    # --- actions ---------------------------------------------------------

    @rule(shop=strategies.sampled_from(SHOPS), email=strategies.sampled_from(EMAILS))
    def give_access(self, shop: str, email: str) -> None:
        self.run(give(self.wired, self.sellers[shop], email))
        self.access.add(_Access(shop, email))

    @precondition(lambda self: bool(self.access))
    @rule(data=strategies.data())
    def end_access(self, data: strategies.DataObject) -> None:
        ended = data.draw(strategies.sampled_from(sorted(self.access)))

        async def step() -> None:
            person = await one_value(
                self.conn,
                "SELECT id::text FROM person WHERE email = %(email)s",
                {"email": ended.email},
                str,
            )
            seller = merchant_public_id(self.sellers[ended.shop])
            path = f"/staff/merchants/{seller}/people/end"
            answer = await post(self.wired, path, {"person": person})
            assert "access+ended" in answer.headers["location"]

        self.run(step())
        self.access.remove(ended)

    @precondition(lambda self: bool(self.sessions))
    @rule(
        data=strategies.data(),
        shop=strategies.sampled_from(SHOPS),
        email=strategies.sampled_from(EMAILS),
        adds=strategies.booleans(),
    )
    def as_a_colleague(
        self, data: strategies.DataObject, shop: str, email: str, adds: bool
    ) -> None:
        """Whoever has a session, ended ones too, adds or removes someone."""
        session = data.draw(strategies.sampled_from(self.sessions))
        path = f"/merchant/{merchant_public_id(self.sellers[shop])}/people"

        async def step() -> httpx2.Response:
            if adds:
                return await post(self.wired, path, {"email": email}, session.token)
            person = await maybe_value(
                self.conn,
                "SELECT id::text FROM person WHERE email = %(email)s",
                {"email": email},
                str,
            )
            form = {"person": person or str(uuid.UUID(int=0))}
            return await post(self.wired, f"{path}/end", form, session.token)

        answer = self.run(step())
        if session.left or self.now >= session.issued_at + SESSION_LIFETIME:
            assert answer.headers["location"] == "/sign-in"
            return
        if _Access(shop, session.email) not in self.access:
            assert answer.status_code == 404
            return
        named = _Access(shop, email)
        if adds:
            said = "person_added_before" if named in self.access else "person_added"
            self.access.add(named)
        elif email == session.email:
            assert answer.status_code == 422
            return
        else:
            said = "person_removed" if named in self.access else "person_gone"
            self.access.discard(named)
        assert answer.headers["location"] == f"{path}?said={said}"

    @rule(
        email=strategies.sampled_from((*EMAILS, STRANGER)),
        times=strategies.sampled_from((1, 1, 1, 8)),
    )
    def ask_for_codes(self, email: str, times: int) -> None:
        for _ in range(times):
            counted = 0
            for code in self.codes:
                is_recent = code.asked_at > self.now - CODES_COUNTED_FOR
                if code.email == email and code.code is not None and is_recent:
                    counted += 1
            has_pages = any(given.email == email for given in self.access)
            is_due = has_pages and counted < MOST_CODES
            before = len(self.wired.mailbox)
            page = self.run(ask(self.wired, email))
            assert len(self.wired.mailbox) - before == (1 if is_due else 0)
            self.codes.append(
                _Code(
                    email=email,
                    page=page,
                    code=newest_code(self.wired) if is_due else None,
                    asked_at=self.now,
                )
            )

    @precondition(lambda self: bool(self.codes))
    @rule(
        data=strategies.data(),
        wrong_first=strategies.sampled_from((0, 0, 1, MOST_WRONG_ANSWERS)),
        right=strategies.sampled_from((True, True, False)),
    )
    def answer(
        self, data: strategies.DataObject, wrong_first: int, right: bool
    ) -> None:
        # The newest most often, as people do.
        newest = strategies.just(self.codes[-1])
        asked = data.draw(newest | strategies.sampled_from(self.codes))
        for _ in range(wrong_first):
            self._answer(asked, right=False)
        self._answer(asked, right=right)

    def _answer(self, asked: _Code, *, right: bool) -> None:
        known = asked.code or "123456"
        typed = known if right else f"{(int(known) + 1) % 1_000_000:06d}"
        opens = (
            asked.code is not None
            and not asked.used
            and asked.wrong_answers < MOST_WRONG_ANSWERS
            and self.now < asked.asked_at + CODE_LIFETIME
        )
        token = self.run(answer_with(self.wired, asked.page, typed))
        assert (token is not None) == (opens and right)
        if token is None:
            asked.wrong_answers += 1 if opens else 0
            return
        asked.used = True
        for session in self.sessions:
            if session.email == asked.email:
                session.swept_at = self.now
        self.sessions.append(
            _Session(email=asked.email, token=token, issued_at=self.now)
        )

    @precondition(lambda self: bool(self.sessions))
    @rule(data=strategies.data())
    def sign_out(self, data: strategies.DataObject) -> None:
        session = data.draw(strategies.sampled_from(self.sessions))
        self.run(post(self.wired, "/sign-out", {}, session.token))
        session.left = True

    @rule(minutes=strategies.integers(min_value=1, max_value=60 * 24 * 2))
    def time_passes(self, minutes: int) -> None:
        self.now += timedelta(minutes=minutes)

    @rule(data=strategies.data())
    def to_the_edge_of_a_deadline(self, data: strategies.DataObject) -> None:
        """Just before it, then on it: every session and the code are tried at both."""
        ends: list[datetime] = []
        for code in self.codes:
            ends.append(code.asked_at + CODE_LIFETIME)
        for session in self.sessions:
            ends.append(session.issued_at + SESSION_LIFETIME)
        ahead = sorted({end for end in ends if end - MOMENT > self.now})
        if not ahead:
            return
        end = data.draw(strategies.sampled_from(ahead))
        self.now = end - MOMENT
        self.run(self._each_session_shows_what_it_may())
        if data.draw(strategies.booleans()):
            self.now = end

    # --- what holds ------------------------------------------------------

    async def _each_session_shows_what_it_may(self) -> None:
        for session in self.sessions:
            stored = await fetch_one(
                self.conn,
                """
                SELECT created_at, expires_at FROM sign_in_session
                WHERE token_sha256 = %(digest)s
                """,
                {"digest": hashlib.sha256(session.token.encode()).digest()},
                SessionTimes,
            )
            if session.left:
                assert stored is None
            else:
                assert_session_stored(
                    stored,
                    issued_at=session.issued_at,
                    lifetime=SESSION_LIFETIME,
                    cleanup_at=session.swept_at,
                )
            shown = await home(self.wired, session.token)
            if session.left or self.now >= session.issued_at + SESSION_LIFETIME:
                assert shown.status_code == 303
                continue
            assert shown.status_code == 200
            for shop in SHOPS:
                may = _Access(shop, session.email) in self.access
                assert (shop in shown.text) == may

    @invariant()
    def sessions_and_access_agree(self) -> None:
        async def step() -> None:
            await self._each_session_shows_what_it_may()
            await trace_state(self.conn)

        self.run(step())


def test_nobody_sees_a_merchants_pages_but_who_may(
    migrated_test_database: str,
    hypothesis_profile: Profile,
) -> None:
    replay.run_machine(
        SignInFlow,
        settings(max_examples=examples(hypothesis_profile, 60), deadline=None),
    )
