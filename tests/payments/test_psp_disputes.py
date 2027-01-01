"""Disputes at the fake PSP through our port (docs/design-disputes.md §5): what a
real PSP reports, takes as an answer and settles."""

import asyncio
import random
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

import pytest
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all

from mor.db.connect import connect
from mor.dev_vendors import connection
from mor.ids import PspDisputeId, PspIdempotencyKey, PspPaymentId, TrackingNumber
from mor.messaging.guard import DuplicateGuard
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.psp import registry
from mor.psp.accounts import read_psp_account
from mor.psp.port import (
    DisputeEvent,
    DisputeEventKind,
    DisputeEvidence,
    DisputeList,
    DisputeReason,
    DisputeRefusal,
    DisputeRefused,
    DisputeResult,
    DisputeStatus,
    EvidenceRequest,
    InboundMode,
    LineType,
    Page,
    ProviderDispute,
    ProviderRefund,
    RefundRefusal,
    RefundRefused,
    SettlementDocument,
    SettlementFile,
    SettlementList,
    SettlementMode,
    StatusMode,
)
from mor.settlement.fetch import start_settlement_reading
from mor.vendor_failures import OutcomeUnknown, Unavailable
from tests.helpers import ENV, count_rows
from tests.payments.psp_calls import (
    PAID,
    ask_refund,
    captured,
    payment,
    script,
    sgd,
    tell,
)
from tests.payments.support import ACTOR, FAT_SALE_KEYED, Setup, drain, with_setup


OPENED = DisputeEventKind.OPENED
TAKEN = DisputeEventKind.FUNDS_TAKEN
RETURNED = DisputeEventKind.FUNDS_RETURNED
WON = DisputeEventKind.WON
LOST = DisputeEventKind.LOST
REVIEWED = DisputeEventKind.UNDER_REVIEW


async def _refused(setup: Setup, path: str, body: dict[str, str | int]) -> str:
    """The word with which the PSP says the bank cannot do that."""
    told = await setup.wired.control.post(
        f"{setup.shop.account.base_url}/{path}", json=body
    )
    assert told.status_code == 409, told.text
    return told.json()["error"]


async def _listed(
    setup: Setup, after: PspDisputeId | None = None
) -> tuple[PspDisputeId, ...]:
    found = await registry.list_disputes(
        setup.wired.http, ENV, setup.shop.account, after
    )
    assert isinstance(found, DisputeList), found
    return found.disputes


async def _disputed(
    setup: Setup,
    payment_id: PspPaymentId,
    amount_minor: int = 5000,
    **said: str,
) -> PspDisputeId:
    body: dict[str, str | int] = {
        "amount_minor": amount_minor,
        "reason": "fraudulent",
        **said,
    }
    await tell(setup, f"payments/{payment_id}/dispute", body)
    return (await _listed(setup))[-1]


async def _bank(setup: Setup, dispute_id: PspDisputeId, *outcomes: str) -> None:
    for outcome in outcomes:
        await tell(setup, f"disputes/{dispute_id}/release", {"outcome": outcome})


async def _news(setup: Setup, dispute_id: PspDisputeId) -> list[DisputeEvent]:
    account = setup.shop.account
    page = await registry.fetch_dispute_events(
        setup.wired.http, ENV, account, dispute_id
    )
    assert isinstance(page, Page), page
    decoded = registry.decode_events(account, page.body)
    assert isinstance(decoded, tuple), decoded
    news: list[DisputeEvent] = []
    for event in decoded:
        assert isinstance(event, DisputeEvent), event
        news.append(event)
    return news


async def _kinds(setup: Setup, dispute_id: PspDisputeId) -> list[DisputeEventKind]:
    return [event.kind for event in await _news(setup, dispute_id)]


async def _answer(
    setup: Setup, dispute_id: PspDisputeId, key: str = "key-1"
) -> DisputeResult:
    return await registry.submit_evidence(
        setup.wired.http,
        ENV,
        setup.shop.account,
        EvidenceRequest(
            provider_dispute_id=dispute_id,
            evidence=DisputeEvidence(
                explanation="It was delivered and signed for.",
                invoice_number="INV-7",
                carrier_name="Test Carrier",
                tracking_number=TrackingNumber("TN-7"),
                delivered_at=setup.clock[0],
                delivery_address=None,
            ),
            idempotency_key=PspIdempotencyKey(key),
        ),
    )


async def _accept(
    setup: Setup, dispute_id: PspDisputeId, key: str = "key-1"
) -> DisputeResult:
    return await registry.accept_dispute(
        setup.wired.http,
        ENV,
        setup.shop.account,
        dispute_id,
        PspIdempotencyKey(key),
    )


@pytest.mark.parametrize(
    ("debit", "kinds"),
    [
        ("with_notice", [OPENED, TAKEN]),
        ("first", [TAKEN, OPENED]),
        ("later", [OPENED]),
    ],
)
def test_the_notice_comes_before_after_or_without_the_debit(
    database_url: str, debit: str, kinds: list[DisputeEventKind], rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        # The fake counts a rupiah in hundredths, and we do not.
        amount = Money(75_000, Currency.IDR)
        payment_id = await captured(setup, amount)
        dispute_id = await _disputed(setup, payment_id, 7_500_000, debit=debit)
        news = await _news(setup, dispute_id)
        assert [event.kind for event in news] == kinds
        for event in news:
            assert event.provider_dispute_id == dispute_id
            assert event.provider_payment_id == payment_id
            assert event.reference == "not-an-attempt"
            assert event.amount == amount
            assert event.reason == DisputeReason.FRAUD
            assert event.respond_by == setup.clock[0] + timedelta(days=7)
        if debit == "later":
            await _bank(setup, dispute_id, "debited")
            assert await _kinds(setup, dispute_id) == [OPENED, TAKEN]
        assert (
            await _refused(
                setup, f"disputes/{dispute_id}/release", {"outcome": "debited"}
            )
            == "not_waiting"
        )

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


@pytest.mark.parametrize(
    ("said", "reason"),
    [
        ("product_not_received", DisputeReason.NOT_RECEIVED),
        ("product_unacceptable", DisputeReason.NOT_AS_DESCRIBED),
        ("unrecognized", DisputeReason.UNRECOGNISED),
        ("duplicate", DisputeReason.OTHER),
    ],
)
def test_the_psp_s_reason_is_ours_with_its_own_word_kept(
    database_url: str, said: str, reason: DisputeReason, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        payment_id = await captured(setup)
        dispute_id = await _disputed(setup, payment_id, reason=said)
        event = (await _news(setup, dispute_id))[0]
        assert (event.reason, event.vendor_reason) == (reason, said)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


@pytest.mark.parametrize(
    ("outcomes", "kinds"),
    [
        (["won"], [WON, RETURNED]),
        (["lost"], [LOST]),
        (["lost", "won"], [LOST, WON, RETURNED]),
        (["won", "lost"], [WON, RETURNED, LOST, TAKEN]),
    ],
)
def test_a_decision_moves_the_money_and_a_later_round_turns_it_around(
    database_url: str,
    outcomes: list[str],
    kinds: list[DisputeEventKind],
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        dispute_id = await _disputed(setup, await captured(setup))
        await _bank(setup, dispute_id, *outcomes)
        assert await _kinds(setup, dispute_id) == [OPENED, TAKEN, *kinds]

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_a_dispute_decided_before_its_debit_takes_money_only_if_lost(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        payment_id = await captured(setup)
        won = await _disputed(setup, payment_id, 2000, debit="later")
        lost = await _disputed(setup, payment_id, 3000, debit="later")
        await _bank(setup, won, "won")
        await _bank(setup, lost, "lost")
        assert await _kinds(setup, won) == [OPENED, WON]
        assert await _kinds(setup, lost) == [OPENED, LOST, TAKEN]

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_an_inquiry_takes_no_money_until_it_becomes_a_dispute(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        payment_id = await captured(setup)
        closed = await _disputed(setup, payment_id, 1000, stage="inquiry")
        await _bank(setup, closed, "closed")
        assert await _kinds(setup, closed) == [
            DisputeEventKind.INQUIRY_OPENED,
            DisputeEventKind.INQUIRY_CLOSED,
        ]

        asked = await _disputed(setup, payment_id, stage="inquiry")
        assert await _accept(setup, asked) == DisputeRefused(DisputeRefusal.NOT_OPEN)
        answered = await _answer(setup, asked)
        assert isinstance(answered, ProviderDispute), answered
        assert answered.status == DisputeStatus.INQUIRY
        assert answered.evidence_submitted

        # It becomes a dispute: a deadline of its own, and evidence once more.
        setup.clock[0] += timedelta(days=3)
        await _bank(setup, asked, "opened")
        news = await _news(setup, asked)
        assert [event.kind for event in news] == [
            DisputeEventKind.INQUIRY_OPENED,
            OPENED,
            TAKEN,
        ]
        assert news[1].respond_by - news[0].respond_by == timedelta(days=3)
        again = await _answer(setup, asked, "key-2")
        assert isinstance(again, ProviderDispute), again
        assert again.status == DisputeStatus.UNDER_REVIEW

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_disputes_together_ask_for_no_more_than_the_payment(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        payment_id = await payment(setup)
        path = f"payments/{payment_id}/dispute"
        ask: dict[str, str | int] = {"amount_minor": 2001, "reason": "general"}
        assert await _refused(setup, path, ask) == "not_captured"
        await tell(setup, f"payments/{payment_id}/release", {"outcome": "paid"})
        first = await _disputed(setup, payment_id, 3000)
        assert await _refused(setup, path, ask) == "amount_too_large"
        second = await _disputed(setup, payment_id, 2000)
        assert await _listed(setup) == (first, second)
        assert await _listed(setup, first) == (second,)
        assert await _listed(setup, second) == ()

        # One that was won leaves its place to another, and cannot take it back.
        await _bank(setup, first, "won")
        await _disputed(setup, payment_id, 3000)
        assert (
            await _refused(setup, f"disputes/{first}/release", {"outcome": "lost"})
            == "amount_too_large"
        )

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


@dataclass(frozen=True, kw_only=True)
class _Evidence:
    of_inquiry: bool
    explanation: str
    invoice_number: str | None
    carrier_name: str | None
    tracking_number: str | None
    delivered_at: datetime | None
    delivery_address: str | None


def test_evidence_arrives_whole_once_and_is_final(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        dispute_id = await _disputed(setup, await captured(setup))
        answered = await _answer(setup, dispute_id)
        assert isinstance(answered, ProviderDispute), answered
        assert answered.status == DisputeStatus.UNDER_REVIEW
        assert answered.evidence_submitted
        assert answered.amount == PAID
        already = DisputeRefused(DisputeRefusal.ALREADY_SUBMITTED)
        assert await _answer(setup, dispute_id, "key-2") == already
        assert await _accept(setup, dispute_id, "key-3") == already
        assert await _kinds(setup, dispute_id) == [OPENED, TAKEN, REVIEWED]
        async with await connection.connect(setup.url) as conn:
            arrived = await fetch_all(
                conn,
                "SELECT of_inquiry, explanation, invoice_number, carrier_name,"
                " tracking_number, delivered_at, delivery_address"
                " FROM psp_fake_dispute_evidence ORDER BY dispute_id, of_inquiry",
                {},
                _Evidence,
            )
        assert arrived == [
            _Evidence(
                of_inquiry=False,
                explanation="It was delivered and signed for.",
                invoice_number="INV-7",
                carrier_name="Test Carrier",
                tracking_number="TN-7",
                delivered_at=setup.clock[0],
                delivery_address=None,
            )
        ]

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_an_accepted_dispute_is_over_and_its_money_gone(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        dispute_id = await _disputed(setup, await captured(setup), debit="later")
        accepted = await _accept(setup, dispute_id)
        assert isinstance(accepted, ProviderDispute), accepted
        assert accepted.status == DisputeStatus.ACCEPTED
        assert await _kinds(setup, dispute_id) == [
            OPENED,
            DisputeEventKind.ACCEPTED,
            TAKEN,
        ]
        over = DisputeRefused(DisputeRefusal.NOT_OPEN)
        assert await _answer(setup, dispute_id, "key-2") == over
        assert await _accept(setup, dispute_id, "key-3") == over
        for outcome in ("won", "lost", "opened", "closed", "debited"):
            path = f"disputes/{dispute_id}/release"
            assert await _refused(setup, path, {"outcome": outcome}) == "not_waiting"

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_no_answer_is_taken_from_the_deadline_on(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        dispute_id = await _disputed(setup, await captured(setup))
        setup.clock[0] = (await _news(setup, dispute_id))[0].respond_by
        late = DisputeRefused(DisputeRefusal.PAST_DEADLINE)
        assert await _answer(setup, dispute_id) == late
        assert await _accept(setup, dispute_id) == late
        setup.clock[0] -= timedelta(microseconds=1)
        assert isinstance(await _answer(setup, dispute_id), ProviderDispute)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


@pytest.mark.parametrize("operation", ["evidence", "accept"])
@pytest.mark.parametrize("fault", ["timeout_after_work", "fail_500_after_work"])
@pytest.mark.parametrize(
    "guard", [DuplicateGuard.VENDOR_CONSTRAINT, DuplicateGuard.NONE]
)
def test_an_answer_sent_again_after_a_lost_one_follows_the_guard(
    database_url: str,
    guard: DuplicateGuard,
    fault: str,
    operation: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        async with await connect(setup.url) as conn:
            account = await read_psp_account(conn, setup.shop.account.id)
        assert account.evidence_guard == guard
        send = _answer if operation == "evidence" else _accept
        dispute_id = await _disputed(setup, await captured(setup))
        setup.wired.network.refuse_next = 1
        assert isinstance(await send(setup, dispute_id), Unavailable)
        await script(setup, operation, "fail_500")
        assert isinstance(await send(setup, dispute_id), OutcomeUnknown)
        assert await _kinds(setup, dispute_id) == [OPENED, TAKEN], "nothing was done"

        await script(setup, operation, fault)
        assert isinstance(await send(setup, dispute_id), OutcomeUnknown)
        done = await _kinds(setup, dispute_id)
        assert len(done) == 3, "the work was done"
        again = await send(setup, dispute_id)
        match guard:
            case DuplicateGuard.VENDOR_CONSTRAINT:
                assert isinstance(again, ProviderDispute), again
            case DuplicateGuard.NONE | DuplicateGuard.COMPENSABLE:
                assert isinstance(again, DisputeRefused), again
        assert await _kinds(setup, dispute_id) == done

    asyncio.run(
        with_setup(database_url, replace(FAT_SALE_KEYED, guard=guard), body, rng)
    )


def test_no_refund_while_a_dispute_is_open_nor_of_what_one_took(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        payment_id = await captured(setup)
        dispute_id = await _disputed(setup, payment_id, 3000, stage="inquiry")
        assert isinstance(
            await ask_refund(setup, payment_id, sgd(500), "refund-500"), ProviderRefund
        )
        await _bank(setup, dispute_id, "opened")
        disputed = RefundRefused(RefundRefusal.DISPUTED)
        assert await ask_refund(setup, payment_id, sgd(100), "refund-100") == disputed
        await _answer(setup, dispute_id)
        assert await ask_refund(setup, payment_id, sgd(100), "refund-100") == disputed
        await _bank(setup, dispute_id, "lost")
        assert await ask_refund(
            setup, payment_id, sgd(1501), "refund-1501"
        ) == RefundRefused(RefundRefusal.AMOUNT_TOO_LARGE)
        assert isinstance(
            await ask_refund(setup, payment_id, sgd(1500), "refund-1500"),
            ProviderRefund,
        )

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


@pytest.mark.parametrize("mode", [StatusMode.PUSH_FAT, StatusMode.PUSH_THIN])
def test_news_of_a_dispute_of_no_payment_of_ours_is_kept_once_for_a_person(
    database_url: str, mode: StatusMode, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        payment_id = await captured(setup)
        await drain(setup)
        unmatched = "SELECT count(*) FROM psp_event_unmatched"
        before = await count_rows(setup.url, unmatched)
        dispute_id = await _disputed(setup, payment_id, push="twice")
        await _bank(setup, dispute_id, "won")
        # Newest first: what happened later is heard before what came first.
        await tell(setup, "events/redeliver", {"all": True})
        await drain(setup)
        assert await count_rows(setup.url, unmatched) == before + 4

    asyncio.run(
        with_setup(database_url, replace(FAT_SALE_KEYED, status_mode=mode), body, rng)
    )


@dataclass(frozen=True, kw_only=True)
class _Line:
    line_type: LineType
    dispute_id: PspDisputeId | None
    gross: int
    fee: int


async def _settled(setup: Setup) -> list[_Line]:
    """The disputes' lines of the newest report, in its order."""
    account = setup.shop.account
    listed = await registry.list_settlements(setup.wired.http, ENV, account, "")
    assert isinstance(listed, SettlementList), listed
    report = await registry.fetch_settlement_file(
        setup.wired.http, ENV, account, listed.names[-1]
    )
    assert isinstance(report, SettlementFile), report
    document = registry.decode_settlement(
        account, InboundMode.SETTLEMENT_FILE, report.body, None
    )
    assert isinstance(document, SettlementDocument), document
    found: list[_Line] = []
    for line in document.lines:
        if line.provider_dispute_id is not None:
            found.append(
                _Line(
                    line_type=line.line_type,
                    dispute_id=line.provider_dispute_id,
                    gross=int(line.gross),
                    fee=int(line.fee),
                )
            )
    return found


def test_each_time_money_moved_is_settled_once_and_the_fee_is_kept(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        payment_id = await captured(setup, sgd(90_000))
        dispute_id = await _disputed(setup, payment_id, 20_000)
        waiting = await _disputed(setup, payment_id, 1000, debit="later")
        await tell(setup, "settlements", {})
        taken = _Line(
            line_type=LineType.DISPUTE, dispute_id=dispute_id, gross=-20_000, fee=1500
        )
        assert await _settled(setup) == [taken]

        await _bank(setup, dispute_id, "won", "lost", "won")
        await _bank(setup, waiting, "won")
        await tell(setup, "settlements", {})
        returned = _Line(
            line_type=LineType.DISPUTE_RETURNED,
            dispute_id=dispute_id,
            gross=20_000,
            fee=0,
        )
        taken_again = _Line(
            line_type=LineType.DISPUTE, dispute_id=dispute_id, gross=-20_000, fee=0
        )
        assert await _settled(setup) == [returned, taken_again, returned]

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


@pytest.mark.parametrize("mode", list(SettlementMode))
def test_a_line_of_a_dispute_of_no_payment_of_ours_is_kept_for_a_person(
    database_url: str, mode: SettlementMode, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        payment_id = await captured(setup, sgd(90_000))
        await _disputed(setup, payment_id, 20_000)
        async with await connect(setup.url) as conn, transaction(conn):
            assert await start_settlement_reading(
                conn, setup.shop.account.id, ACTOR, setup.clock[0], setup.rng
            )
        await tell(setup, "settlements", {})
        setup.clock[0] += setup.shop.account.settlement_interval
        await drain(setup)
        kept = (
            "SELECT count(*) FROM settlement_line l"
            " JOIN settlement_exception e ON e.line_id = l.id"
            " WHERE l.type = 'dispute' AND l.gross_minor = -20000"
            " AND l.fee_minor = 1500 AND e.kind = 'unknown_reference'"
        )
        assert await count_rows(setup.url, kept) == 1
        balanced = (
            "SELECT count(*) FROM settlement_payout WHERE reconciliation = 'balanced'"
        )
        assert await count_rows(setup.url, balanced) == 1

    asyncio.run(
        with_setup(
            database_url, replace(FAT_SALE_KEYED, settlement_mode=mode), body, rng
        )
    )
