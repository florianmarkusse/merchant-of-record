"""The signature of our extensions' requests (docs/design-in-shop.md §2). The examples
are for the extensions' own tests too, in whatever language they are."""

from pathlib import Path

import msgspec
from hypothesis import assume, given, strategies

from mor.extension.signing import is_signed, signature


EXAMPLES = (
    Path(__file__).resolve().parents[2] / "extensions/protocol/signed_requests.json"
)


class Example(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    key: str
    method: str
    path: str
    body: str
    shop: str
    signature: str


def test_the_examples_for_every_extension_are_signed_as_we_sign() -> None:
    examples = msgspec.json.decode(EXAMPLES.read_bytes(), type=list[Example])
    assert {each.method for each in examples} == {"GET", "POST"}
    for each in examples:
        shop, _, secret = each.key.partition(".")
        assert shop == each.shop
        signed = signature(secret, each.method, each.path, each.body.encode())
        assert signed == each.signature, each


@given(
    body=strategies.binary(max_size=200),
    other=strategies.binary(max_size=200),
    given_signature=strategies.text(max_size=80),
)
def test_a_signature_is_good_for_what_was_signed_alone(
    body: bytes, other: bytes, given_signature: str
) -> None:
    signed = signature("a-secret", "POST", "/a", body)
    assert is_signed("a-secret", "POST", "/a", body, signed)
    assert not is_signed("another", "POST", "/a", body, signed)
    assert not is_signed("a-secret", "GET", "/a", body, signed)
    assert not is_signed("a-secret", "POST", "/b", body, signed)
    assume(given_signature != signed)
    assert not is_signed("a-secret", "POST", "/a", body, given_signature)
    assume(other != body)
    assert not is_signed("a-secret", "POST", "/a", other, signed)
