"""Which names may be a merchant's own address (docs/design-in-shop.md §3)."""

import re

import pytest
from hypothesis import example, given, strategies

from mor.hosts.names import NameNotTaken, origin_at, parse_host, record_target
from mor.ids import DnsLabel, HostName
from tests.helpers import settings_at


SETTINGS = settings_at("postgresql:///unused")
# As the table's CHECK has it.
NAME = re.compile(r"([a-z0-9]([a-z0-9-]*[a-z0-9])?\.){2,}[a-z0-9-]*[a-z][a-z0-9-]*")


@pytest.mark.parametrize(
    ("typed", "name"),
    [
        ("abroad.fruit.example", "abroad.fruit.example"),
        (" https://Abroad.Fruit.example/ ", "abroad.fruit.example"),
        ("www.fruit.com.vn.", "www.fruit.com.vn"),
        ("abroad.xn--fruit-xyz.example", "abroad.xn--fruit-xyz.example"),
    ],
)
def test_a_name_is_taken_as_a_person_types_it(typed: str, name: str) -> None:
    assert parse_host(SETTINGS, typed) == HostName(name)


@pytest.mark.parametrize(
    ("typed", "refused"),
    [
        ("", NameNotTaken("not_a_name")),
        ("fruit", NameNotTaken("not_a_name")),
        ("abroad..example", NameNotTaken("not_a_name")),
        ("-abroad.fruit.example", NameNotTaken("not_a_name")),
        ("abroad.fruit.example/shop", NameNotTaken("not_a_name")),
        ("abroad.fruit.example:80", NameNotTaken("not_a_name")),
        ("lụa.fruit.example", NameNotTaken("not_a_name")),
        ("10.0.0.1", NameNotTaken("not_a_name")),
        (f"{'a' * 64}.fruit.example", NameNotTaken("not_a_name")),
        ("fruit.example", NameNotTaken("bare_domain")),
        ("linen.shops.mor", NameNotTaken("ours")),
        ("shops.mor", NameNotTaken("ours")),
        ("www.mor", NameNotTaken("ours")),
    ],
)
def test_a_name_that_cannot_be_one_is_refused_with_why(
    typed: str, refused: NameNotTaken
) -> None:
    assert parse_host(SETTINGS, typed) == refused


@given(typed=strategies.text(max_size=80) | strategies.from_regex(NAME, fullmatch=True))
@example("a.b.c")
def test_whatever_is_typed_becomes_a_name_the_table_takes_or_is_refused(
    typed: str,
) -> None:
    name = parse_host(SETTINGS, typed)
    if isinstance(name, NameNotTaken):
        return
    assert NAME.fullmatch(name) and len(name) <= 253
    assert parse_host(SETTINGS, name) == name


def test_an_address_is_like_our_storefronts_and_its_record_is_below_them() -> None:
    assert origin_at(SETTINGS, HostName("a.b.example")) == "http://a.b.example"
    assert record_target(SETTINGS, DnsLabel("to-x")) == "to-x.shops.mor"
