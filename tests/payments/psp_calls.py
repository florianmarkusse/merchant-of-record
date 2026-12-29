"""What the tests of the fake PSP through our port share: a payment made there, and
what happens at the PSP without us."""

import httpx2

from mor.ids import PspIdempotencyKey, PspPaymentId
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.psp import registry
from mor.psp.port import (
    PaymentMethod,
    PaymentRequest,
    ProviderPayment,
    RefundRequest,
    RefundResult,
)
from tests.helpers import ENV
from tests.payments.support import Setup


PAID = Money(5000, Currency.SGD)


def sgd(amount_minor: int) -> Money:
    return Money(amount_minor, Currency.SGD)


async def payment(
    setup: Setup, amount: Money = PAID, method: PaymentMethod = PaymentMethod.CARD
) -> PspPaymentId:
    """A payment the buyer still has to approve."""
    made = await registry.create_payment(
        setup.wired.http,
        ENV,
        setup.shop.account,
        PaymentRequest(
            reference="not-an-attempt",
            amount=amount,
            method=method,
            return_url="http://mor/back",
            idempotency_key=PspIdempotencyKey("payment-1"),
        ),
    )
    assert isinstance(made, ProviderPayment), made
    return made.provider_payment_id


async def captured(
    setup: Setup, amount: Money = PAID, method: PaymentMethod = PaymentMethod.CARD
) -> PspPaymentId:
    payment_id = await payment(setup, amount, method)
    await tell(setup, f"payments/{payment_id}/release", {"outcome": "paid"})
    return payment_id


async def ask_refund(
    setup: Setup, payment_id: PspPaymentId, amount: Money = PAID, key: str = "key-1"
) -> RefundResult:
    return await registry.create_refund(
        setup.wired.http,
        ENV,
        setup.shop.account,
        RefundRequest(
            reference="refund-1",
            provider_payment_id=payment_id,
            amount=amount,
            idempotency_key=PspIdempotencyKey(key),
        ),
    )


async def tell(setup: Setup, path: str, body: dict[str, str | int]) -> None:
    """What happens at the PSP without us."""
    told = await setup.wired.control.post(
        f"{setup.shop.account.base_url}/{path}", json=body
    )
    assert told.status_code in (200, 201), told.text


async def script(setup: Setup, operation: str, fault: str) -> None:
    scripted = await setup.wired.control.post(
        "http://mor/_fake/psp/faults",
        json={
            "account": setup.shop.account.name,
            "operation": operation,
            "fault": fault,
        },
    )
    assert scripted.status_code == 204, scripted.text


async def psp_sends_again(control: httpx2.AsyncClient, *, everything: bool) -> None:
    """The PSP sends its events again: all, or those it could not deliver."""
    response = await control.post(
        "http://mor/_fake/psp/acct/events/redeliver", json={"all": everything}
    )
    assert response.status_code == 200, response.text
