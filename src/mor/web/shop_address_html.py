"""What a merchant sees of its own addresses (docs/design-in-shop.md §3): for each use
the record to add at its domain, and how the address stands. The handlers are in
`mor.web.shop_address`."""

from collections.abc import Sequence

from conventions_core.dates import nato_minute
from html_builder import (
    Child,
    Html,
    a,
    button,
    code,
    div,
    form,
    h2,
    hidden,
    input_,
    p,
    section,
    strong,
    td,
    tr,
)
from starlette.responses import Response

from mor.config import Settings
from mor.hosts.names import LONGEST_NAME, NameNotTaken, origin_at, record_target
from mor.hosts.records import HostFinding, HostState, HostUse, MerchantHost
from mor.web.shop_html import View, base_in, field, framed, text_in, typed_in_one
from mor.web.staff_layout import grid


LONGEST_TYPED = LONGEST_NAME + len("https://") + 2
HAS_ONE = "Not saved: you have such an address already. Remove that one first."
HAS_OTHER_USE = (
    "Not saved: you use that address already. Your storefront and your checkout need"
    " one each."
)


def not_taken_text(refused: NameNotTaken) -> str:
    match refused.reason:
        case "not_a_name":
            return (
                "Not saved: that is no address. Give a name like abroad.example.com, in"
                " plain letters, digits and hyphens."
            )
        case "bare_domain":
            return (
                "Not saved: the domain itself cannot have the record this needs. Put a"
                " word before it, such as www."
            )
        case "ours":
            return "Not saved: that is an address of ours. Give one of your own domain."


def _heading(used_for: HostUse) -> str:
    match used_for:
        case HostUse.STOREFRONT:
            return "Your storefront"
        case HostUse.CHECKOUT:
            return "Your checkout"


def _hint(used_for: HostUse) -> str:
    match used_for:
        case HostUse.STOREFRONT:
            return "Buyers look around and fill their cart there."
        case HostUse.CHECKOUT:
            return "Buyers pay there, and see their order. It names us as the seller."


def _example(used_for: HostUse) -> str:
    match used_for:
        case HostUse.STOREFRONT:
            return "abroad.example.com"
        case HostUse.CHECKOUT:
            return "checkout.example.com"


def _stands(host: MerchantHost) -> str:
    match host.state:
        case HostState.SERVING:
            return "In use: new buyers are sent there."
        case HostState.POINTING:
            return (
                "Your record is right. We are making the address safe to open (https),"
                " and send buyers there once it is."
            )
        case HostState.ASKED:
            return _why_waiting(host)
        case HostState.ENDED:
            raise AssertionError("one that ended is not shown")


def _why_waiting(host: MerchantHost) -> str:
    match host.finding:
        case None:
            return "Add the record below. We have not looked for it yet."
        case HostFinding.ANOTHERS:
            return (
                "Your record is right. Someone else used this address before, so wait a"
                " moment."
            )
        case HostFinding.ELSEWHERE | HostFinding.NOT_OPEN | HostFinding.OPEN:
            pass
    if host.found is not None:
        return f"Not in use: its record leads to {host.found}, not to us."
    return "Not in use: we do not find the record below. A new one can take an hour."


def _step_form(view: View, host: MerchantHost, step: str, words: str) -> Html:
    return form(
        {"method": "post", "action": f"{base_in(view)}/address/{step}"},
        hidden("used_for", host.used_for),
        hidden("host", host.host),
        button({"type": "submit", "class": "quiet"}, words),
    )


def _shown(view: View, settings: Settings, host: MerchantHost) -> list[Child]:
    looked = None
    if host.looked_at is not None:
        looked = p({"class": "muted"}, f"We last looked {nato_minute(host.looked_at)}.")
    address: Child = strong({}, host.host)
    if host.state == HostState.SERVING and host.used_for == HostUse.STOREFRONT:
        origin = origin_at(settings, host.host)
        address = a({"href": origin, "target": "_blank"}, origin)
    return [
        p({}, address),
        p({}, _stands(host)),
        grid(
            ("Type", "Name", "Value"),
            [
                tr(
                    {},
                    td({}, "CNAME"),
                    td({}, code({}, host.host)),
                    td({}, code({}, record_target(settings, host.dns_label))),
                )
            ],
        ),
        looked,
        _step_form(view, host, "look", "Look now"),
        _step_form(view, host, "remove", "Remove this address"),
    ]


def _asking(view: View, used_for: HostUse) -> Html:
    typed = typed_in_one(view, "address", "used_for", used_for.value)
    return form(
        {"method": "post", "action": f"{base_in(view)}/address"},
        hidden("used_for", used_for),
        field(
            "Address",
            input_(
                {
                    "type": "text",
                    "name": "host",
                    "value": text_in(typed, "host"),
                    "required": True,
                    "maxlength": LONGEST_TYPED,
                    "autocapitalize": "none",
                    "spellcheck": "false",
                }
            ),
            f"A name of a domain you own, like {_example(used_for)}.",
        ),
        button({"type": "submit"}, "Use this address"),
    )


def _one(
    view: View, settings: Settings, used_for: HostUse, hosts: Sequence[MerchantHost]
) -> Html:
    held: Child = _asking(view, used_for)
    for host in hosts:
        if host.used_for == used_for:
            held = _shown(view, settings, host)
    return section(
        {},
        h2({}, _heading(used_for)),
        p({"class": "muted"}, _hint(used_for)),
        held,
    )


def address_page(
    view: View, settings: Settings, hosts: Sequence[MerchantHost]
) -> Response:
    uses: list[Child] = []
    if view.has_storefront:
        uses.append(_one(view, settings, HostUse.STOREFRONT, hosts))
    uses.append(_one(view, settings, HostUse.CHECKOUT, hosts))
    return framed(
        view,
        "Your own address",
        "address",
        p(
            {},
            "Buyers can find us under your own name. You do not need this to sell:"
            " without it they are sent to an address of ours.",
        ),
        uses,
        div(
            {"class": "notice info"},
            p(
                {},
                "You add the record where you manage your domain. If it is taken away"
                " later, buyers are sent to our address again.",
            ),
        ),
    )
