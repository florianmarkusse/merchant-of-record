"""Returns in the database (docs/design-refunds.md §8). Persistence functions take the
connection first and never commit."""

import random
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from postgresql_kit.rows import fetch_all, has_row, one_row, one_value

from mor.audit import Actor
from mor.db.connect import Connection
from mor.ids import (
    MarketLoadId,
    MerchantReturnChoiceId,
    OrderId,
    ReturnRequestId,
    new_uuid7,
)
from mor.refunds.records import RefundReason
from mor.returns.records import (
    LockedReturn,
    ReturnReason,
    ReturnRequest,
    ReturnState,
    ReturnUnits,
)


@dataclass(frozen=True, kw_only=True)
class _ReturnRow:
    id: ReturnRequestId
    order_id: OrderId
    number: int
    reason: RefundReason
    explanation: str
    state: ReturnState
    market_load_id: MarketLoadId
    choice_id: MerchantReturnChoiceId | None
    goes_back: bool
    answer_due_at: datetime | None
    closes_at: datetime | None
    requested_at: datetime
    rejected_because: str | None


def return_reason(reason: RefundReason) -> ReturnReason:
    match reason:
        case (
            RefundReason.WITHDRAWAL
            | RefundReason.DEFECTIVE
            | RefundReason.NOT_AS_DESCRIBED
        ):
            return reason
        case (
            RefundReason.CANCELLED
            | RefundReason.OUT_OF_STOCK
            | RefundReason.LOST
            | RefundReason.UNDELIVERABLE
            | RefundReason.SECOND_CAPTURE
        ):
            raise AssertionError(f"`return_request_reason` refuses {reason}")


def _return(row: _ReturnRow) -> ReturnRequest:
    return ReturnRequest(
        id=row.id,
        order_id=row.order_id,
        number=row.number,
        reason=return_reason(row.reason),
        explanation=row.explanation,
        state=row.state,
        market_load_id=row.market_load_id,
        choice_id=row.choice_id,
        goes_back=row.goes_back,
        answer_due_at=row.answer_due_at,
        closes_at=row.closes_at,
        requested_at=row.requested_at,
        rejected_because=row.rejected_because,
    )


_RETURN_COLUMNS = """
id, order_id, number, reason, explanation, state, market_load_id, choice_id,
goes_back, answer_due_at, closes_at, requested_at, rejected_because
"""


async def lock_return(conn: Connection, return_id: ReturnRequestId) -> LockedReturn:
    """Every caller holds an id a fact or a page named, and the order's lock where it
    reads or changes what of the order is returned. `FOR NO KEY UPDATE` for the reason
    `mor.orders.store.lock_order` gives: a return is never deleted, and its lines, its
    shipment and its refund are inserted under its order's lock."""
    row = await one_row(
        conn,
        f"""
        SELECT {_RETURN_COLUMNS}
        FROM return_request WHERE id = %(return_id)s FOR NO KEY UPDATE
        """,
        {"return_id": return_id},
        _ReturnRow,
    )
    return LockedReturn(_return(row))


async def order_returns(conn: Connection, order_id: OrderId) -> list[ReturnRequest]:
    """In their numbers' order."""
    rows = await fetch_all(
        conn,
        f"""
        SELECT {_RETURN_COLUMNS}
        FROM return_request WHERE order_id = %(order_id)s ORDER BY number
        """,
        {"order_id": order_id},
        _ReturnRow,
    )
    returns: list[ReturnRequest] = []
    for row in rows:
        returns.append(_return(row))
    return returns


async def order_of_return(conn: Connection, return_id: ReturnRequestId) -> OrderId:
    row = await one_row(
        conn,
        f"SELECT {_RETURN_COLUMNS} FROM return_request WHERE id = %(return_id)s",
        {"return_id": return_id},
        _ReturnRow,
    )
    return row.order_id


@dataclass(frozen=True, kw_only=True)
class NewReturn:
    """`decided_by`: who approved it at once; none for a claim, which waits."""

    order_id: OrderId
    number: int
    reason: ReturnReason
    explanation: str
    market_load_id: MarketLoadId
    choice_id: MerchantReturnChoiceId | None
    goes_back: bool
    answer_due_at: datetime | None
    asked_by: Actor
    decided_by: Actor | None


async def insert_return(
    conn: Connection,
    new: NewReturn,
    units: Sequence[ReturnUnits],
    now: datetime,
    rng: random.Random,
) -> ReturnRequestId:
    return_id = ReturnRequestId(new_uuid7(now, rng))
    decided_by = new.decided_by
    await conn.execute(
        """
        INSERT INTO return_request
          (id, order_id, number, reason, explanation, state, market_load_id,
           choice_id, goes_back, answer_due_at, actor_kind, actor_id, requested_at,
           decided_by_kind, decided_by_id, decided_at)
        VALUES (%(id)s, %(order_id)s, %(number)s, %(reason)s, %(explanation)s,
                %(state)s, %(load_id)s, %(choice_id)s, %(goes_back)s,
                %(answer_due_at)s, %(actor_kind)s, %(actor_id)s, %(now)s,
                %(decided_by_kind)s, %(decided_by_id)s, %(decided_at)s)
        """,
        {
            "id": return_id,
            "order_id": new.order_id,
            "number": new.number,
            "reason": new.reason,
            "explanation": new.explanation,
            "state": (
                ReturnState.REQUESTED if decided_by is None else ReturnState.APPROVED
            ),
            "load_id": new.market_load_id,
            "choice_id": new.choice_id,
            "goes_back": new.goes_back,
            "answer_due_at": new.answer_due_at,
            "actor_kind": new.asked_by.kind,
            "actor_id": new.asked_by.id,
            "now": now,
            "decided_by_kind": decided_by.kind if decided_by else None,
            "decided_by_id": decided_by.id if decided_by else None,
            "decided_at": now if decided_by else None,
        },
    )
    for wanted in units:
        await conn.execute(
            "INSERT INTO return_line (return_id, line_no, quantity)"
            " VALUES (%(return_id)s, %(line_no)s, %(quantity)s)",
            {
                "return_id": return_id,
                "line_no": wanted.line,
                "quantity": wanted.quantity,
            },
        )
    return return_id


@dataclass(frozen=True)
class _LineUnits:
    line_no: int
    quantity: int


def _units(rows: Sequence[_LineUnits]) -> list[ReturnUnits]:
    units: list[ReturnUnits] = []
    for row in rows:
        units.append(ReturnUnits(row.line_no, row.quantity))
    return units


async def return_units(
    conn: Connection, return_id: ReturnRequestId
) -> list[ReturnUnits]:
    return _units(
        await fetch_all(
            conn,
            """
            SELECT line_no, quantity FROM return_line
            WHERE return_id = %(return_id)s ORDER BY line_no
            """,
            {"return_id": return_id},
            _LineUnits,
        )
    )


async def units_in_open_returns(
    conn: Connection, order_id: OrderId
) -> list[ReturnUnits]:
    """Those asked back and neither refunded for it, refused nor closed. Under the
    order's lock, which every step that adds one takes."""
    return _units(
        await fetch_all(
            conn,
            """
            SELECT l.line_no, sum(l.quantity)::int AS quantity
            FROM return_line l JOIN return_request r ON r.id = l.return_id
            WHERE r.order_id = %(order_id)s AND r.state IN ('requested', 'approved')
              AND NOT EXISTS (SELECT 1 FROM refund f WHERE f.return_id = r.id)
            GROUP BY l.line_no ORDER BY l.line_no
            """,
            {"order_id": order_id},
            _LineUnits,
        )
    )


async def is_refunded(conn: Connection, return_id: ReturnRequestId) -> bool:
    return await has_row(
        conn,
        "SELECT 1 FROM refund WHERE return_id = %(return_id)s",
        {"return_id": return_id},
    )


async def gives_parts_back(conn: Connection, order_id: OrderId) -> bool:
    """Whether the account that took the order's payment refunds a part of it."""
    return await one_value(
        conn,
        """
        SELECT s.partial_refunds
        FROM order_ o
        JOIN payment_attempt a ON a.id = o.attempt_id
        JOIN psp_account s ON s.id = a.psp_account_id
        WHERE o.id = %(order_id)s
        """,
        {"order_id": order_id},
        bool,
    )


async def set_decided(
    conn: Connection,
    held: LockedReturn,
    rejected_because: str | None,
    actor: Actor,
    now: datetime,
) -> None:
    """Approved, or rejected for this reason."""
    await conn.execute(
        """
        UPDATE return_request
        SET state = %(state)s, rejected_because = %(because)s,
            decided_by_kind = %(actor_kind)s, decided_by_id = %(actor_id)s,
            decided_at = %(now)s
        WHERE id = %(return_id)s
        """,
        {
            "state": (
                ReturnState.APPROVED
                if rejected_because is None
                else ReturnState.REJECTED
            ),
            "because": rejected_because,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
            "now": now,
            "return_id": held.id,
        },
    )


async def set_open_until(
    conn: Connection, held: LockedReturn, closes_at: datetime
) -> None:
    """Approved, still or again, and to be sent by then."""
    await conn.execute(
        """
        UPDATE return_request SET state = %(approved)s, closes_at = %(closes_at)s
        WHERE id = %(return_id)s
        """,
        {
            "approved": ReturnState.APPROVED,
            "closes_at": closes_at,
            "return_id": held.id,
        },
    )


async def set_closed(conn: Connection, held: LockedReturn) -> None:
    await conn.execute(
        "UPDATE return_request SET state = %(closed)s WHERE id = %(return_id)s",
        {"closed": ReturnState.CLOSED, "return_id": held.id},
    )
