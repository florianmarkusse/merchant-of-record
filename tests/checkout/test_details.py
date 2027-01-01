"""What a buyer typed in its shop's form, put into ours (docs/design-in-shop.md §2)."""

from hypothesis import given, strategies

from mor.checkout import addresses
from mor.checkout.addresses import ADDRESS_RULES, parse_address
from mor.checkout.details import Details, details_values, fitted
from mor.ids import CountryCode


COVERED = tuple(rule.country for rule in ADDRESS_RULES)
TYPED = (
    strategies.none()
    | strategies.sampled_from(
        (
            "238823",
            "10110",
            "1000",
            "+84 912 345 678",
            "0812345678",
            "b@example.com",
            "?",
        )
    )
    | strategies.text(max_size=210)
)
DETAILS = strategies.builds(
    Details,
    name=TYPED,
    email=TYPED,
    phone=TYPED,
    line1=TYPED,
    line2=TYPED,
    city=TYPED,
    region=TYPED,
    postcode=TYPED,
)


@given(details=DETAILS, country=strategies.sampled_from((*COVERED, CountryCode("US"))))
def test_what_stays_in_the_form_fits_and_what_does_not_is_marked(
    details: Details, country: CountryCode
) -> None:
    values, countries = details_values(details), frozenset(COVERED)
    form = fitted(values, country, countries)
    again = parse_address(form.values, countries)
    if isinstance(again, dict):
        # Only what has to be filled in yet; without a country nothing says more.
        assert country not in countries or set(again.values()) == {"required"}, again
    for name, value in values.items():
        assert form.values[name] == ("" if name in form.left_out else value)
    assert all(form.values[name] == "" for name in form.left_out)


def test_a_phone_keeps_the_country_code_it_was_typed_with() -> None:
    details = Details(
        name=None,
        email=None,
        phone="+84 912 345 678",
        line1=None,
        line2=None,
        city=None,
        region=None,
        postcode=None,
    )
    form = fitted(details_values(details), CountryCode("TH"), frozenset(COVERED))
    assert form.values[addresses.DIAL_CODE] == "+84"
    assert form.values[addresses.PHONE] == "912 345 678"
    assert form.left_out == {}
