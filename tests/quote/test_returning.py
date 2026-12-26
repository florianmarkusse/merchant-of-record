"""What the carriers do with parcels that come back: a pure lookup of the market data
(docs/design-refunds.md §8)."""

import pytest

from mor.ids import CountryCode, ServiceCode
from mor.markets.records import UndeliverableOutcome
from mor.quote.returning import return_services, undeliverable_outcome
from tests.quote.fixtures import quote_market


SG = CountryCode("SG")
TH = CountryCode("TH")
VN = CountryCode("VN")
FR = CountryCode("FR")
DE = CountryCode("DE")
EXP = ServiceCode("exp")
ECO = ServiceCode("eco")
OUTCOME = UndeliverableOutcome


@pytest.mark.parametrize(
    ("rows", "service", "destination", "outcome"),
    [
        ("exp,,returned", EXP, SG, OUTCOME.RETURNED),
        ("exp,,destroyed\nexp,SG,returned", EXP, SG, OUTCOME.RETURNED),
        ("exp,,destroyed\nexp,SG,returned", EXP, TH, OUTCOME.DESTROYED),
        ("exp,,returned\nexp,EU,destroyed", EXP, FR, OUTCOME.DESTROYED),
        ("exp,EU,destroyed\nexp,FR,returned", EXP, FR, OUTCOME.RETURNED),
        # A country nobody knows about is not covered by a wider promise.
        ("exp,,returned\nexp,SG,unknown", EXP, SG, OUTCOME.UNKNOWN),
        # Another service's row says nothing of this one.
        ("exp,,returned", ECO, SG, OUTCOME.UNKNOWN),
        ("", EXP, SG, OUTCOME.UNKNOWN),
    ],
)
def test_the_most_specific_row_says_what_becomes_of_a_parcel(
    rows: str,
    service: ServiceCode,
    destination: CountryCode,
    outcome: UndeliverableOutcome,
) -> None:
    text = ""
    for row in rows.splitlines():
        text += f"{row},verified,made up,,\n"
    market = quote_market({"undeliverable": text})
    assert undeliverable_outcome(market, service, destination) == outcome


def test_two_groups_that_disagree_leave_it_unknown() -> None:
    market = quote_market(
        {
            "undeliverable": (
                "exp,EU,returned,verified,made up,,\n"
                "exp,EUROPE,destroyed,verified,made up,,\n"
            )
        },
        groups="EUROPE,Europe,region,FR\n",
    )
    assert undeliverable_outcome(market, EXP, FR) == OUTCOME.UNKNOWN
    assert undeliverable_outcome(market, EXP, DE) == OUTCOME.RETURNED


def test_a_return_needs_a_service_on_its_lane_in_its_direction() -> None:
    market = quote_market()
    assert return_services(market, SG, SG, placeholders_count=False)
    assert return_services(market, SG, VN, placeholders_count=True)
    assert not return_services(market, VN, SG, placeholders_count=True)
    assert not return_services(market, TH, VN, placeholders_count=True)


def test_a_service_nobody_agreed_to_is_none_in_prod() -> None:
    assert not return_services(quote_market(), SG, VN, placeholders_count=False)


def test_a_group_s_lane_covers_its_members() -> None:
    market = quote_market({"return_services": "exp,EU,EU,agreed,made up,\n"})
    assert return_services(market, FR, DE, placeholders_count=False)
    assert not return_services(market, FR, VN, placeholders_count=False)
