"""A person puts a shipment's status right (docs/design-shipments.md §7,
Corrections), through the staff page: what it shows first, what it writes, and
what the carrier's next event does to it."""

import asyncio
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import urlencode

from conventions_core.dates import rfc3339_seconds
from postgresql_kit.connection import transaction
from postgresql_kit.rows import fetch_all

from mor.carriers.port import ShipmentEventKind
from mor.carriers.records import CarrierTrackingMode
from mor.dates import parse_instant, utc_minute_text
from mor.db.connect import Connection, connect
from mor.ids import CarrierEventId, CorrectionNumber
from mor.orders.store import lock_order
from mor.public_ids import shipment_public_id
from mor.shipments.corrections import (
    Corrected,
    NotCorrectable,
    Outcome,
    correct,
    preview_correction,
    shown_as,
)
from mor.shipments.inbound import store_inbox
from mor.shipments.records import (
    PollingState,
    Shipment,
    State,
    TrackingStatus,
)
from mor.shipments.store import read_shipment
from tests.flow.correction_actions import correct_as_shown
from tests.helpers import count_rows
from tests.payments.support import (
    ACTOR,
    FAT_SALE_KEYED,
    SG_ADDRESS,
    Setup,
    drain,
    with_setup,
)
from tests.races import second_waits
from tests.shipments.support import (
    Carrier,
    fat_body,
    labelled_shipment,
    make_carrier,
    shipment_of_session,
)


SAME_SITE = {"origin": "http://mor"}
KIND = ShipmentEventKind


def _page(shipment: Shipment) -> str:
    return f"http://mor/staff/shipments/{shipment_public_id(shipment.id)}"


async def _release(
    setup: Setup, carrier: Carrier, shipment: Shipment, **extra: object
) -> None:
    released = await setup.wired.control.post(
        f"{carrier.base}/events/release",
        json={"tracking_number": shipment.tracking_number, **extra},
    )
    assert released.status_code == 200, released.text
    await drain(setup)


async def _shown(setup: Setup, shipment: Shipment, **fields: str) -> dict[str, str]:
    """The confirmation form of a correction's preview, as a browser sends it."""
    page = await setup.wired.control.get(
        f"{_page(shipment)}/correct?{urlencode(fields)}"
    )
    assert page.status_code == 200, page.headers.get("location", page.text)
    sent: dict[str, str] = {}
    for name, value in re.findall(
        r'<input type="hidden" name="(\w+)" value="([^"]*)"', page.text
    ):
        sent[name] = value
    return sent


async def _confirm(setup: Setup, shipment: Shipment, sent: dict[str, str]) -> str:
    """The note the page comes back with."""
    answer = await setup.wired.control.post(
        f"{_page(shipment)}/correct",
        data=sent | {"reason": "the carrier called"},
        headers=SAME_SITE,
    )
    assert answer.status_code == 303, answer.text
    return answer.headers["location"].partition("?note=")[2].replace("+", " ")


async def _correct(setup: Setup, shipment: Shipment, **fields: str) -> None:
    sent = await _shown(setup, shipment, **fields)
    assert "made" in await _confirm(setup, shipment, sent)


@dataclass(frozen=True, kw_only=True)
class _Milestone:
    milestone: str
    number: int
    occurred_at: datetime | None
    correction_number: int | None


async def _milestones(setup: Setup) -> list[_Milestone]:
    async with await connect(setup.url) as conn:
        return await fetch_all(
            conn,
            "SELECT milestone::text AS milestone, number, occurred_at,"
            " correction_number FROM shipment_milestone ORDER BY shipment_id, place",
            {},
            _Milestone,
        )


@dataclass(frozen=True)
class _Sent:
    message_type: str


async def _facts_of_people(setup: Setup) -> list[str]:
    async with await connect(setup.url) as conn:
        rows = await fetch_all(
            conn,
            "SELECT message_type::text AS message_type FROM outbox"
            " WHERE actor_id = 'staff-shipments-page' ORDER BY seq",
            {},
            _Sent,
        )
    return [row.message_type for row in rows]


@dataclass(frozen=True)
class _EventId:
    carrier_event_id: CarrierEventId


async def _event_id(setup: Setup, kind: ShipmentEventKind) -> CarrierEventId:
    async with await connect(setup.url) as conn:
        rows = await fetch_all(
            conn,
            "SELECT carrier_event_id FROM shipment_event WHERE kind = %(kind)s"
            " ORDER BY shipment_id, carrier_event_id",
            {"kind": kind},
            _EventId,
        )
    assert len(rows) == 1
    return rows[0].carrier_event_id


def test_a_stated_delivery_opens_the_return_window_from_its_date(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        setup.clock[0] += timedelta(days=2)
        await _release(setup, carrier, shipment)
        setup.clock[0] += timedelta(days=5)
        delivered_at = (setup.clock[0] - timedelta(days=1)).replace(
            second=0, microsecond=0
        )
        sent = await _shown(
            setup,
            shipment,
            action="state",
            kind="delivered",
            occurred_at=utc_minute_text(delivered_at),
        )
        before = await shipment_of_session(setup)
        assert before.tracking_status == TrackingStatus.PICKED_UP  # only shown
        assert await _confirm(setup, shipment, sent) == "correction 1 made"

        after = await shipment_of_session(setup)
        assert after.tracking_status == TrackingStatus.DELIVERED
        assert after.return_window_ends_at == delivered_at + timedelta(days=15)
        assert (await _milestones(setup))[-1] == _Milestone(
            milestone="delivered",
            number=1,
            occurred_at=delivered_at,
            correction_number=1,
        )
        assert await _facts_of_people(setup) == ["shipment_delivered"]

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_disregarded_delivery_is_withdrawn_and_the_next_one_counts(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        setup.clock[0] += timedelta(hours=1)
        await _release(setup, carrier, shipment, all=True)
        wrong = await _event_id(setup, KIND.DELIVERED)
        setup.clock[0] += timedelta(hours=1)
        corrected_at = setup.clock[0]
        await _correct(setup, shipment, action="disregard", carrier_event_id=wrong)
        after = await shipment_of_session(setup)
        assert after.tracking_status == TrackingStatus.IN_TRANSIT
        assert after.return_window_ends_at is None
        assert (await _milestones(setup))[-1] == _Milestone(
            milestone="delivery_withdrawn",
            number=1,
            occurred_at=corrected_at,
            correction_number=1,
        )

        # The carrier's next delivery is an event of its own.
        setup.clock[0] += timedelta(hours=1)
        assert shipment.tracking_number is not None
        occurred_at = rfc3339_seconds(setup.clock[0])
        async with await connect(setup.url) as conn, transaction(conn):
            await store_inbox(
                conn,
                carrier.id,
                CarrierTrackingMode.PUSH_FAT,
                fat_body(
                    CarrierEventId("TE-NEXT"),
                    shipment.tracking_number,
                    "delivered",
                    occurred_at,
                ),
                setup.clock[0],
                setup.rng,
            )
        await drain(setup)
        again = await shipment_of_session(setup)
        assert again.tracking_status == TrackingStatus.DELIVERED
        last = (await _milestones(setup))[-1]
        assert last == _Milestone(
            milestone="delivered",
            number=2,
            occurred_at=parse_instant(occurred_at),
            correction_number=None,
        )

        # Counted again, the first changes nothing: the later one stands.
        reached = await _milestones(setup)
        await _correct(setup, shipment, action="count_again", carrier_event_id=wrong)
        assert await shipment_of_session(setup) == again
        assert await _milestones(setup) == reached

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_return_corrected_away_shows_the_delivery_again_and_is_polled(
    database_url: str,
) -> None:
    """`returned` ends the polling for good, unless a person says it was wrong."""

    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.POLL)
        shipment = await labelled_shipment(setup)
        setup.clock[0] += timedelta(days=1)
        await _release(setup, carrier, shipment, all=True)
        setup.clock[0] += timedelta(days=1)
        await drain(setup)
        over = await shipment_of_session(setup)
        assert over.tracking_status == TrackingStatus.RETURNED
        assert over.polling_state == PollingState.OVER

        delivered_at = (setup.clock[0] - timedelta(days=1)).replace(
            second=0, microsecond=0
        )
        await _correct(
            setup,
            shipment,
            action="state",
            kind="delivered",
            occurred_at=utc_minute_text(delivered_at),
        )
        await drain(setup)
        still = await shipment_of_session(setup)
        assert still.tracking_status == TrackingStatus.RETURNED
        assert still.polling_state == PollingState.OVER

        corrected_at = setup.clock[0]
        wrong = await _event_id(setup, KIND.RETURNED)
        await _correct(setup, shipment, action="disregard", carrier_event_id=wrong)
        after = await shipment_of_session(setup)
        assert after.tracking_status == TrackingStatus.DELIVERED
        assert after.polling_state == PollingState.POLLING
        assert (await _milestones(setup))[-2:] == [
            _Milestone(
                milestone="return_withdrawn",
                number=1,
                occurred_at=corrected_at,
                correction_number=2,
            ),
            _Milestone(
                milestone="delivered",
                number=1,
                occurred_at=delivered_at,
                correction_number=2,
            ),
        ]
        shown = await setup.wired.control.get(_page(shipment))
        assert "return withdrawn" in shown.text

        assert after.return_window_ends_at is not None
        setup.clock[0] = after.return_window_ends_at
        await drain(setup)
        assert (await shipment_of_session(setup)).polling_state == PollingState.OVER

    buyer = SG_ADDRESS | {"line1": f"RETURN {SG_ADDRESS['line1']}"}
    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body, buyer=buyer))


def test_a_stopped_parcel_stated_as_delivered_long_ago_is_polled_to_its_end(
    database_url: str,
) -> None:
    """The payout waits for `over`: left `stopped`, its money never came free."""

    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.POLL)
        shipment = await labelled_shipment(setup)
        delivered_at = setup.clock[0] + timedelta(days=3)
        for _ in range(60):
            setup.clock[0] += timedelta(days=1)
            await drain(setup)
        stopped = await shipment_of_session(setup)
        assert stopped.polling_state == PollingState.STOPPED
        await _correct(
            setup,
            shipment,
            action="state",
            kind="delivered",
            occurred_at=utc_minute_text(delivered_at),
        )
        await drain(setup)
        assert (await shipment_of_session(setup)).polling_state == PollingState.OVER

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_correction_does_not_wait_for_a_step_that_holds_the_order(
    database_url: str,
) -> None:
    """A step that changes both takes the order first, then the shipment, so one that
    holds the shipment may never wait for the order. It did: the correction updates its
    shipment twice, and PostgreSQL checks the foreign keys of a row version made in the
    same transaction again, which locks the order."""

    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.POLL)
        shipment = await labelled_shipment(setup)
        for _ in range(60):
            setup.clock[0] += timedelta(days=1)
            await drain(setup)
        now = setup.clock[0]
        async with (
            await connect(setup.url) as step,
            await connect(setup.url) as person,
        ):
            await person.execute("SET lock_timeout = '5s'")
            async with transaction(step):
                assert await lock_order(step, shipment.order_id) is not None
                change = State(KIND.DELIVERED, now)
                await correct_as_shown(person, shipment.id, change, now, setup.rng)
        corrected = await shipment_of_session(setup)
        assert corrected.tracking_status == TrackingStatus.DELIVERED
        assert corrected.polling_state == PollingState.POLLING

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_form_sent_twice_or_after_other_news_corrects_nothing(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        setup.clock[0] += timedelta(hours=1)
        lost = {
            "action": "state",
            "kind": "lost",
            "occurred_at": utc_minute_text(setup.clock[0]),
        }
        old = await _shown(setup, shipment, **lost)
        await _release(setup, carrier, shipment)
        assert "look again" in await _confirm(setup, shipment, old)

        seen = await _shown(setup, shipment, **lost)
        assert await _confirm(setup, shipment, seen) == "correction 1 made"
        assert "look again" in await _confirm(setup, shipment, seen)
        rows = await count_rows(setup.url, "SELECT count(*) FROM shipment_correction")
        assert rows == 1

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_what_cannot_be_corrected_is_refused_with_its_reason(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        setup.clock[0] += timedelta(hours=1)
        await _release(setup, carrier, shipment)
        event = await _event_id(setup, KIND.PICKED_UP)
        now = setup.clock[0]
        refused = (
            ({"action": "disregard", "carrier_event_id": "TE-NONE"}, "no such event"),
            ({"action": "disregard", "stated_number": "1"}, "no such event"),
            ({"action": "count_again", "carrier_event_id": event}, "counts already"),
            ({"action": "disregard"}, "say what happened"),
            (
                {
                    "action": "state",
                    "kind": "other",
                    "occurred_at": utc_minute_text(now),
                },
                "say what happened",
            ),
            (
                {"action": "state", "kind": "lost", "occurred_at": "yesterday"},
                "say what happened",
            ),
            (
                {
                    "action": "state",
                    "kind": "delivered",
                    "occurred_at": utc_minute_text(now + timedelta(minutes=1)),
                },
                "not come yet",
            ),
            (
                {
                    "action": "state",
                    "kind": "delivered",
                    "occurred_at": utc_minute_text(now - timedelta(days=365)),
                },
                "before the shipment was made",
            ),
        )
        for fields, said in refused:
            answer = await setup.wired.control.get(
                f"{_page(shipment)}/correct?{urlencode(fields)}"
            )
            assert answer.status_code == 303, fields
            assert said in answer.headers["location"].replace("+", " "), fields

        sent = await _shown(setup, shipment, action="disregard", carrier_event_id=event)
        blank = await setup.wired.control.post(
            f"{_page(shipment)}/correct",
            data=sent | {"reason": "  "},
            headers=SAME_SITE,
        )
        assert "say why" in blank.headers["location"].replace("+", " ")
        elsewhere = await setup.wired.control.post(
            f"{_page(shipment)}/correct",
            data=sent | {"reason": "x"},
            headers={"origin": "http://elsewhere"},
        )
        assert elsewhere.status_code == 403
        assert "made" in await _confirm(setup, shipment, sent)
        again = await setup.wired.control.get(
            f"{_page(shipment)}/correct?"
            + urlencode({"action": "disregard", "carrier_event_id": event})
        )
        assert "disregarded already" in again.headers["location"].replace("+", " ")

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_the_page_shows_each_event_with_the_bytes_it_came_from(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        carrier = await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        assert shipment.tracking_number is not None
        async with await connect(setup.url) as conn, transaction(conn):
            await store_inbox(
                conn,
                carrier.id,
                CarrierTrackingMode.PUSH_FAT,
                fat_body(
                    CarrierEventId("TE-9"), shipment.tracking_number, "<b>new</b>"
                ),
                setup.clock[0],
                setup.rng,
            )
        await drain(setup)
        page = (await setup.wired.control.get(_page(shipment))).text
        assert "<td>TE-9</td><td>other</td><td>&lt;b&gt;new&lt;/b&gt;</td>" in page
        assert '"id": "TE-9"' in page
        assert "<b>new" not in page
        listing = await setup.wired.control.get("http://mor/staff/shipments")
        assert _page(shipment).removeprefix("http://mor") in listing.text
        unknown = await setup.wired.control.get(
            f"http://mor/staff/shipments/shp_{'0' * 32}"
        )
        assert unknown.status_code == 404

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_correction_made_as_another_is_waits_and_is_refused(
    database_url: str,
) -> None:
    """Both were shown the same shipment; the second waits on the lock and then
    sees that it is not as shown."""

    async def body(setup: Setup) -> None:
        await make_carrier(setup, CarrierTrackingMode.PUSH_FAT)
        shipment = await labelled_shipment(setup)
        now = setup.clock[0]
        answers: list[Corrected | NotCorrectable] = []

        async def state(conn: Connection, kind: ShipmentEventKind, shown: str) -> None:
            answers.append(
                await correct(
                    conn,
                    shipment.id,
                    State(kind, now),
                    "it called",
                    shown,
                    ACTOR,
                    now,
                    setup.rng,
                )
            )

        shown: list[str] = []
        async with await connect(setup.url) as conn:
            for kind in (KIND.DELIVERED, KIND.LOST):
                outcome = await preview_correction(
                    conn, shipment, State(kind, now), ACTOR, now
                )
                assert isinstance(outcome, Outcome)
                shown.append(shown_as(outcome))
        await second_waits(
            setup.url,
            lambda conn: state(conn, KIND.DELIVERED, shown[0]),
            lambda conn: state(conn, KIND.LOST, shown[1]),
        )
        assert answers == [
            Corrected(CorrectionNumber(1)),
            NotCorrectable("outcome_changed"),
        ]
        async with await connect(setup.url) as conn:
            after = await read_shipment(conn, shipment.id)
        assert after is not None
        assert after.tracking_status == TrackingStatus.DELIVERED

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))
