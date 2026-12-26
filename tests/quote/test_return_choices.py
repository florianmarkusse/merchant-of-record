"""What applies to goods sent back, over any settings and any country
(docs/design-refunds.md §8)."""

from dataclasses import replace

from hypothesis import given, strategies

from mor.checkout.addresses import Address
from mor.ids import CountryCode, DialCode
from mor.merchants.return_settings import (
    CountryChoice,
    KeepIt,
    ReturnChoices,
    Wanted,
    what_applies,
)
from mor.quote.returning import return_services
from tests.quote.fixtures import quote_market


MARKET = quote_market(
    {
        "return_services": (
            "exp,SG,SG,agreed,made up,\nexp,SG,VN,placeholder,made up,\n"
            "exp,EU,FR,agreed,made up,\n"
        )
    }
)
HUB = Address(
    name="Test Shop returns",
    email="returns@shop.example",
    phone_dial_code=DialCode("+65"),
    phone_number="61234567",
    line1="1 Example Road",
    line2=None,
    city="Singapore",
    region=None,
    postcode="123456",
    country=CountryCode("SG"),
)
countries = strategies.sampled_from(
    (
        CountryCode("SG"),
        CountryCode("TH"),
        CountryCode("VN"),
        CountryCode("FR"),
        CountryCode("DE"),
    )
)


def _address_in(country: CountryCode) -> Wanted:
    return replace(HUB, country=country)


wanted = strategies.just(KeepIt()) | countries.map(_address_in)


@given(
    default=wanted,
    chosen=strategies.dictionaries(countries, wanted),
    country=countries,
    placeholders_count=strategies.booleans(),
)
def test_goods_go_back_only_where_the_merchant_said_and_a_service_carries_them(
    default: Wanted,
    chosen: dict[CountryCode, Wanted],
    country: CountryCode,
    placeholders_count: bool,
) -> None:
    named: list[CountryChoice] = []
    for place in sorted(chosen):
        named.append(CountryChoice(place, chosen[place]))
    applied = what_applies(
        MARKET, ReturnChoices(default, tuple(named)), country, placeholders_count
    )
    said = chosen.get(country, default)
    assert applied.country == country
    match applied.wanted:
        case Address(country=goes_to):
            assert applied.wanted == said
            assert return_services(MARKET, country, goes_to, placeholders_count)
        case KeepIt():
            match said:
                case KeepIt():
                    pass
                case Address(country=goes_to):
                    assert applied.why == "no_service"
                    assert not return_services(
                        MARKET, country, goes_to, placeholders_count
                    )
    if applied.why != "no_service":
        assert applied.why == ("chosen" if country in chosen else "default")


@given(country=countries, placeholders_count=strategies.booleans())
def test_a_merchant_who_set_nothing_has_every_buyer_keep_the_goods(
    country: CountryCode, placeholders_count: bool
) -> None:
    applied = what_applies(MARKET, None, country, placeholders_count)
    assert applied.wanted == KeepIt()
    assert applied.why == "not_set"
