"""Refunds at the fake PSP through our port (docs/design-refunds.md §10): what a
real PSP answers and reports, in every mode and with each fault."""

import asyncio
from dataclasses import replace

import pytest

from mor.db.connect import connect
from mor.ids import PspIdempotencyKey, PspPaymentId, PspRefundId
from mor.messaging.guard import DuplicateGuard
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.psp import registry
from mor.psp.accounts import read_psp_account
from mor.psp.port import (
    FoundRefunds,
    Page,
    PaymentMethod,
    PaymentRequest,
    ProviderPayment,
    ProviderRefund,
    RefundEvent,
    RefundEventKind,
    RefundRefusal,
    RefundRefused,
    RefundRequest,
    RefundResult,
    RefundStatus,
    StatusMode,
)
from mor.vendor_failures import OutcomeUnknown, Unavailable
from tests.helpers import ENV, count_rows
from tests.payments.support import FAT_SALE_KEYED, Setup, drain, with_setup


PAID = Money(5000, Currency.SGD)
PENDING = replace(FAT_SALE_KEYED, refunds="pending")
UNKEYED = replace(FAT_SALE_KEYED, guard=DuplicateGuard.NONE)


def _sgd(amount_minor: int) -> Money:
    return Money(amount_minor, Currency.SGD)


async def _payment(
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


async def _captured(
    setup: Setup, amount: Money = PAID, method: PaymentMethod = PaymentMethod.CARD
) -> PspPaymentId:
    payment_id = await _payment(setup, amount, method)
    await _tell(setup, f"payments/{payment_id}/release", {"outcome": "paid"})
    return payment_id


async def _tell(setup: Setup, path: str, body: dict[str, str | int]) -> None:
    """What happens at the PSP without us."""
    told = await setup.wired.control.post(
        f"{setup.shop.account.base_url}/{path}", json=body
    )
    assert told.status_code in (200, 201), told.text


async def _script(setup: Setup, operation: str, fault: str) -> None:
    scripted = await setup.wired.control.post(
        "http://mor/_fake/psp/faults",
        json={
            "account": setup.shop.account.name,
            "operation": operation,
            "fault": fault,
        },
    )
    assert scripted.status_code == 204, scripted.text


async def _refund(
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


async def _made(
    setup: Setup, payment_id: PspPaymentId, amount: Money = PAID, key: str = "key-1"
) -> ProviderRefund:
    refund = await _refund(setup, payment_id, amount, key)
    assert isinstance(refund, ProviderRefund), refund
    return refund


async def _found(setup: Setup) -> tuple[ProviderRefund, ...]:
    found = await registry.find_refunds(
        setup.wired.http, ENV, setup.shop.account, "refund-1"
    )
    assert isinstance(found, FoundRefunds), found
    return found.refunds


async def _news(setup: Setup, refund_id: PspRefundId) -> list[RefundEvent]:
    account = setup.shop.account
    page = await registry.fetch_refund_events(setup.wired.http, ENV, account, refund_id)
    assert isinstance(page, Page), page
    decoded = registry.decode_events(account, page.body)
    assert isinstance(decoded, tuple), decoded
    news: list[RefundEvent] = []
    for event in decoded:
        assert isinstance(event, RefundEvent), event
        news.append(event)
    return news


def test_a_refund_at_once_is_answered_found_and_reported(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        # The fake counts a rupiah in hundredths, and we do not.
        amount = Money(75_000, Currency.IDR)
        payment_id = await _captured(setup, amount)
        refund = await _made(setup, payment_id, amount)
        assert refund.status == RefundStatus.SUCCEEDED
        assert refund.amount == amount
        assert refund.provider_payment_id == payment_id
        assert await _found(setup) == (refund,)
        (event,) = await _news(setup, refund.provider_refund_id)
        assert event.kind == RefundEventKind.SUCCEEDED
        assert event.reference == "refund-1"
        assert event.amount == amount

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_a_pending_refund_succeeds_and_can_still_fail_later(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        payment_id = await _captured(setup)
        waiting = await _made(setup, payment_id)
        refund_id = waiting.provider_refund_id
        assert waiting.status == RefundStatus.PENDING
        assert await _news(setup, refund_id) == []

        await _tell(setup, f"refunds/{refund_id}/release", {"outcome": "succeeded"})
        await _tell(setup, f"refunds/{refund_id}/release", {"outcome": "failed"})
        kinds = [event.kind for event in await _news(setup, refund_id)]
        assert kinds == [RefundEventKind.SUCCEEDED, RefundEventKind.FAILED]
        (failed,) = await _found(setup)
        assert failed.status == RefundStatus.FAILED
        assert failed.failure is not None

        # It is over: no news can change it, and its money can go back again.
        again = await setup.wired.control.post(
            f"{setup.shop.account.base_url}/refunds/{refund_id}/release",
            json={"outcome": "succeeded"},
        )
        assert again.status_code == 409
        await _made(setup, payment_id, key="key-2")

    asyncio.run(with_setup(database_url, PENDING, body))


def test_parts_are_refunded_up_to_what_was_captured(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        payment_id = await _captured(setup)
        await _made(setup, payment_id, _sgd(3000), "key-1")
        assert await _refund(setup, payment_id, _sgd(2001), "key-2") == RefundRefused(
            RefundRefusal.AMOUNT_TOO_LARGE
        )
        await _made(setup, payment_id, _sgd(2000), "key-3")
        assert [refund.amount for refund in await _found(setup)] == [
            _sgd(3000),
            _sgd(2000),
        ]

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


def test_what_was_not_captured_or_only_goes_back_whole_is_refused(
    database_url: str,
) -> None:
    async def body(setup: Setup) -> None:
        payment_id = await _payment(setup)
        assert await _refund(setup, payment_id) == RefundRefused(
            RefundRefusal.NOT_CAPTURED
        )
        await _tell(setup, f"payments/{payment_id}/release", {"outcome": "paid"})
        assert await _refund(setup, payment_id, _sgd(4999)) == RefundRefused(
            RefundRefusal.PARTIAL_NOT_SUPPORTED
        )
        await _made(setup, payment_id)

    whole_only = replace(FAT_SALE_KEYED, partial_refunds=False)
    asyncio.run(with_setup(database_url, whole_only, body))


@pytest.mark.parametrize(
    ("guard", "refunds"),
    [(DuplicateGuard.VENDOR_CONSTRAINT, 1), (DuplicateGuard.NONE, 2)],
)
@pytest.mark.parametrize("fault", ["timeout_after_work", "fail_500_after_work"])
def test_a_refund_sent_again_after_a_lost_answer_follows_the_guard(
    database_url: str, guard: DuplicateGuard, refunds: int, fault: str
) -> None:
    async def body(setup: Setup) -> None:
        async with await connect(setup.url) as conn:
            account = await read_psp_account(conn, setup.shop.account.id)
        assert account is not None and account.refund_guard == guard
        payment_id = await _captured(setup)
        await _script(setup, "refund", fault)
        lost = await _refund(setup, payment_id, _sgd(1000))
        assert isinstance(lost, OutcomeUnknown), lost
        assert len(await _found(setup)) == 1, "the work was done"
        await _made(setup, payment_id, _sgd(1000))
        assert len(await _found(setup)) == refunds

    asyncio.run(with_setup(database_url, replace(FAT_SALE_KEYED, guard=guard), body))


def test_a_refund_that_never_reached_the_psp_made_nothing(database_url: str) -> None:
    async def body(setup: Setup) -> None:
        payment_id = await _captured(setup)
        setup.wired.network.refuse_next = 1
        assert isinstance(await _refund(setup, payment_id), Unavailable)
        await _script(setup, "refund", "fail_500")
        assert isinstance(await _refund(setup, payment_id), OutcomeUnknown)
        assert await _found(setup) == ()

    asyncio.run(with_setup(database_url, UNKEYED, body))


@pytest.mark.parametrize(
    ("method", "status"),
    [
        (PaymentMethod.CARD, RefundStatus.PENDING),
        (PaymentMethod.QR, RefundStatus.FAILED),
    ],
)
def test_a_balance_too_short_holds_a_card_refund_and_fails_a_qr_one(
    database_url: str, method: PaymentMethod, status: RefundStatus
) -> None:
    async def body(setup: Setup) -> None:
        payment_id = await _captured(setup, method=method)
        await _script(setup, "refund", "balance_short")
        refund = await _made(setup, payment_id)
        assert refund.status == status
        assert (refund.failure is not None) == (status == RefundStatus.FAILED)

    asyncio.run(with_setup(database_url, FAT_SALE_KEYED, body))


@pytest.mark.parametrize("mode", [StatusMode.PUSH_FAT, StatusMode.PUSH_THIN])
def test_a_refund_made_on_the_dashboard_is_kept_once_for_a_person(
    database_url: str, mode: StatusMode
) -> None:
    async def body(setup: Setup) -> None:
        payment_id = await _captured(setup)
        await drain(setup)
        unmatched = "SELECT count(*) FROM psp_event_unmatched"
        before = await count_rows(setup.url, unmatched)
        await _tell(
            setup, f"payments/{payment_id}/dashboard-refund", {"amount_minor": 700}
        )
        resent = await setup.wired.control.post(
            f"{setup.shop.account.base_url}/events/redeliver", json={"all": True}
        )
        assert resent.status_code == 200, resent.text
        await drain(setup)
        assert await count_rows(setup.url, unmatched) == before + 1
        page = await setup.wired.control.get(
            f"http://mor/staff/settlement/{setup.shop.account.id}"
        )
        assert "rfd_" in page.text

    asyncio.run(
        with_setup(database_url, replace(FAT_SALE_KEYED, status_mode=mode), body)
    )
