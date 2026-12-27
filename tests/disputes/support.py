"""Shared steps of the dispute tests: a buyer's bank acts at the fake PSP, and what
our tables say of it."""

import uuid
from dataclasses import dataclass, replace

from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all, one_value

from mor.db.connect import connect
from mor.disputes.decisions import (
    DisputeDecided,
    DisputeNotDecided,
    DisputeVerdict,
    decide_dispute,
)
from mor.disputes.records import DisputeBearer, DisputeCause
from mor.disputes.store import Dispute, read_dispute
from mor.ids import DisputeId, PaymentAttemptId, PspDisputeId, PspInboxId
from mor.messaging.facts import DisputeEventReceivedV1
from mor.money.amount import Money
from mor.psp import registry
from mor.psp.port import DisputeEvent, DisputeList, Page
from mor.settlement.fetch import start_settlement_reading
from tests.helpers import ENV
from tests.payments.psp_calls import tell
from tests.payments.support import (
    ACTOR,
    SGD_PRICE,
    Setup,
    approve_at_the_psp,
    attempts_of,
    drain,
    quoted_session,
)


async def dispute(
    setup: Setup,
    amount_minor: int,
    *,
    debit: str = "with_notice",
    stage: str = "dispute",
    push: str = "once",
) -> PspDisputeId:
    """Of the session's newest payment, as its bank opens it. Its news waits."""
    attempt = (await attempts_of(setup))[-1]
    body: dict[str, str | int] = {
        "amount_minor": amount_minor,
        "reason": "product_not_received",
        "debit": debit,
        "stage": stage,
        "push": push,
    }
    await tell(setup, f"payments/{attempt.provider_payment_id}/dispute", body)
    listed = await registry.list_disputes(
        setup.wired.http, ENV, setup.shop.account, None
    )
    assert isinstance(listed, DisputeList), listed
    return listed.disputes[-1]


async def bank(setup: Setup, theirs: PspDisputeId, *outcomes: str) -> None:
    """What its bank decides, in turn, each heard before the next."""
    for outcome in outcomes:
        await tell(setup, f"disputes/{theirs}/release", {"outcome": outcome})
        await drain(setup)


async def first_news(setup: Setup, theirs: PspDisputeId) -> DisputeEventReceivedV1:
    """The PSP's first word of the dispute, as decoding hands it on."""
    page = await registry.fetch_dispute_events(
        setup.wired.http, ENV, setup.shop.account, theirs
    )
    assert isinstance(page, Page), page
    decoded = registry.decode_events(setup.shop.account, page.body)
    assert isinstance(decoded, tuple), decoded
    said = decoded[0]
    assert isinstance(said, DisputeEvent), said
    async with await connect(setup.url) as conn:
        inbox_id = await one_value(
            conn, "SELECT id FROM psp_inbox ORDER BY id LIMIT 1", {}, uuid.UUID
        )
    return DisputeEventReceivedV1(
        payment_attempt_id=PaymentAttemptId(uuid.UUID(said.reference)),
        vendor_event_id=said.vendor_event_id,
        provider_dispute_id=said.provider_dispute_id,
        provider_payment_id=said.provider_payment_id,
        kind=said.kind,
        amount_minor=said.amount.amount_minor,
        currency=said.amount.currency.value,
        reason=said.reason,
        vendor_reason=said.vendor_reason,
        respond_by=said.respond_by,
        occurred_at=said.occurred_at,
        inbox_id=PspInboxId(inbox_id),
    )


async def our_dispute(setup: Setup, theirs: PspDisputeId) -> Dispute:
    async with await connect(setup.url) as conn:
        found = await one_value(
            conn,
            "SELECT id FROM dispute WHERE provider_dispute_id = %(theirs)s"
            " AND psp_account_id = %(account)s",
            {"theirs": theirs, "account": setup.shop.account.id},
            uuid.UUID,
        )
        return await read_dispute(conn, DisputeId(found))


async def decide(
    setup: Setup,
    theirs: PspDisputeId,
    number: int,
    bearer: DisputeBearer,
    cause: DisputeCause = DisputeCause.NOT_AS_DESCRIBED,
    note: str = "",
) -> DisputeDecided | DisputeNotDecided:
    ours = await our_dispute(setup, theirs)
    async with await connect(setup.url) as conn, transaction(conn):
        return await decide_dispute(
            conn,
            ours.id,
            number,
            DisputeVerdict(bearer, cause, note),
            ACTOR,
            setup.clock[0],
            setup.rng,
        )


async def start_reading(setup: Setup) -> None:
    async with await connect(setup.url) as conn, transaction(conn):
        assert await start_settlement_reading(
            conn, setup.shop.account.id, ACTOR, setup.clock[0], setup.rng
        )


async def other_payments(setup: Setup, price: Money = SGD_PRICE) -> None:
    """Two of other buyers: the PSP pays nothing out while more left than came in."""
    for _ in range(2):
        quoted = await quoted_session(
            setup.url, setup.shop.merchant_id, price, setup.rng, setup.clock[0]
        )
        other = replace(setup, session_id=quoted.session_id, option=quoted.option)
        await approve_at_the_psp(other)
        await drain(other)


async def settle(setup: Setup) -> None:
    """The PSP cuts a report of what moved since the last, and we read it."""
    await tell(setup, "settlements", {})
    setup.clock[0] += setup.shop.account.settlement_interval
    await drain(setup)


@dataclass(frozen=True)
class DisputeLine:
    type: str
    state: str
    exception: str | None


async def dispute_lines(setup: Setup) -> list[DisputeLine]:
    async with await connect(setup.url) as conn:
        return await fetch_all(
            conn,
            """
            SELECT l.type::text AS type, l.state::text AS state,
                   x.kind::text AS exception
            FROM settlement_line l LEFT JOIN settlement_exception x ON x.line_id = l.id
            WHERE l.type IN ('dispute', 'dispute_returned')
            ORDER BY l.settled_at, l.vendor_line_id, l.id, x.id
            """,
            {},
            DisputeLine,
        )
