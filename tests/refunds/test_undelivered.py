"""A parcel that never reached its buyer: listed for a person, who confirms the refund
(docs/design-refunds.md §8)."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta

import pytest
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all

from mor.carriers.port import ShipmentEventKind
from mor.carriers.records import CarrierTrackingMode
from mor.db.connect import Connection, connect
from mor.public_ids import shipment_public_id
from mor.refunds.records import RefundBearer, RefundReason
from mor.refunds.requests import NotRefundable, RefundMade
from mor.refunds.undelivered import (
    NothingLeft,
    NotUndelivered,
    UndeliveredReason,
    refund_undelivered,
)
from mor.shipments.cancelling import ask_cancel
from mor.shipments.corrections import (
    Corrected,
    Outcome,
    correct,
    preview_correction,
    shown_as,
)
from mor.shipments.records import State, TrackingStatus
from mor.shipments.store import ShipmentSummary, recent_shipments
from tests.payments.support import (
    ACTOR,
    FAT_SALE_KEYED,
    SG_ADDRESS,
    Setup,
    drain,
    with_setup,
)
from tests.races import second_waits
from tests.refunds.support import made_refund, only_order
from tests.shipments.support import labelled_shipment, make_carrier, shipment_of_session


def _with_parcel(
    url: str, prefix: str, body: Callable[[Setup], Awaitable[None]]
) -> None:
    """Its whole journey told and taken in, then `body`."""

    async def told(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        setup.clock[0] += timedelta(hours=6)
        released = await setup.wired.control.post(
            f"{carrier.base}/events/release",
            json={"tracking_number": shipment.tracking_number, "all": True},
        )
        assert released.status_code == 200, released.text
        await drain(setup)
        await body(setup)

    buyer = SG_ADDRESS | {"line1": f"{prefix} {SG_ADDRESS['line1']}"}
    asyncio.run(with_setup(url, FAT_SALE_KEYED, told, buyer=buyer))


async def _confirm(
    setup: Setup, seen: TrackingStatus, reason: UndeliveredReason
) -> RefundMade | NotRefundable | NotUndelivered | NothingLeft:
    shipment = await shipment_of_session(setup)
    async with await connect(setup.url) as conn, transaction(conn):
        return await refund_undelivered(
            conn, shipment.id, seen, reason, ACTOR, setup.clock[0], setup.rng
        )


async def _listed(setup: Setup) -> list[ShipmentSummary]:
    """Whatever their age."""
    async with await connect(setup.url) as conn:
        return await recent_shipments(conn, 0)


@dataclass(frozen=True, kw_only=True)
class _Owed:
    reason: RefundReason
    bearer: RefundBearer
    whole: bool


async def _refunds(setup: Setup) -> list[_Owed]:
    async with await connect(setup.url) as conn:
        return await fetch_all(
            conn,
            """
            SELECT r.reason, r.bearer, r.amount_minor = a.amount_minor AS whole
            FROM refund r JOIN payment_attempt a ON a.id = r.attempt_id
            ORDER BY r.number, r.id
            """,
            {},
            _Owed,
        )


async def _state(setup: Setup, kind: ShipmentEventKind) -> None:
    """A person states what the carrier told them."""
    shipment = await shipment_of_session(setup)
    change = State(kind, setup.clock[0])
    async with await connect(setup.url) as conn, transaction(conn):
        outcome = await preview_correction(
            conn, shipment, change, ACTOR, setup.clock[0]
        )
        assert isinstance(outcome, Outcome), outcome
        corrected = await correct(
            conn,
            shipment.id,
            change,
            "the carrier called",
            shown_as(outcome),
            ACTOR,
            setup.clock[0],
            setup.rng,
        )
        assert isinstance(corrected, Corrected), corrected


@pytest.mark.parametrize(
    ("prefix", "status", "reason", "bearer"),
    [
        ("LOST", TrackingStatus.LOST, RefundReason.LOST, RefundBearer.OURS),
        (
            "RETURN",
            TrackingStatus.RETURNED,
            RefundReason.UNDELIVERABLE,
            RefundBearer.MERCHANT,
        ),
        ("RETURN", TrackingStatus.RETURNED, RefundReason.LOST, RefundBearer.OURS),
        (
            "DESTROY",
            TrackingStatus.DESTROYED,
            RefundReason.UNDELIVERABLE,
            RefundBearer.MERCHANT,
        ),
        ("DESTROY", TrackingStatus.DESTROYED, RefundReason.LOST, RefundBearer.OURS),
    ],
)
def test_a_parcel_that_never_arrived_is_refunded_once_a_person_confirms(
    database_url: str,
    prefix: str,
    status: TrackingStatus,
    reason: UndeliveredReason,
    bearer: RefundBearer,
) -> None:
    async def body(setup: Setup) -> None:
        assert await _refunds(setup) == []
        (waiting,) = await _listed(setup)
        assert waiting.waits_for_person
        assert waiting.refund_unconfirmed

        assert isinstance(await _confirm(setup, status, reason), RefundMade)
        assert await _refunds(setup) == [
            _Owed(reason=reason, bearer=bearer, whole=True)
        ]
        assert await _listed(setup) == []
        # The form sent twice.
        assert await _confirm(setup, status, reason) == NothingLeft()
        await drain(setup)
        assert len(await _refunds(setup)) == 1

    _with_parcel(database_url, prefix, body)


def test_what_was_refunded_before_is_not_refunded_again(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        before = await made_refund(setup, await only_order(setup), 1)
        (waiting,) = await _listed(setup)
        assert waiting.refund_unconfirmed
        made = await _confirm(setup, TrackingStatus.LOST, RefundReason.LOST)
        assert isinstance(made, RefundMade)
        assert before.amount.currency == made.amount.currency
        refunds = await _refunds(setup)
        assert [refund.whole for refund in refunds] == [False, False]
        assert await _listed(setup) == []

    _with_parcel(database_url, "LOST", body)


def test_a_loss_is_never_the_merchant_s(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        assert await _confirm(
            setup, TrackingStatus.LOST, RefundReason.UNDELIVERABLE
        ) == NotUndelivered(TrackingStatus.LOST)
        assert await _refunds(setup) == []

    _with_parcel(database_url, "LOST", body)


def test_a_parcel_that_arrived_is_not_refunded_as_one_that_did_not(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        for seen in (TrackingStatus.DELIVERED, TrackingStatus.LOST):
            assert await _confirm(setup, seen, RefundReason.LOST) == NotUndelivered(
                TrackingStatus.DELIVERED
            )
        assert await _refunds(setup) == []
        assert await _listed(setup) == []

    _with_parcel(database_url, "", body)


def test_a_person_who_saw_another_status_looks_again(database_url: str) -> None:
    """It turned up while the page was open, or was destroyed after all."""

    async def body(setup: Setup) -> None:
        await _state(setup, ShipmentEventKind.DESTROYED)
        assert await _confirm(
            setup, TrackingStatus.LOST, RefundReason.LOST
        ) == NotUndelivered(TrackingStatus.DESTROYED)
        assert await _refunds(setup) == []

    _with_parcel(database_url, "LOST", body)


def test_a_cancelled_order_is_refunded_by_its_cancelling_alone(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        async with await connect(setup.url) as conn, transaction(conn):
            await ask_cancel(conn, shipment.id, ACTOR, setup.clock[0], setup.rng)
        await drain(setup)
        await _state_on_cancelled(setup)
        refused = await _confirm(
            setup, TrackingStatus.DESTROYED, RefundReason.UNDELIVERABLE
        )
        assert isinstance(refused, NotUndelivered)
        assert await _listed(setup) == []

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


async def _state_on_cancelled(setup: Setup) -> None:
    """The cancelled label's parcel went out all the same, and was destroyed."""
    await _state(setup, ShipmentEventKind.PICKED_UP)
    (travels,) = await _listed(setup)
    assert travels.waits_for_person
    assert not travels.refund_unconfirmed
    await _state(setup, ShipmentEventKind.DESTROYED)


def test_a_lost_parcel_that_turns_up_after_its_refund_is_shown(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        await _confirm(setup, TrackingStatus.LOST, RefundReason.LOST)
        await _state(setup, ShipmentEventKind.DELIVERED)
        await drain(setup)
        (shown,) = await _listed(setup)
        assert shown.turned_up
        assert not shown.waits_for_person
        listed = await setup.wired.control.get("http://mor/staff/shipments")
        assert "delivered after its buyer was refunded for it" in listed.text
        page = await setup.wired.control.get(
            f"http://mor/staff/shipments/{shipment_public_id(shown.id)}"
        )
        assert "Nothing is taken back from the buyer." in page.text
        assert "Refund the buyer</button>" not in page.text
        assert len(await _refunds(setup)) == 1

    _with_parcel(database_url, "LOST", body)


def test_staff_confirm_it_on_the_shipment_s_page(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        api = setup.wired.control
        shipment = await shipment_of_session(setup)
        address = f"http://mor/staff/shipments/{shipment_public_id(shipment.id)}"
        listed = await api.get("http://mor/staff/shipments")
        assert "the buyer has no parcel and is not refunded yet" in listed.text
        page = await api.get(address)
        assert "Refund the buyer</button>" in page.text
        # The market data has no row for the service it went by.
        assert "If undeliverable: unknown, ask the carrier" in page.text

        same_site = {"origin": "http://mor"}
        form = {"seen": "destroyed", "reason": "undeliverable"}
        crossed = await api.post(f"{address}/refund", data=form)
        assert crossed.status_code == 403
        for bad in (
            {"seen": "destroyed", "reason": "withdrawal"},
            {"seen": "vanished", "reason": "lost"},
            {"seen": "destroyed"},
        ):
            refused = await api.post(f"{address}/refund", data=bad, headers=same_site)
            assert refused.status_code == 400
        stale = await api.post(
            f"{address}/refund", data=form | {"seen": "returned"}, headers=same_site
        )
        assert "look+again" in stale.headers["location"]
        assert await _refunds(setup) == []

        done = await api.post(f"{address}/refund", data=form, headers=same_site)
        assert done.status_code == 303
        assert "goes+back+to+the+buyer" in done.headers["location"]
        page = await api.get(done.headers["location"])
        assert "All the buyer paid is given back." in page.text
        assert "Refund the buyer</button>" not in page.text
        assert len(await _refunds(setup)) == 1

    _with_parcel(database_url, "DESTROY", body)


# --- at once ---------------------------------------------------------------------


def test_a_parcel_turning_up_beside_the_refund_is_seen(database_url: str) -> None:
    """The refund waits for the step that takes the delivery in, and sees it."""

    async def body(setup: Setup) -> None:
        shipment = await shipment_of_session(setup)
        now = setup.clock[0]
        change = State(ShipmentEventKind.DELIVERED, now)
        answers: list[object] = []

        async def turns_up(conn: Connection) -> None:
            outcome = await preview_correction(conn, shipment, change, ACTOR, now)
            assert isinstance(outcome, Outcome)
            shown = shown_as(outcome)
            await correct(
                conn, shipment.id, change, "it called", shown, ACTOR, now, setup.rng
            )

        async def refunds(conn: Connection) -> None:
            answers.append(
                await refund_undelivered(
                    conn,
                    shipment.id,
                    TrackingStatus.LOST,
                    RefundReason.LOST,
                    ACTOR,
                    now,
                    setup.rng,
                )
            )

        await second_waits(setup.url, turns_up, refunds)
        assert answers == [NotUndelivered(TrackingStatus.DELIVERED)]
        assert await _refunds(setup) == []

    _with_parcel(database_url, "LOST", body)


def test_two_people_confirming_at_once_refund_it_once(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        shipment = await shipment_of_session(setup)
        answers: list[object] = []

        async def refunds(conn: Connection) -> None:
            answers.append(
                await refund_undelivered(
                    conn,
                    shipment.id,
                    TrackingStatus.LOST,
                    RefundReason.LOST,
                    ACTOR,
                    setup.clock[0],
                    setup.rng,
                )
            )

        await second_waits(setup.url, refunds, refunds)
        assert isinstance(answers[0], RefundMade)
        assert answers[1] == NothingLeft()
        assert len(await _refunds(setup)) == 1

    _with_parcel(database_url, "LOST", body)
