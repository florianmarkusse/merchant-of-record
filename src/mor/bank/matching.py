"""What each bank entry is (docs/design-payments.md §7, the bank statement;
docs/design-payouts.md §10):

    bank_entry_match (on a new entry, on a PSP payout reported, and once a rail told us
        its id of something): under the bank account's row lock, every unmatched entry
        against every PSP payout paid out to it and every transfer and conversion that a
        rail made from it; a pair by `mor.bank.entries.pairs` is matched and booked
    a person, on the staff page: an entry no rule matched is linked to one of
        `mor.bank.review.linkable`, booked the same way, also to a carrier whose bill
        it paid; any other entry or a flagged payout gets a note, booking nothing

Both sides may come first: each one's fact runs the match again, and two
runs serialize on the bank account's lock. An entry is matched once, and so is each side
of what it may be, by `bank_match`'s keys.

Persistence functions take the connection first and never commit.
"""

import random
import uuid
from dataclasses import dataclass
from datetime import date, datetime

from messaging_kit.outcome import Applied, ConsumerOutcome, Stale
from postgresql_kit.rows import fetch_all, has_row, maybe_value, one_row

from mor.audit import Actor, ActorKind
from mor.bank.entries import (
    Carrier,
    Conversion,
    Expected,
    Linkable,
    PspPayout,
    Transfer,
    UnmatchedEntry,
    match_entry,
    pairs,
    side_of,
    tokens,
)
from mor.bank.port import BankSide
from mor.bank.review import linkable
from mor.db.connect import Connection
from mor.ids import (
    ActorId,
    BankAccountId,
    BankEntryId,
    BankTransactionId,
    CarrierCode,
    MerchantId,
    MerchantPayoutId,
    PayoutConversionId,
    PayoutInstructionId,
    PspAccountId,
    PspPayoutId,
    RailAccountId,
    RailConversionId,
    RailTransferId,
    SettlementPayoutId,
)
from mor.ledger.account import (
    Account,
    CarrierPayable,
    FundsInTransit,
    MerchantPayoutInTransit,
    PayoutInTransit,
)
from mor.ledger.store import record_entry
from mor.messaging.facts import BankShowedConversionV1, BankShowedTransferV1
from mor.messaging.store import append_fact
from mor.money.amount import Money
from mor.money.currency import Currency


MATCHER = Actor(ActorKind.SYSTEM, ActorId("bank_entry_match"))


@dataclass(frozen=True)
class LockedBankAccount:
    id: BankAccountId
    currency: Currency


async def lock_bank_account(
    conn: Connection, account_id: BankAccountId
) -> LockedBankAccount:
    return await one_row(
        conn,
        "SELECT id, currency FROM bank_account WHERE id = %(account)s FOR UPDATE",
        {"account": account_id},
        LockedBankAccount,
    )


async def destination_of(
    conn: Connection, payout_id: SettlementPayoutId
) -> BankAccountId | None:
    """The bank account a payout was paid out to, if its PSP account names
    one for its currency."""
    found = await maybe_value(
        conn,
        """
        SELECT d.bank_account_id
        FROM settlement_payout p
        JOIN psp_payout_destination d
          ON d.psp_account_id = p.account_id AND d.currency = p.currency
        WHERE p.id = %(payout)s
        """,
        {"payout": payout_id},
        uuid.UUID,
    )
    return None if found is None else BankAccountId(found)


# --- what is unmatched --------------------------------------------------------------


@dataclass(frozen=True)
class _Entry:
    entry_id: BankEntryId
    amount_minor: int
    remittance: str


async def _unmatched_entries(
    conn: Connection, account_id: BankAccountId
) -> list[UnmatchedEntry]:
    rows = await fetch_all(
        conn,
        """
        SELECT e.id AS entry_id, e.amount_minor, e.remittance
        FROM bank_entry e
        WHERE e.bank_account_id = %(account_id)s
          AND NOT EXISTS (SELECT 1 FROM bank_match m WHERE m.entry_id = e.id)
        ORDER BY e.id
        """,
        {"account_id": account_id},
        _Entry,
    )
    found: list[UnmatchedEntry] = []
    for row in rows:
        found.append(
            UnmatchedEntry(row.entry_id, side_of(row.amount_minor), row.remittance)
        )
    return found


@dataclass(frozen=True)
class _PayoutRow:
    payout_id: SettlementPayoutId
    vendor_payout_id: PspPayoutId


@dataclass(frozen=True, kw_only=True)
class _TransferRow:
    instruction_id: PayoutInstructionId
    provider_transfer_id: RailTransferId | None
    seen_out: bool
    seen_in: bool


@dataclass(frozen=True, kw_only=True)
class _ConversionRow:
    conversion_id: PayoutConversionId
    provider_conversion_id: RailConversionId | None
    sells_here: bool  # otherwise what it buys comes here
    seen: bool


def _references(
    ours: PayoutInstructionId | PayoutConversionId,
    theirs: RailTransferId | RailConversionId | None,
) -> tuple[str, ...]:
    return (str(ours),) if theirs is None else (str(ours), str(theirs))


async def _expected(
    conn: Connection, account_id: BankAccountId, entries: list[UnmatchedEntry]
) -> list[Expected]:
    """What nothing matched yet. Of a rail's movements only those that a text names, as
    a transfer paid long ago may still come back."""
    expected: list[Expected] = []
    payouts = await fetch_all(
        conn,
        """
        SELECT p.id AS payout_id, p.vendor_payout_id
        FROM settlement_payout p
        JOIN psp_payout_destination d
          ON d.psp_account_id = p.account_id AND d.currency = p.currency
        WHERE d.bank_account_id = %(account_id)s
          AND NOT EXISTS (SELECT 1 FROM bank_match m WHERE m.payout_id = p.id)
        ORDER BY p.id
        """,
        {"account_id": account_id},
        _PayoutRow,
    )
    for payout in payouts:
        expected.append(
            Expected(
                PspPayout(payout.payout_id),
                BankSide.IN,
                (str(payout.vendor_payout_id),),
            )
        )
    words: set[str] = set()
    for entry in entries:
        words.update(tokens(entry.remittance))
    instruction_ids: list[PayoutInstructionId] = []
    conversion_ids: list[PayoutConversionId] = []
    for word in sorted(words):
        try:
            ours = uuid.UUID(word)
        except ValueError:
            continue
        instruction_ids.append(PayoutInstructionId(ours))
        conversion_ids.append(PayoutConversionId(ours))
    transfers = await fetch_all(
        conn,
        """
        SELECT i.id AS instruction_id, i.provider_transfer_id,
               EXISTS (SELECT 1 FROM bank_match m
                       WHERE m.instruction_id = i.id AND m.side = 'out') AS seen_out,
               EXISTS (SELECT 1 FROM bank_match m
                       WHERE m.instruction_id = i.id AND m.side = 'in') AS seen_in
        FROM payout_instruction i
        JOIN rail_bank_account b
          ON b.rail_account_id = i.rail_account_id AND b.currency = i.currency
        WHERE b.bank_account_id = %(account)s
          AND (i.id = ANY(%(ours)s::uuid[])
               OR i.provider_transfer_id = ANY(%(theirs)s::text[]))
        ORDER BY i.id
        """,
        {
            "account": account_id,
            "ours": instruction_ids,
            "theirs": sorted(words),
        },
        _TransferRow,
    )
    for transfer in transfers:
        references = _references(transfer.instruction_id, transfer.provider_transfer_id)
        if not transfer.seen_out:
            expected.append(
                Expected(Transfer(transfer.instruction_id), BankSide.OUT, references)
            )
        if not transfer.seen_in:
            expected.append(
                Expected(Transfer(transfer.instruction_id), BankSide.IN, references)
            )
    conversions = await fetch_all(
        conn,
        """
        SELECT c.id AS conversion_id, c.provider_conversion_id,
               b.currency = c.sell_currency AS sells_here,
               EXISTS (SELECT 1 FROM bank_match m
                       WHERE m.conversion_id = c.id
                         AND (m.side = 'out') = (b.currency = c.sell_currency)) AS seen
        FROM payout_conversion c
        JOIN rail_bank_account b
          ON b.rail_account_id = c.rail_account_id
         AND b.currency IN (c.sell_currency, c.buy_currency)
        WHERE b.bank_account_id = %(account)s
          AND (c.id = ANY(%(ours)s::uuid[])
               OR c.provider_conversion_id = ANY(%(theirs)s::text[]))
        ORDER BY c.id, b.rail_account_id, b.currency
        """,
        {
            "account": account_id,
            "ours": conversion_ids,
            "theirs": sorted(words),
        },
        _ConversionRow,
    )
    for conversion in conversions:
        if conversion.seen:
            continue
        expected.append(
            Expected(
                Conversion(conversion.conversion_id),
                BankSide.OUT if conversion.sells_here else BankSide.IN,
                _references(
                    conversion.conversion_id, conversion.provider_conversion_id
                ),
            )
        )
    return expected


# --- booking a match ----------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class _Shown:
    vendor_entry_id: BankTransactionId
    amount_minor: int
    currency: Currency
    booked_on: date


@dataclass(frozen=True)
class _PspPayoutOf:
    account_id: PspAccountId
    vendor_payout_id: PspPayoutId


@dataclass(frozen=True)
class _TransferOf:
    payout_id: MerchantPayoutId
    merchant_id: MerchantId


@dataclass(frozen=True)
class _ConversionOf:
    payout_id: MerchantPayoutId
    rail_account_id: RailAccountId


@dataclass(frozen=True, kw_only=True)
class _Match:
    """What an entry is, one of the four, with what it clears."""

    clears: Account
    what: str
    payout_id: SettlementPayoutId | None = None
    instruction_id: PayoutInstructionId | None = None
    conversion_id: PayoutConversionId | None = None
    carrier: CarrierCode | None = None
    fact: BankShowedTransferV1 | BankShowedConversionV1 | None = None


async def _match_of(conn: Connection, named: Linkable, side: BankSide) -> _Match:
    match named:
        case PspPayout(payout_id=payout_id):
            psp_payout = await one_row(
                conn,
                "SELECT account_id, vendor_payout_id FROM settlement_payout"
                " WHERE id = %(payout)s",
                {"payout": payout_id},
                _PspPayoutOf,
            )
            return _Match(
                clears=PayoutInTransit(psp_payout.account_id),
                what=f"payout {psp_payout.vendor_payout_id}",
                payout_id=payout_id,
            )
        case Transfer(instruction_id=instruction_id):
            sent = await one_row(
                conn,
                """
                SELECT i.payout_id, r.merchant_id
                FROM payout_instruction i
                JOIN merchant_payout p ON p.id = i.payout_id
                JOIN merchant_payout_run r ON r.id = p.run_id
                WHERE i.id = %(instruction)s
                """,
                {"instruction": instruction_id},
                _TransferOf,
            )
            what = f"transfer {instruction_id}"
            if side == BankSide.IN:
                what += " come back"
            return _Match(
                clears=MerchantPayoutInTransit(sent.merchant_id),
                what=what,
                instruction_id=instruction_id,
                fact=BankShowedTransferV1(
                    payout_id=sent.payout_id, instruction_id=instruction_id, side=side
                ),
            )
        case Conversion(conversion_id=conversion_id):
            made = await one_row(
                conn,
                "SELECT payout_id, rail_account_id FROM payout_conversion"
                " WHERE id = %(conversion)s",
                {"conversion": conversion_id},
                _ConversionOf,
            )
            return _Match(
                clears=FundsInTransit(made.rail_account_id),
                what=f"conversion {conversion_id}",
                conversion_id=conversion_id,
                fact=BankShowedConversionV1(
                    payout_id=made.payout_id, conversion_id=conversion_id
                ),
            )
        case Carrier(carrier=carrier):
            return _Match(
                clears=CarrierPayable(carrier),
                what=f"paid to {carrier}",
                carrier=carrier,
            )


async def _book_match(
    conn: Connection,
    account: LockedBankAccount,
    entry_id: BankEntryId,
    named: Linkable,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> None:
    """Record what the entry is and move what the bank shows out of suspense. Both sides
    were read unmatched under the account's lock."""
    shown = await one_row(
        conn,
        """
        SELECT vendor_entry_id, amount_minor, currency, booked_on
        FROM bank_entry WHERE id = %(entry)s
        """,
        {"entry": entry_id},
        _Shown,
    )
    side = side_of(shown.amount_minor)
    found = await _match_of(conn, named, side)
    await conn.execute(
        """
        INSERT INTO bank_match
          (entry_id, side, payout_id, instruction_id, conversion_id, carrier,
           matched_at, actor_kind, actor_id)
        VALUES (%(entry_id)s, %(side)s, %(payout_id)s, %(instruction_id)s,
                %(conversion_id)s, %(carrier)s, %(matched_at)s, %(actor_kind)s,
                %(actor_id)s)
        """,
        {
            "entry_id": entry_id,
            "side": side,
            "payout_id": found.payout_id,
            "instruction_id": found.instruction_id,
            "conversion_id": found.conversion_id,
            "carrier": found.carrier,
            "matched_at": now,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
        },
    )
    await record_entry(
        conn,
        match_entry(
            account.id,
            shown.vendor_entry_id,
            found.clears,
            found.what,
            Money(shown.amount_minor, shown.currency),
            shown.booked_on,
            actor,
            now,
            rng,
        ),
    )
    if found.fact is not None:
        await append_fact(conn, found.fact, actor, now, rng)


async def match_account(
    conn: Connection,
    account: LockedBankAccount | None,
    now: datetime,
    rng: random.Random,
) -> ConsumerOutcome:
    """Consumer `bank_entry_match`, under the bank account's lock: every
    pair the rule finds among what is unmatched. None: no bank account of ours is named
    as the one that shows it, so it stays in transit."""
    if account is None:
        return Stale()
    entries = await _unmatched_entries(conn, account.id)
    found = pairs(entries, await _expected(conn, account.id, entries))
    if not found:
        return Stale()
    for pair in found:
        await _book_match(conn, account, pair.entry_id, pair.named, MATCHER, now, rng)
    return Applied()


# --- a person, on the staff page ---------------------------------------------


@dataclass(frozen=True)
class Linked:
    pass


@dataclass(frozen=True)
class NotLinkable:
    """The entry is not an unmatched one of this account, or it cannot be what the
    person said."""

    reason: str


async def link(
    conn: Connection,
    account: LockedBankAccount,
    entry_id: BankEntryId,
    named: Linkable,
    actor: Actor,
    now: datetime,
    rng: random.Random,
) -> Linked | NotLinkable:
    """A person says what this entry is: booked as a rule's match
    would be, with the person as actor."""
    side: BankSide | None = None
    for entry in await _unmatched_entries(conn, account.id):
        if entry.entry_id == entry_id:
            side = entry.side
    if side is None:
        return NotLinkable("not an unmatched entry of this account")
    for each in await linkable(conn, account.id):
        if each.named == named and each.side == side:
            await _book_match(conn, account, entry_id, named, actor, now, rng)
            return Linked()
    return NotLinkable("that is matched already, or is none of this account's")


@dataclass(frozen=True)
class Noted:
    pass


@dataclass(frozen=True)
class AlreadyNoted:
    pass


@dataclass(frozen=True)
class EmptyNote:
    pass


@dataclass(frozen=True)
class NothingToNote:
    pass


type NoteResult = Noted | AlreadyNoted | EmptyNote | NothingToNote


async def note_entry(
    conn: Connection,
    account_id: BankAccountId,
    entry_id: BankEntryId,
    note: str,
    actor: Actor,
    now: datetime,
) -> NoteResult:
    """A person says what an entry that nothing explains is. Once: the insert
    is the guard. Books nothing."""
    if not note.strip():
        return EmptyNote()
    known = await has_row(
        conn,
        "SELECT 1 FROM bank_entry"
        " WHERE id = %(entry)s AND bank_account_id = %(account)s",
        {"entry": entry_id, "account": account_id},
    )
    if not known:
        return NothingToNote()
    inserted = await has_row(
        conn,
        """
        INSERT INTO bank_entry_note (entry_id, note, noted_at, actor_kind, actor_id)
        VALUES (%(entry)s, %(note)s, %(now)s, %(actor_kind)s, %(actor_id)s)
        ON CONFLICT (entry_id) DO NOTHING
        RETURNING entry_id
        """,
        {
            "entry": entry_id,
            "note": note.strip(),
            "now": now,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
        },
    )
    if not inserted:
        return AlreadyNoted()
    return Noted()


async def note_payout(
    conn: Connection,
    psp_account_id: PspAccountId,
    payout_id: SettlementPayoutId,
    note: str,
    actor: Actor,
    now: datetime,
) -> NoteResult:
    """A person says what they found about a flagged payout. Once. Books
    nothing."""
    if not note.strip():
        return EmptyNote()
    known = await has_row(
        conn,
        "SELECT 1 FROM settlement_payout"
        " WHERE id = %(payout)s AND account_id = %(account)s",
        {"payout": payout_id, "account": psp_account_id},
    )
    if not known:
        return NothingToNote()
    inserted = await has_row(
        conn,
        """
        INSERT INTO settlement_payout_note
          (payout_id, note, noted_at, actor_kind, actor_id)
        VALUES (%(payout)s, %(note)s, %(now)s, %(actor_kind)s, %(actor_id)s)
        ON CONFLICT (payout_id) DO NOTHING
        RETURNING payout_id
        """,
        {
            "payout": payout_id,
            "note": note.strip(),
            "now": now,
            "actor_kind": actor.kind,
            "actor_id": actor.id,
        },
    )
    if not inserted:
        return AlreadyNoted()
    return Noted()
