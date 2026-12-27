"""The labels at the fake carrier, with what it said of each and may still say."""

from dataclasses import dataclass

from postgresql_kit.rows import fetch_all

from mor.db.connect import Connection
from mor.dev_vendors.carrier import SCRIPTS, Script
from mor.ids import TrackingNumber


@dataclass(frozen=True, kw_only=True)
class FakeLabel:
    """A label at the fake, with the steps it released."""

    tracking_number: TrackingNumber
    flavour: str
    account: str
    script: str
    released: list[int]
    ours: bool  # a shipment of ours keeps it


def script_of(label: FakeLabel) -> Script:
    for script in SCRIPTS:
        if script == label.script:
            return script
    raise AssertionError(f"unknown script: {label}")


def unreleased(label: FakeLabel) -> list[int]:
    steps: list[int] = []
    for step in range(len(SCRIPTS[script_of(label)])):
        if step not in label.released:
            steps.append(step)
    return steps


async def live_labels(conn: Connection) -> list[FakeLabel]:
    """Every label at the fake, ours or not (an extra label, one whose booking
    answer was lost, a cancelled one): but one parcel goes by one label, so not
    while the carrier has it under another."""
    return await fetch_all(
        conn,
        """
        SELECT c.tracking_number, c.flavour::text AS flavour, c.account,
               c.script::text AS script,
               array(SELECT e.step FROM fake_vendor.carrier_track_event e
                     WHERE e.tracking_number = c.tracking_number
                     ORDER BY e.step) AS released,
               EXISTS (SELECT 1 FROM shipment s
                       WHERE s.tracking_number = c.tracking_number) AS ours
        FROM fake_vendor.carrier_shipment c
        WHERE c.state = 'cancelled' OR NOT EXISTS (
          SELECT 1 FROM fake_vendor.carrier_shipment other
          JOIN fake_vendor.carrier_track_event e
            ON e.tracking_number = other.tracking_number
          WHERE other.reference = c.reference AND other.state = 'live'
            AND other.tracking_number <> c.tracking_number)
        ORDER BY c.tracking_number
        """,
        {},
        FakeLabel,
    )


async def labels_with_news(conn: Connection) -> list[FakeLabel]:
    found: list[FakeLabel] = []
    for label in await live_labels(conn):
        if unreleased(label):
            found.append(label)
    return found
