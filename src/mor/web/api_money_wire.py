"""An amount as the merchant API shows it."""

import msgspec

from mor.money.amount import Money
from mor.money.currency import Currency


class MoneyOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    amount_minor: int
    currency: Currency


def money_out(money: Money) -> MoneyOut:
    return MoneyOut(money.amount_minor, money.currency)
