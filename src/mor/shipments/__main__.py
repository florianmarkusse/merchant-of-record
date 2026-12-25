"""Run a changed rule again over every shipment with a label
(docs/design-shipments.md §7, A changed rule).

    uv run python -m mor.shipments rule-run      # what it would change
    uv run python -m mor.shipments rule-run --write --reason "…"

Without `--write` it only lists. With it each shipment is decided again under
its lock and changed in a transaction of its own: a run that was stopped is run
again, and does the rest. Run it once every worker runs the new rule, or one
still running the old goes on reading events with it.

Exit 1 when the rule cannot read a stored event any more: those shipments are
named, and left as they are.
"""

import argparse
import asyncio
import os
import random
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from conventions_core.dates import Clock, nato_minute
from postgresql_kit.connection import transaction

from mor.audit import Actor, ActorKind
from mor.config import load_settings
from mor.db.connect import Connection, connect
from mor.ids import ActorId, ShipmentId
from mor.public_ids import shipment_public_id
from mor.shipments.rule_run import (
    Changes,
    Unchanged,
    Unreadable,
    moves,
    rule_outcome,
    run_rule,
)
from mor.shipments.store import labelled_shipments, read_shipment


OPERATOR = Actor(ActorKind.STAFF, ActorId("cli"))


@dataclass(frozen=True, kw_only=True)
class RunTotals:
    shipments: int
    moved: int  # their status or return window changes
    only_read: int  # events read otherwise, nothing else changed
    unreadable: int


def _window(ends_at: datetime | None) -> str:
    return "none" if ends_at is None else nato_minute(ends_at)


def _describe(shipment_id: ShipmentId, changes: Changes) -> str:
    """One shipment's line, and one for each event read otherwise."""
    outcome = changes.outcome
    said: list[str] = []
    if outcome.status != outcome.status_before:
        said.append(f"{outcome.status_before} -> {outcome.status}")
    if outcome.window_ends_at != outcome.window_ends_at_before:
        before = _window(outcome.window_ends_at_before)
        said.append(f"return window {before} -> {_window(outcome.window_ends_at)}")
    for milestone in outcome.milestones:
        said.append(f"sends {milestone}")
    if outcome.polls_now:
        said.append("polled again")
    if not moves(outcome):
        said.insert(0, f"stays {outcome.status}")
    lines = [f"{shipment_public_id(shipment_id)}: {', '.join(said)}"]
    for reading in changes.readings:
        lines.append(
            f"    {reading.carrier_event_id} read as {reading.kind},"
            f" {nato_minute(reading.occurred_at)}"
        )
    return "\n".join(lines)


async def _look(
    conn: Connection, shipment_id: ShipmentId
) -> Changes | Unchanged | Unreadable:
    shipment = await read_shipment(conn, shipment_id)
    assert shipment is not None  # none is ever deleted
    return await rule_outcome(conn, shipment)


async def rule_run(
    conn: Connection,
    shipment_ids: Sequence[ShipmentId],
    reason: str | None,
    clock: Clock,
    rng: random.Random,
) -> RunTotals:
    """Prints each shipment the rule changes; none is changed without a
    `reason`."""
    moved = 0
    only_read = 0
    unreadable = 0
    for shipment_id in shipment_ids:
        if reason is None:
            found = await _look(conn, shipment_id)
        else:
            async with transaction(conn):
                found = await run_rule(
                    conn, shipment_id, reason, OPERATOR, clock(), rng
                )
        match found:
            case Unchanged():
                pass
            case Changes(outcome=outcome):
                print(_describe(shipment_id, found))
                if moves(outcome):
                    moved += 1
                else:
                    only_read += 1
            case Unreadable(inbox_id=inbox_id, detail=detail):
                unreadable += 1
                print(
                    f"{shipment_public_id(shipment_id)}: not readable any more,"
                    f" carrier_inbox {inbox_id}: {detail}",
                    file=sys.stderr,
                )
    return RunTotals(
        shipments=len(shipment_ids),
        moved=moved,
        only_read=only_read,
        unreadable=unreadable,
    )


async def _main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m mor.shipments")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("rule-run", help="run a changed rule again")
    run.add_argument("--write", action="store_true", help="change them, not only list")
    run.add_argument("--reason", default="", help="kept with each change")
    args = parser.parse_args(argv)
    reason: str = args.reason.strip()
    if args.write != bool(reason):
        parser.error("--write and --reason go together")
    settings = load_settings(os.environ)
    async with await connect(settings.database_url) as conn:
        totals = await rule_run(
            conn,
            await labelled_shipments(conn),
            reason if args.write else None,
            lambda: datetime.now(UTC),
            random.SystemRandom(),
        )
    print(
        f"{totals.shipments} shipments with a label: {totals.moved}"
        f" {'changed' if args.write else 'would change'}, {totals.only_read} with"
        f" events read otherwise and no change now, {totals.unreadable} not readable"
    )
    return 1 if totals.unreadable else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(sys.argv[1:])))
