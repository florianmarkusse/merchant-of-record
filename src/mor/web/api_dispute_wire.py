"""A dispute as the merchant API shows it (docs/design-disputes.md §4): in the order, in
the list of them, and as the answer to what the merchant tells us."""

from typing import Annotated

import msgspec
from conventions_core.dates import rfc3339_seconds
from msgspec import Meta

from mor.disputes.records import DisputeBearer, DisputeCause
from mor.disputes.review import MerchantDispute
from mor.ids import PublicDisputeId, PublicOrderId
from mor.money.amount import Money
from mor.psp.port import DisputeReason, DisputeStatus
from mor.public_ids import dispute_public_id, order_public_id
from mor.web.api_money_wire import MoneyOut, money_out


# No NUL, which PostgreSQL stores in no text.
type StatementText = Annotated[
    str, Meta(min_length=1, max_length=5000, pattern=r"^[^\x00]*[^\x00\s][^\x00]*$")
]


class StatementIn(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """What the merchant knows of the sale. We write the evidence from it."""

    text: StatementText


class StatementOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    text: str
    sent_at: str


class DisputeDecisionOut(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    """Who bears a lost one, which can still change."""

    bearer: DisputeBearer
    cause: DisputeCause
    amount: MoneyOut | None  # what the merchant bears, with the PSP's fee


class DisputeOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    id: PublicDisputeId
    object: str
    order_id: PublicOrderId
    state: DisputeStatus  # `inquiry`: the bank only asks, and took nothing
    reason: DisputeReason  # what the buyer's bank says
    amount: MoneyOut
    opened_at: str
    respond_by: str  # until then we can send evidence
    evidence_sent_at: str | None  # by us, for good
    statements: list[StatementOut]  # the merchant's own, oldest first
    decision: DisputeDecisionOut | None


class DisputeListIn(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    """The query of the list."""

    state: DisputeStatus | None = None
    starting_after: str = ""


class DisputeListOut(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    object: str
    data: list[DisputeOut]
    has_more: bool  # ask again with `starting_after` the last one's id


def _decision_shown(dispute: MerchantDispute) -> DisputeDecisionOut | None:
    seen = dispute.seen
    if seen.decided_bearer is None:
        return None
    assert seen.decided_cause is not None, seen.id  # of one decision
    amount: MoneyOut | None = None
    if seen.merchant_amount_minor is not None:
        assert seen.merchant_currency is not None, seen.id  # the table's CHECK
        amount = money_out(Money(seen.merchant_amount_minor, seen.merchant_currency))
    return DisputeDecisionOut(
        bearer=seen.decided_bearer, cause=seen.decided_cause, amount=amount
    )


def dispute_shown(dispute: MerchantDispute) -> DisputeOut:
    seen = dispute.seen
    assert seen.order_id is not None, seen.id  # a merchant's is of its order
    statements: list[StatementOut] = []
    for said in dispute.statements:
        statements.append(StatementOut(said.text, rfc3339_seconds(said.sent_at)))
    sent_at = seen.evidence_sent_at
    return DisputeOut(
        id=dispute_public_id(seen.id),
        object="dispute",
        order_id=order_public_id(seen.order_id),
        state=seen.state,
        reason=seen.reason,
        amount=money_out(Money(seen.amount_minor, seen.currency)),
        opened_at=rfc3339_seconds(seen.recorded_at),
        respond_by=rfc3339_seconds(seen.respond_by),
        evidence_sent_at=None if sent_at is None else rfc3339_seconds(sent_at),
        statements=statements,
        decision=_decision_shown(dispute),
    )


def dispute_out(dispute: MerchantDispute) -> bytes:
    return msgspec.json.encode(dispute_shown(dispute))


def dispute_list_out(disputes: list[MerchantDispute], has_more: bool) -> bytes:
    data: list[DisputeOut] = []
    for dispute in disputes:
        data.append(dispute_shown(dispute))
    return msgspec.json.encode(
        DisputeListOut(object="list", data=data, has_more=has_more)
    )
