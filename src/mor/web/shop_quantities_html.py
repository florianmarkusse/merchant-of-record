"""What a merchant sees of how many our storefront sells (docs/design-storefront.md §7):
the number for each variant of its shop, and each variant's own, with what it needs to
count by. The handlers are in `mor.web.shop_quantities`."""

from html_builder import (
    Child,
    Html,
    a,
    button,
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

from mor.catalog.quantities import (
    ShopCounts,
    Supply,
    left_of,
    number_for_each,
    shown_in,
)
from mor.catalog.records import Product, Variant, main_text
from mor.ids import VariantId
from mor.public_ids import product_public_id
from mor.web.shop_html import (
    View,
    base_in,
    field,
    framed,
    one_button,
    text_in,
    typed_in_one,
)
from mor.web.staff_layout import grid, sharing_text


QUANTITY = "0|[1-9][0-9]{0,5}"


def _hidden(counts: ShopCounts, variant_id: VariantId | None) -> list[Child]:
    seen = shown_in(counts, variant_id)
    fields: list[Child] = [hidden("seen", seen)]
    if variant_id is not None:
        fields.append(hidden("variant", str(variant_id)))
    return fields


def _quantity_input(
    view: View, variant_id: VariantId | None, label: str | None
) -> Html:
    """Empty, whatever number holds: sent again, that one would mean so many more. One
    we could not read is shown again."""
    held = None if variant_id is None else str(variant_id)
    typed = typed_in_one(view, "quantities", "variant", held)
    attrs: dict[str, str | bool] = {
        "type": "text",
        "inputmode": "numeric",
        "name": "quantity",
        "pattern": QUANTITY,
        "title": "A whole number",
        "required": True,
        "value": text_in(typed, "quantity"),
    }
    if label is not None:
        attrs["aria-label"] = label
    return input_(attrs)


def _take_back(
    view: View, counts: ShopCounts, variant_id: VariantId | None, label: str
) -> Html:
    return one_button(
        f"{base_in(view)}/quantities/remove",
        "Take back",
        label,
        _hidden(counts, variant_id),
    )


def _shop_number(view: View, counts: ShopCounts) -> Html:
    number = number_for_each(counts)
    said = "You set none, so we sell from your shop's stock."
    if number is not None:
        said = f"We sell {number} of each variant, from when you set it."
    return section(
        {},
        h2({}, "One number for every variant"),
        p({}, said, " A variant with a number of its own keeps to that one."),
        form(
            {"method": "post", "action": f"{base_in(view)}/quantities"},
            _hidden(counts, None),
            field(
                "How many more of each we may sell", _quantity_input(view, None, None)
            ),
            button({"type": "submit"}, "Set for every variant"),
        ),
        None
        if number is None
        else _take_back(view, counts, None, "Take back the number for every variant"),
    )


def _source_text(product: Product, variant: Variant, supply: Supply) -> str:
    if supply.quantity_id is None:
        if supply.there_are is None:
            return "your shop's stock, which it does not count"
        sharing = sharing_text(product, variant)
        counted = f"your shop's stock: {supply.there_are}"
        return f"{counted}, {sharing}" if sharing else counted
    if supply.is_own:
        return f"its own number: {supply.there_are}"
    return f"the number for every variant: {supply.there_are}"


def _left_text(supply: Supply) -> str:
    if supply.held_back:
        return "0: you said it is out of stock"
    left = left_of(supply)
    return "no limit" if left is None else str(max(left, 0))


def _variant_row(
    view: View, counts: ShopCounts, product: Product, variant: Variant, supply: Supply
) -> Html:
    title = main_text(product.details).title
    options = " / ".join(variant.details.option_values)
    name = f"{title} ({options})" if options else title
    address = f"{base_in(view)}/products/{product_public_id(product.id)}"
    return tr(
        {},
        td({}, a({"href": address}, title), f" ({options})" if options else None),
        td({}, _source_text(product, variant, supply)),
        td({"class": "num"}, _left_text(supply)),
        td({"class": "num"}, str(supply.taken - supply.being_paid)),
        td({"class": "num"}, str(supply.being_paid)),
        td(
            {"class": "words"},
            div(
                {"class": "rows"},
                form(
                    {
                        "method": "post",
                        "class": "row",
                        "action": f"{base_in(view)}/quantities",
                    },
                    _hidden(counts, variant.id),
                    _quantity_input(
                        view, variant.id, f"How many more of {name} we may sell"
                    ),
                    button(
                        {"type": "submit", "aria-label": f"Set the number of {name}"},
                        "Set",
                    ),
                ),
                _take_back(view, counts, variant.id, f"Take back the number of {name}")
                if supply.is_own
                else None,
            ),
        ),
    )


def quantities_page(view: View, counts: ShopCounts) -> Response:
    """`counts` were read before the view, of the shop it is seen in."""
    shop = view.visitor.shop
    assert shop is not None, "its handler refused a merchant without one"
    rows: list[Child] = []
    for product in view.catalog.products:
        if product.connection_id != shop.connection_id:
            continue
        for variant in product.variants:
            supply = view.catalog.facts.supplies.get(variant.id)
            if supply is not None:  # else its shop took it away as we read
                rows.append(_variant_row(view, counts, product, variant, supply))
    listed: Child = p({"class": "muted"}, "Your shop has no variants yet.")
    if rows:
        listed = grid(
            (
                "Variant",
                "We sell from",
                "Left",
                "Bought",
                "Being paid for now",
                "Its own number",
            ),
            rows,
        )
    return framed(
        view,
        "How many we sell",
        "quantities",
        p(
            {},
            "Your storefront sells from your shop's stock, unless you set a number"
            " here. Then it sells that many, whatever your shop's stock says.",
        ),
        p(
            {},
            "An order from your shop's stock waits until you ",
            a({"href": f"{base_in(view)}/orders"}, "confirm it"),
            ", for at most 2 days. One where every product has a number does not wait:"
            " we book its label as soon as the buyer pays.",
        ),
        div(
            {"class": "notice info"},
            p(
                {},
                strong({}, "A number is a promise."),
                " Keep that many apart for your storefront. If a buyer paid and you"
                " cannot send it, the order is cancelled and you bear what that costs:"
                " your price and our fees.",
            ),
            p(
                {},
                strong({}, "A new number means so many more from now."),
                " Do not count what is bought or being paid for already: those belong"
                " to the number before.",
            ),
        ),
        _shop_number(view, counts),
        section(
            {},
            h2({}, "Each variant"),
            p(
                {"class": "muted"},
                "Bought and being paid for count from when the number was set. Of your"
                " shop's stock, what is bought counts until you confirm its order, and"
                " variants that share a count show the same. A payment that fails gives"
                " back what it held.",
            ),
            listed,
        ),
    )
