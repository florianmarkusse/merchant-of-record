"""Our answers to disputes (docs/design-disputes.md §4): sent once, whatever becomes of
the PSP's reply, and refused before they start where the PSP would not take them."""

import asyncio
import random
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all

from mor.db.connect import connect
from mor.disputes.answering import taken_of_inquiry
from mor.disputes.answers import (
    AnswerBlocker,
    AnswerDecided,
    AnswerKind,
    AnswerNotDecided,
    DisputeAnswer,
    answer_blocker,
    answers_of,
    decide_answer,
)
from mor.disputes.polling import start_dispute_listing
from mor.disputes.records import DisputeAnswerOutcome
from mor.ids import (
    PspDisputeId,
    PspPaymentId,
    TrackingNumber,
)
from mor.messaging.guard import DuplicateGuard, VendorRequestState
from mor.messaging.routing import ConsumerName
from mor.messaging.worker import drain_once
from mor.psp.port import (
    DisputeEvidence,
    DisputeReason,
    DisputeStatus,
    ProviderDispute,
    StatusMode,
)
from tests.disputes.support import bank, dispute, our_dispute
from tests.helpers import ENV, KEYS, count_rows
from tests.payments.psp_calls import script, sgd, tell
from tests.payments.support import (
    ACTOR,
    FAT_SALE_KEYED,
    Setup,
    attempts_of,
    drain,
    try_then_refuse,
    with_setup,
)
from tests.refunds.support import paid_order


ON_ITS_WAY = DisputeAnswerOutcome.ON_ITS_WAY
TAKEN = DisputeAnswerOutcome.TAKEN
NEEDS_PERSON = DisputeAnswerOutcome.NEEDS_PERSON
ARRIVED = "SELECT count(*) FROM fake_vendor.psp_fake_dispute_evidence"
EVIDENCE = DisputeEvidence(
    explanation="It was delivered and signed for.",
    invoice_number="INV-7",
    carrier_name="Test Carrier",
    tracking_number=TrackingNumber("TN-7"),
    delivered_at=datetime(2026, 11, 20, 9, 30, tzinfo=UTC),
    delivery_address="1 Example Road, Singapore",
)
PLAIN = replace(FAT_SALE_KEYED, guard=DuplicateGuard.NONE)


async def _disputed(setup: Setup, stage: str = "dispute") -> PspDisputeId:
    """An order's whole payment, and we heard of it."""
    await paid_order(setup)
    await drain(setup)
    paid = (await attempts_of(setup))[-1].amount.amount_minor
    theirs = await dispute(setup, paid, stage=stage)
    await drain(setup)
    return theirs


async def _decide(
    setup: Setup,
    theirs: PspDisputeId,
    number: int,
    evidence: DisputeEvidence | None = EVIDENCE,
) -> AnswerDecided | AnswerNotDecided:
    ours = await our_dispute(setup, theirs)
    async with await connect(setup.url) as conn, transaction(conn):
        return await decide_answer(
            conn, ours.id, number, evidence, ACTOR, setup.clock[0], setup.rng
        )


async def _answers(setup: Setup, theirs: PspDisputeId) -> list[DisputeAnswer]:
    ours = await our_dispute(setup, theirs)
    async with await connect(setup.url) as conn:
        return await answers_of(conn, ours.id)


async def _state(setup: Setup, theirs: PspDisputeId) -> DisputeStatus:
    return (await our_dispute(setup, theirs)).state


def test_evidence_arrives_as_it_was_written_once(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        theirs = await _disputed(setup)
        assert await _decide(setup, theirs, 1) == AnswerDecided(1)
        # The form sent twice.
        meanwhile = AnswerNotDecided("answered_meanwhile")
        assert await _decide(setup, theirs, 1) == meanwhile
        assert await _decide(setup, theirs, 2) == AnswerNotDecided("on_its_way")
        await drain(setup)
        assert await _state(setup, theirs) == DisputeStatus.UNDER_REVIEW
        (sent,) = await _answers(setup, theirs)
        assert (sent.outcome, sent.of_inquiry) == (TAKEN, False)
        async with await connect(setup.url) as conn:
            arrived = await fetch_all(
                conn,
                "SELECT explanation, invoice_number, carrier_name, tracking_number,"
                " delivered_at, delivery_address"
                " FROM fake_vendor.psp_fake_dispute_evidence"
                " ORDER BY dispute_id, of_inquiry",
                {},
                DisputeEvidence,
            )
        assert arrived == [EVIDENCE]
        assert await _decide(setup, theirs, 2) == AnswerNotDecided("answered")
        assert await _decide(setup, theirs, 2, None) == AnswerNotDecided("answered")

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_an_inquiry_and_the_dispute_it_becomes_are_answered_once_each(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        theirs = await _disputed(setup, "inquiry")
        nothing = AnswerNotDecided("nothing_to_accept")
        assert await _decide(setup, theirs, 1, None) == nothing
        assert await _decide(setup, theirs, 1) == AnswerDecided(1)
        await drain(setup)
        assert await _state(setup, theirs) == DisputeStatus.INQUIRY
        assert await _decide(setup, theirs, 2) == AnswerNotDecided("answered")
        await bank(setup, theirs, "opened")
        assert await _decide(setup, theirs, 2) == AnswerDecided(2)
        await drain(setup)
        assert await _state(setup, theirs) == DisputeStatus.UNDER_REVIEW
        stages = [each.of_inquiry for each in await _answers(setup, theirs)]
        assert stages == [True, False]

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


@pytest.mark.parametrize("mode", list(StatusMode))
def test_an_accepted_dispute_is_heard_of_in_every_wiring(
    database_url: str, mode: StatusMode, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        await paid_order(setup)
        await drain(setup)
        paid = (await attempts_of(setup))[-1].amount.amount_minor
        async with await connect(setup.url) as conn, transaction(conn):
            await start_dispute_listing(
                conn, setup.shop.account.id, ACTOR, setup.clock[0], setup.rng
            )
        theirs = await dispute(setup, paid)
        if mode == StatusMode.POLL:
            setup.clock[0] += setup.shop.account.settlement_interval
        await drain(setup)
        assert await _decide(setup, theirs, 1, None) == AnswerDecided(1)
        await drain(setup)
        assert await _state(setup, theirs) == DisputeStatus.ACCEPTED
        assert await _decide(setup, theirs, 2) == AnswerNotDecided("over")

    asyncio.run(
        with_setup(database_url, replace(FAT_SALE_KEYED, status_mode=mode), body, rng)
    )


@pytest.mark.parametrize("operation", ["evidence", "accept"])
@pytest.mark.parametrize("fault", ["timeout_after_work", "fail_500_after_work"])
def test_a_lost_reply_is_asked_again_with_the_same_key(
    database_url: str, fault: str, operation: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        theirs = await _disputed(setup)
        await script(setup, operation, fault)
        evidence = EVIDENCE if operation == "evidence" else None
        assert await _decide(setup, theirs, 1, evidence) == AnswerDecided(1)
        for _ in range(3):
            setup.clock[0] += timedelta(hours=1)
            await drain(setup)
        (sent,) = await _answers(setup, theirs)
        assert (sent.outcome, sent.state) == (TAKEN, VendorRequestState.SUCCEEDED)
        sends = "SELECT count(*) FROM dispute_answer WHERE sends = 2"
        assert await count_rows(setup.url, sends) == 1
        assert await count_rows(setup.url, ARRIVED) == (operation == "evidence")

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_an_inquiry_s_evidence_told_of_after_its_dispute_was_lost_is_the_inquiry_s(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        theirs = await _disputed(setup, "inquiry")
        await script(setup, "evidence", "timeout_after_work")
        assert await _decide(setup, theirs, 1) == AnswerDecided(1)
        async with await connect(setup.url) as worker:
            await drain_once(
                worker, setup.wired.http, ENV, KEYS, setup.clock[0], setup.rng
            )
        assert (await _answers(setup, theirs))[0].outcome == ON_ITS_WAY
        for outcome in ("opened", "lost"):  # both before we ask again
            await tell(setup, f"disputes/{theirs}/release", {"outcome": outcome})
        await drain(setup)
        (sent,) = await _answers(setup, theirs)
        assert (sent.outcome, sent.of_inquiry) == (TAKEN, True)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


@pytest.mark.parametrize("fault", ["fail_500", "fail_500_after_work"])
def test_without_keys_a_lost_reply_waits_for_a_person_and_is_never_sent_again(
    database_url: str, fault: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        theirs = await _disputed(setup, "inquiry")
        await script(setup, "evidence", fault)
        assert await _decide(setup, theirs, 1) == AnswerDecided(1)
        for _ in range(3):
            setup.clock[0] += timedelta(hours=1)
            await drain(setup)
        (sent,) = await _answers(setup, theirs)
        assert sent.outcome == NEEDS_PERSON
        sends = "SELECT count(*) FROM dispute_answer WHERE sends = 1"
        assert await count_rows(setup.url, sends) == 1
        arrived = int(fault == "fail_500_after_work")
        assert await count_rows(setup.url, ARRIVED) == arrived

        # The person looked, and answers again: the PSP says if the first arrived.
        assert await _decide(setup, theirs, 2) == AnswerDecided(2)
        await drain(setup)
        again = (await _answers(setup, theirs))[-1]
        if arrived:
            assert again.outcome == DisputeAnswerOutcome.REFUSED
            assert again.detail == "already_submitted"
        else:
            assert again.outcome == TAKEN
        assert await count_rows(setup.url, ARRIVED) == 1

    asyncio.run(with_setup(database_url, PLAIN, body, rng))


@pytest.mark.parametrize(
    "guard", [DuplicateGuard.VENDOR_CONSTRAINT, DuplicateGuard.NONE]
)
def test_a_crash_between_the_mark_and_the_reply_follows_the_guard(
    database_url: str, guard: DuplicateGuard, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        theirs = await _disputed(setup)
        assert await _decide(setup, theirs, 1) == AnswerDecided(1)
        async with await connect(setup.url) as conn, transaction(conn):
            await conn.execute("UPDATE dispute_answer SET state = 'sent', sends = 1")
        await drain(setup)
        (sent,) = await _answers(setup, theirs)
        keyed = guard == DuplicateGuard.VENDOR_CONSTRAINT
        assert sent.outcome == (TAKEN if keyed else NEEDS_PERSON)
        assert await count_rows(setup.url, ARRIVED) == int(keyed)

    asyncio.run(
        with_setup(database_url, replace(FAT_SALE_KEYED, guard=guard), body, rng)
    )


def test_an_unreachable_psp_is_asked_again_in_any_wiring(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        theirs = await _disputed(setup)
        setup.wired.network.refuse_next = 1
        assert await _decide(setup, theirs, 1) == AnswerDecided(1)
        for _ in range(2):
            setup.clock[0] += timedelta(hours=1)
            await drain(setup)
        assert (await _answers(setup, theirs))[0].outcome == TAKEN
        assert await count_rows(setup.url, ARRIVED) == 1

    asyncio.run(with_setup(database_url, PLAIN, body, rng))


def test_an_answer_that_may_have_arrived_stays_sent_after_a_resend_that_never_left(
    database_url: str,
    rng: random.Random,
) -> None:
    async def body(setup: Setup) -> None:
        theirs = await _disputed(setup)
        await script(setup, "evidence", "timeout_after_work")
        assert await _decide(setup, theirs, 1) == AnswerDecided(1)
        await try_then_refuse(setup, ConsumerName.PSP_DISPUTE_ANSWER)
        (waiting,) = await _answers(setup, theirs)
        assert waiting.state == VendorRequestState.SENT
        setup.clock[0] += timedelta(hours=1)
        await drain(setup)
        assert (await _answers(setup, theirs))[0].outcome == TAKEN
        assert await count_rows(setup.url, ARRIVED) == 1

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_an_answer_that_comes_too_late_is_refused_by_the_psp(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        theirs = await _disputed(setup)
        respond_by = (await our_dispute(setup, theirs)).respond_by
        setup.clock[0] = respond_by - timedelta(minutes=1)
        assert await _decide(setup, theirs, 1) == AnswerDecided(1)
        setup.clock[0] = respond_by
        assert await _decide(setup, theirs, 2) == AnswerNotDecided("on_its_way")
        await drain(setup)
        (sent,) = await _answers(setup, theirs)
        assert sent.outcome == DisputeAnswerOutcome.REFUSED
        assert sent.detail == "past_deadline"
        late = AnswerNotDecided("past_deadline")
        assert await _decide(setup, theirs, 2) == late

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


def test_evidence_without_an_explanation_is_refused(
    database_url: str, rng: random.Random
) -> None:
    async def body(setup: Setup) -> None:
        theirs = await _disputed(setup)
        empty = replace(EVIDENCE, explanation=" \n")
        missing = AnswerNotDecided("explanation_missing")
        assert await _decide(setup, theirs, 1, empty) == missing
        assert await count_rows(setup.url, "SELECT count(*) FROM dispute_answer") == 0

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, rng))


# --- pure ---------------------------------------------------------------------------

DEADLINE = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
BEFORE = DEADLINE - timedelta(microseconds=1)


@pytest.mark.parametrize(
    ("kind", "state", "now", "blocker"),
    [
        ("evidence", DisputeStatus.INQUIRY, BEFORE, None),
        ("acceptance", DisputeStatus.INQUIRY, BEFORE, "nothing_to_accept"),
        ("evidence", DisputeStatus.NEEDS_RESPONSE, BEFORE, None),
        ("acceptance", DisputeStatus.NEEDS_RESPONSE, BEFORE, None),
        ("evidence", DisputeStatus.NEEDS_RESPONSE, DEADLINE, "past_deadline"),
        ("acceptance", DisputeStatus.UNDER_REVIEW, BEFORE, "answered"),
        ("evidence", DisputeStatus.WON, BEFORE, "over"),
        ("evidence", DisputeStatus.LOST, BEFORE, "over"),
        ("acceptance", DisputeStatus.ACCEPTED, BEFORE, "over"),
        ("evidence", DisputeStatus.CLOSED, BEFORE, "over"),
    ],
)
def test_what_can_be_sent_follows_where_the_dispute_stands(
    kind: AnswerKind,
    state: DisputeStatus,
    now: datetime,
    blocker: AnswerBlocker | None,
) -> None:
    assert answer_blocker(kind, state, DEADLINE, (), now) == blocker


@pytest.mark.parametrize(
    ("status", "submitted", "of_inquiry"),
    [
        (DisputeStatus.INQUIRY, True, True),
        (DisputeStatus.CLOSED, True, True),
        # A key sent again after the inquiry became a dispute.
        (DisputeStatus.NEEDS_RESPONSE, False, True),
        (DisputeStatus.NEEDS_RESPONSE, True, False),
        (DisputeStatus.UNDER_REVIEW, True, False),
        (DisputeStatus.WON, True, False),
        (DisputeStatus.LOST, True, False),
        # The same, and its bank decided since; or a person accepted it at the PSP.
        (DisputeStatus.WON, False, True),
        (DisputeStatus.LOST, False, True),
        (DisputeStatus.ACCEPTED, False, True),
    ],
)
def test_the_reply_tells_what_the_evidence_was_taken_for(
    status: DisputeStatus, submitted: bool, of_inquiry: bool
) -> None:
    shown = ProviderDispute(
        provider_dispute_id=PspDisputeId("d-1"),
        provider_payment_id=PspPaymentId("p-1"),
        reference="attempt",
        amount=sgd(100),
        status=status,
        reason=DisputeReason.OTHER,
        vendor_reason="other",
        respond_by=DEADLINE,
        evidence_submitted=submitted,
    )
    assert taken_of_inquiry(shown) == of_inquiry
