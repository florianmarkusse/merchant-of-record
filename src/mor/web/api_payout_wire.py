"""A merchant's balance and payouts as its API shows them (docs/design-payouts.md
§12)."""

from collections.abc import Sequence
from typing import Literal

import msgspec
from conventions_core.dates import iso_day, rfc3339_seconds

from mor.ids import PublicOrderId, PublicPayoutId
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.payouts.balance import CurrencyBalance
from mor.payouts.records import Hold, PayoutState
from mor.payouts.told import MovementKind, OrderPaid, PayoutTold
from mor.public_ids import order_public_id, payout_public_id
from mor.web.api_money_wire import MoneyOut, money_out


class CurrencyBalanceOut(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    held: MoneyOut  # of orders that are not safe to pay yet
    payable: MoneyOut  # below zero: the merchant owes us
    reserve: MoneyOut


class BalanceOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    object: str
    currencies: list[CurrencyBalanceOut]


def balance_out(balances: Sequence[CurrencyBalance], holds: Sequence[Hold]) -> bytes:
    """Every currency that has either, in the currencies' own order."""
    shown: list[CurrencyBalanceOut] = []
    for currency in Currency:
        held = 0
        payable = 0
        reserve = 0
        seen = False
        for balance in balances:
            if balance.currency == currency:
                seen = True
                held = balance.held_minor
                payable = balance.payable_minor
        for hold in holds:
            if hold.left.currency == currency:
                seen = True
                reserve += hold.left.amount_minor
        if seen:
            shown.append(
                CurrencyBalanceOut(
                    held=money_out(Money(held, currency)),
                    payable=money_out(Money(payable, currency)),
                    reserve=money_out(Money(reserve, currency)),
                )
            )
    return msgspec.json.encode(BalanceOut("balance", shown))


# `processing`: made up, and not at the merchant's bank yet. Our own steps in it may
# change without the API changing.
type PayoutStateOut = Literal["processing", "paid", "failed", "returned", "withdrawn"]


def _state_out(state: PayoutState) -> PayoutStateOut:
    match state:
        case (
            PayoutState.AWAITING_APPROVAL | PayoutState.FUNDING | PayoutState.INSTRUCTED
        ):
            return "processing"
        case PayoutState.PAID:
            return "paid"
        case PayoutState.FAILED:
            return "failed"
        case PayoutState.RETURNED:
            return "returned"
        case PayoutState.WITHDRAWN:
            return "withdrawn"


class MovementOut(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    type: MovementKind
    amount: MoneyOut  # below zero: a deduction
    created_at: str  # after the payout's: it counts in a later one


class PayoutOrderOut(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    order_id: PublicOrderId
    amounts: list[MoneyOut]  # what this payout paid for it
    movements: list[MovementOut]


class PayoutPartOut(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    """`orders` and `earlier` less `reserve`, converted, is `paid`."""

    orders: MoneyOut
    earlier: MoneyOut  # deductions from orders paid before, and what came back
    reserve: MoneyOut  # held back
    paid: MoneyOut


class PayoutOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    id: PublicPayoutId
    object: str
    month: str  # its first day
    state: PayoutStateOut
    amount: MoneyOut  # what we send
    transfer_fee: MoneyOut  # taken off already
    created_at: str
    updated_at: str
    parts: list[PayoutPartOut]  # one per currency of the balance
    orders: list[PayoutOrderOut]


class PayoutListIn(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The query of the list."""

    starting_after: str = ""


class PayoutListOut(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    object: str
    data: list[PayoutOut]
    has_more: bool  # ask again with `starting_after` the last one's id


def _order_shown(order: OrderPaid) -> PayoutOrderOut:
    movements: list[MovementOut] = []
    for each in order.movements:
        movements.append(
            MovementOut(
                type=each.kind,
                amount=money_out(each.amount),
                created_at=rfc3339_seconds(each.recorded_at),
            )
        )
    return PayoutOrderOut(
        order_id=order_public_id(order.order_id),
        amounts=[money_out(amount) for amount in order.amounts],
        movements=movements,
    )


def _payout_shown(payout: PayoutTold) -> PayoutOut:
    facts = payout.facts
    parts: list[PayoutPartOut] = []
    for part in payout.parts:
        parts.append(
            PayoutPartOut(
                orders=money_out(Money(part.orders_minor, part.currency)),
                earlier=money_out(Money(part.earlier_minor, part.currency)),
                reserve=money_out(Money(part.reserve_minor, part.currency)),
                paid=money_out(Money(part.paid_minor, facts.currency)),
            )
        )
    return PayoutOut(
        id=payout_public_id(facts.id),
        object="payout",
        month=iso_day(facts.month),
        state=_state_out(facts.state),
        amount=money_out(Money(facts.amount_minor, facts.currency)),
        transfer_fee=money_out(Money(facts.transfer_fee_minor, facts.currency)),
        created_at=rfc3339_seconds(facts.created_at),
        updated_at=rfc3339_seconds(facts.updated_at),
        parts=parts,
        orders=[_order_shown(order) for order in payout.orders],
    )


def payout_list_out(payouts: Sequence[PayoutTold], has_more: bool) -> bytes:
    return msgspec.json.encode(
        PayoutListOut(
            object="list",
            data=[_payout_shown(payout) for payout in payouts],
            has_more=has_more,
        )
    )
