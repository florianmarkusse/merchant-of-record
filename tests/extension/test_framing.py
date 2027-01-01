"""The origin that may frame a checkout of a shop (docs/design-in-shop.md §2)."""

import re

import pytest
from hypothesis import given, strategies

from mor.extension.framing import origin_of


@pytest.mark.parametrize(
    ("url", "origin"),
    [
        ("https://linen.example/cart?a=b#c", "https://linen.example"),
        ("https://Linen.Example:443/", "https://linen.example"),
        ("http://127.0.0.1:8741/cart", "http://127.0.0.1:8741"),
        ("http://linen.example:443", "http://linen.example:443"),
        ("https://v\u1ea3i.example/gi\u1ecf", "https://xn--vi-l5s.example"),
        ("https://linen.example;script-src/", None),
        ("https://*/", None),
        ("https://*.example/", None),
        ("https://a b/", None),
        ("https://linen.example:port/", None),
        ("https:///cart", None),
        ("ftp://linen.example/", None),
    ],
)
def test_the_origin_is_the_one_a_browser_names(url: str, origin: str | None) -> None:
    assert origin_of(url) == origin


@given(rest=strategies.text(max_size=60))
def test_no_address_adds_anything_to_a_policy(rest: str) -> None:
    origin = origin_of(f"https://{rest}")
    assert origin is None or re.fullmatch(r"https://[a-z0-9.-]+(:[0-9]+)?", origin)
