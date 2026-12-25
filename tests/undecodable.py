"""A stored body its decoder cannot read, seen from outside: the delivery
that fails with it and the rows its step must not leave. Each inbox's own
tests store the body (`mor.vendor_inbox`)."""

from dataclasses import dataclass

from postgresql_kit.rows import fetch_all, one_value

from mor.db.connect import connect
from mor.ids import BankInboxId, CarrierInboxId, CarrierInvoiceInboxId, PspInboxId
from mor.messaging.routing import ConsumerName
from mor.vendor_inbox import UndecodableKind


@dataclass(frozen=True)
class _FailedDelivery:
    last_error: str


async def rows_written(url: str, consumer: ConsumerName) -> int:
    """What decoding writes, in every inbox's tables: the facts `consumer`
    appended, and the rows for events, settlements, bank entries and carrier
    invoices."""
    async with await connect(url) as conn:
        return await one_value(
            conn,
            """
            SELECT (SELECT count(*) FROM outbox WHERE actor_id = %(consumer)s)
                 + (SELECT count(*) FROM psp_event_unmatched)
                 + (SELECT count(*) FROM settlement_payout)
                 + (SELECT count(*) FROM settlement_line)
                 + (SELECT count(*) FROM carrier_event_unmatched)
                 + (SELECT count(*) FROM bank_entry)
                 + (SELECT count(*) FROM bank_balance_shown)
                 + (SELECT count(*) FROM carrier_invoice)
                 + (SELECT count(*) FROM carrier_invoice_conflict)
            """,
            {"consumer": consumer.value},
            int,
        )


async def assert_failed_undecodable(
    url: str,
    consumer: ConsumerName,
    kind: UndecodableKind,
    inbox_id: PspInboxId | CarrierInboxId | BankInboxId | CarrierInvoiceInboxId,
) -> None:
    """One delivery of `consumer` waits to be tried again, and its error
    names the exception, the kind and the inbox row."""
    async with await connect(url) as conn:
        failed = await fetch_all(
            conn,
            """
            SELECT last_error FROM outbox_delivery
            WHERE consumer = %(consumer)s AND handled_at IS NULL
              AND last_error IS NOT NULL
            ORDER BY seq
            """,
            {"consumer": consumer},
            _FailedDelivery,
        )
    assert len(failed) == 1, failed
    error = failed[0].last_error
    assert error.startswith("UndecodableInbox("), error
    assert repr(kind) in error, error
    assert str(inbox_id) in error, error
