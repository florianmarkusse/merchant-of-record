"""The returns on the buyer's order page (docs/design-refunds.md §8, §9): each with
where it stands, its label and its last day, and below them the ways to ask for one
(`mor.web.order_return_form`). What is paid back is said by the page's refunds."""

from dataclasses import dataclass
from datetime import datetime

from conventions_core.dates import nato_minute
from html_builder import Child, Html, a, h2, h3, li, p, section, strong, ul

from mor.checkout.records import SoldLine
from mor.entity import ENTITY
from mor.refunds.records import RefundReason
from mor.returns.records import ReturnReason, ReturnState
from mor.returns.requests import REFUND_AFTER, MayReturn, NotReturnable
from mor.returns.review import ReturnParcel, ReturnSeen
from mor.shipments.records import BookingState, TrackingStatus


@dataclass(frozen=True, kw_only=True)
class ReturnsView:
    returns: tuple[ReturnSeen, ...]  # in their numbers' order
    withdrawal: MayReturn | NotReturnable
    claim: MayReturn | NotReturnable
    window_ends_at: datetime | None  # none: not delivered yet


def _asked(reason: ReturnReason) -> str:
    match reason:
        case RefundReason.WITHDRAWAL:
            return "You withdrew from the contract"
        case RefundReason.DEFECTIVE:
            return "You reported a fault"
        case RefundReason.NOT_AS_DESCRIBED:
            return "You reported goods that are not as described"


def _until(seen: ReturnSeen) -> str:
    return nato_minute(seen.requested_at + REFUND_AFTER)


def _to_send(token: str, seen: ReturnSeen, parcel: ReturnParcel) -> list[Child]:
    by = "" if seen.closes_at is None else f" by {nato_minute(seen.closes_at)}"
    shown: list[Child] = [
        p({}, strong({}, f"Send the goods back with this label{by}.")),
        p(
            {},
            a(
                {"href": f"/o/{token}/returns/{seen.number}/label.pdf"},
                f"Label of return {seen.number} as a PDF",
            ),
            f" · Tracking number: {parcel.tracking_number}",
        ),
    ]
    if seen.closes_at is not None:
        shown.append(
            p({}, "If the carrier does not have them by then, this return closes.")
        )
    if seen.owed:
        shown.append(
            p(
                {},
                "We refund you when the goods arrive. If they take longer, we refund"
                f" you on {_until(seen)}, or once the carrier has them if that is"
                " later.",
            )
        )
    return shown


def _travelling(seen: ReturnSeen, where: str) -> list[Child]:
    shown: list[Child] = [p({}, strong({}, where))]
    if seen.owed:
        shown.append(
            p({}, f"We refund you when they arrive, or on {_until(seen)} if sooner.")
        )
    return shown


def _going_back(token: str, seen: ReturnSeen) -> list[Child]:
    """An approved return whose goods go back."""
    parcel = seen.parcel
    preparing = p({}, strong({}, "Accepted. We are preparing your return label."))
    if parcel is None:
        return [preparing]
    match parcel.booking:
        case (
            BookingState.BOOKING
            | BookingState.DEDUPLICATING
            | BookingState.CANCELLING
            | BookingState.CANCELLED  # a return's label is never cancelled
        ):
            return [preparing]
        case BookingState.LABEL_FAILED | BookingState.NEEDS_PERSON:
            if seen.refund_id is not None:
                return [p({}, strong({}, "Accepted. You may keep the goods."))]
            return [
                p(
                    {},
                    strong({}, "Accepted. Your return label takes longer than usual."),
                ),
                p({}, "We are working on it: there is nothing you need to do."),
            ]
        case BookingState.LABELLED:
            pass
    match parcel.tracking:
        case TrackingStatus.NONE:
            return _to_send(token, seen, parcel)
        case (
            TrackingStatus.PICKED_UP
            | TrackingStatus.IN_TRANSIT
            | TrackingStatus.HELD_AT_CUSTOMS
        ):
            return _travelling(seen, "The goods are on their way back.")
        case TrackingStatus.DELIVERED:
            return [p({}, strong({}, "The goods arrived back."))]
        case (
            TrackingStatus.LOST
            | TrackingStatus.DESTROYED
            | TrackingStatus.RETURNING
            | TrackingStatus.RETURNED
        ):
            shown: list[Child] = [
                p({}, strong({}, "The carrier could not bring the goods back."))
            ]
            if seen.owed:
                shown.append(p({}, f"We refund you on {_until(seen)} all the same."))
            return shown


def _stands(token: str, seen: ReturnSeen) -> list[Child]:
    match seen.state:
        case ReturnState.REQUESTED:
            assert seen.answer_due_at is not None, seen.id  # only a claim waits
            return [
                p({}, strong({}, "Your request is being looked at.")),
                p(
                    {},
                    f"{seen.merchant_name} has until {nato_minute(seen.answer_due_at)}"
                    " to answer. After that we decide. This page shows the answer.",
                ),
            ]
        case ReturnState.REJECTED:
            return [
                p({}, strong({}, "Your request was not accepted.")),
                p({}, f"The reason given: {seen.rejected_because}"),
            ]
        case ReturnState.CLOSED:
            assert seen.closes_at is not None, seen.id  # a CHECK
            return [
                p({}, strong({}, "This return is closed.")),
                p(
                    {},
                    "The carrier did not have the goods by"
                    f" {nato_minute(seen.closes_at)}, so nothing is refunded for it."
                    f" Contact us if you sent them or still want to:"
                    f" {ENTITY.support_email}.",
                ),
            ]
        case ReturnState.APPROVED:
            if seen.goes_back:
                return _going_back(token, seen)
            return [p({}, strong({}, "Accepted. You may keep the goods."))]


def _one(token: str, sold: tuple[SoldLine, ...], seen: ReturnSeen) -> list[Child]:
    items: list[Child] = []
    for units in seen.units:
        items.append(li({}, f"{units.quantity} × {sold[units.line].name}"))
    said: Child = None
    if seen.explanation:
        said = p({}, f"You wrote: {seen.explanation}")
    return [
        h3({}, f"Return {seen.number}"),
        p({}, f"{_asked(seen.reason)} on {nato_minute(seen.requested_at)}, for:"),
        ul({}, items),
        said,
        _stands(token, seen),
    ]


def _ways(token: str, view: ReturnsView) -> list[Child]:
    ways: list[Child] = []
    ends_at = view.window_ends_at
    match view.withdrawal:
        case MayReturn():
            until = "You can change your mind, before your parcel arrives too."
            if ends_at is not None:
                until = f"You can change your mind until {nato_minute(ends_at)}."
            ways.append(p({}, until))
            ways.append(
                a(
                    {"class": "button", "href": f"/o/{token}/withdraw"},
                    "Withdraw from contract here",
                )
            )
        case NotReturnable(reason=reason):
            if reason == "window_closed":
                assert ends_at is not None  # it ended
                ways.append(
                    p({}, f"The time to change your mind ended {nato_minute(ends_at)}.")
                )
    if isinstance(view.claim, MayReturn):
        ways.append(
            p(
                {},
                a({"href": f"/o/{token}/claim"}, "Report a problem with the goods"),
                ", if they are faulty or not as described.",
            )
        )
    return ways


def returns_section(
    token: str, sold: tuple[SoldLine, ...], view: ReturnsView
) -> Html | None:
    shown: list[Child] = []
    for seen in view.returns:
        shown.append(_one(token, sold, seen))
    ways = _ways(token, view)
    if not shown and not ways:
        return None
    return section({"class": "returns"}, h2({}, "Returns"), shown, ways)
