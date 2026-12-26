"""What the staff pages on carriers' bills share (docs/design-carrier-invoices.md
§7): their addresses, the person who acts there, and the choice of a cause."""

from collections.abc import Sequence
from urllib.parse import urlencode

from html_builder import Child, Html, option, select
from starlette.responses import RedirectResponse, Response

from mor.audit import Actor, ActorKind
from mor.carrier_invoices.records import VarianceCause
from mor.carriers.port import ChargeGroup
from mor.ids import ActorId, CarrierInvoiceId, VarianceCaseId


INVOICES = "/staff/carrier-invoices"
CASES = "/staff/carrier-differences"
UNBILLED = "/staff/carrier-unbilled"
# Until staff sign-in exists the actor is these pages, not a person.
PERSON = Actor(ActorKind.STAFF, ActorId("staff-carrier-invoices-page"))


def invoice_address(invoice_id: CarrierInvoiceId) -> str:
    return f"{INVOICES}/{invoice_id}"


def case_address(case_id: VarianceCaseId) -> str:
    return f"{CASES}/{case_id}"


def back_to(address: str, note: str) -> Response:
    return RedirectResponse(f"{address}?{urlencode({'note': note})}", status_code=303)


def group_text(group: ChargeGroup) -> str:
    return group.value.replace("_", " ")


def cause_text(cause: VarianceCause) -> str:
    return cause.value.replace("_", " ")


def cause_select(causes: Sequence[VarianceCause]) -> Html:
    """Inside the label that names it. Nothing is chosen beforehand: the cause is
    what the person says."""
    options: list[Child] = [option({"value": ""}, "choose")]
    for cause in causes:
        options.append(option({"value": cause.value}, cause_text(cause)))
    return select({"name": "cause", "required": True}, options)
