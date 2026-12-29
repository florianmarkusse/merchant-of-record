"""What a shop writes of its products, read into ours: whatever it says, never a raise
and nothing our tables refuse (docs/design-storefront.md §5)."""

import html
import json
import re
from dataclasses import dataclass
from datetime import timedelta

from hypothesis import given, strategies

from mor.catalog.descriptions import text_of_html
from mor.ids import ShopItemId, ShopProductId, ShopTopic
from mor.money.amount import Money
from mor.money.currency import Currency
from mor.shops import reading
from mor.shops.dev_client import product_of, read_notice
from mor.shops.port import (
    OtherNotice,
    ProductChanged,
    ShopProduct,
    StockChanged,
    UndecodableNotice,
    Uninstalled,
)
from mor.vendor_failures import UndecodableBody


CONTROL = re.compile(r"[\x00-\x09\x0b-\x1f\x7f]")  # all but the line's end
MARKUP = strategies.lists(
    strategies.sampled_from(
        (
            "<p>",
            "</p>",
            "<ul>",
            "</ul>",
            "<li>",
            "</li>",
            "<b>",
            "</b>",
            "<script>",
            "</script>",
            "<style>",
            "<br/>",
            "<img src=x onerror=alert(1)>",
            "&lt;b&gt;",
            "&#0;",
            "&",
            "<",
            "*",
            "\\",
            "\x00",
            " soft ",
            "Woven",
        )
    ),
    max_size=25,
).map("".join)
WORDS = strategies.text(
    strategies.characters(codec="utf-8", exclude_categories=["Cc", "Cs"]), max_size=20
)


@dataclass(frozen=True)
class _Run:
    words: str
    bold: bool


RUNS = strategies.lists(strategies.builds(_Run, WORDS, strategies.booleans()))


def _plain(text: str) -> str:
    """Without what we added: the bold's stars, then the backslashes."""
    said = re.sub(r"\\(.)|\*\*", lambda found: found.group(1) or "", text)
    return re.sub(r"\s+", " ", said).strip()


@given(shop_html=strategies.one_of(MARKUP, strategies.text(max_size=80)))
def test_any_description_becomes_clean_text(shop_html: str) -> None:
    text = text_of_html(shop_html)
    assert CONTROL.search(text) is None
    assert text == text.strip()
    assert "\n\n\n" not in text


@given(runs=RUNS)
def test_a_paragraph_keeps_its_words(runs: list[_Run]) -> None:
    markup, words = "", ""
    for run in runs:
        escaped = html.escape(run.words)
        markup += f"<b>{escaped}</b>" if run.bold else escaped
        words += run.words
    assert (
        _plain(text_of_html(f"<p>{markup}</p>")) == re.sub(r"\s+", " ", words).strip()
    )


def test_paragraphs_lists_and_bold_are_kept_and_scripts_are_not() -> None:
    text = text_of_html(
        "<h2>Linen <b>dress</b></h2><script>steal()</script><p>5 * 3<br>Cool</p>"
        "<ul><li>Wash <strong>cold</strong></li><li><p>Dry flat</p></li></ul>End"
    )
    assert text == (
        "Linen **dress**\n\n5 \\* 3\n\nCool\n\n- Wash **cold**\n- Dry flat\n\nEnd"
    )


JSON = strategies.recursive(
    strategies.one_of(
        strategies.none(),
        strategies.booleans(),
        strategies.integers(),
        strategies.floats(allow_nan=False),
        strategies.text(max_size=8),
    ),
    lambda inner: strategies.one_of(
        strategies.lists(inner, max_size=3),
        strategies.dictionaries(strategies.text(max_size=5), inner, max_size=3),
    ),
    max_leaves=8,
)
VARIANT: dict[str, object] = {
    "variant": "v-1",
    "option_values": ["M"],
    "sku": "LIN-M",
    "price_minor": 890_000,
    "currency": "VND",
    "weight_g": 210,
    "item": "i-1",
    "origin_country": "VN",
    "hs_code": "6204.49",
}
POOL: dict[str, object] = {"item": "i-1", "stock": 5}
PRODUCT: dict[str, object] = {
    "product": "p-1",
    "title": "Linen shirt",
    "description": "<p>Woven.</p>",
    "product_type": "Shirts",
    "active": True,
    "locale": "en",
    "option_names": ["Size"],
    "image_urls": ["https://shop.example/1.jpg"],
}


@given(
    of_product=strategies.dictionaries(
        strategies.sampled_from(sorted(PRODUCT)), JSON, max_size=2
    ),
    of_variant=strategies.dictionaries(
        strategies.sampled_from(sorted(VARIANT)), JSON, max_size=3
    ),
    of_pool=strategies.dictionaries(
        strategies.sampled_from(sorted(POOL)), JSON, max_size=1
    ),
)
def test_a_product_with_any_values_is_read_or_undecodable(
    of_product: dict[str, object],
    of_variant: dict[str, object],
    of_pool: dict[str, object],
) -> None:
    listed = {"variants": [VARIANT | of_variant], "pools": [POOL | of_pool]}
    read = product_of(PRODUCT | listed | of_product)
    match read:
        case UndecodableBody():
            assert of_product or of_variant or of_pool, read
        case ShopProduct():
            assert read.title.strip() != ""
            for url in read.image_urls:
                assert url.startswith("https://")
            for variant in read.variants:
                details = variant.details
                assert details.price.amount_minor >= 0
                assert details.weight_g is None or details.weight_g > 0
            for pool in read.pools:
                assert pool.quantity is None or abs(pool.quantity) < 2**31


@given(body=strategies.one_of(strategies.binary(max_size=60), JSON.map(json.dumps)))
def test_any_webhook_is_a_notice(body: bytes | str) -> None:
    raw = body if isinstance(body, bytes) else body.encode()
    assert read_notice(ShopTopic("app/uninstalled"), raw) == Uninstalled()
    assert read_notice(ShopTopic("orders/create"), raw) == OtherNotice()
    for topic in ("products/create", "products/delete", "inventory/update"):
        assert isinstance(
            read_notice(ShopTopic(topic), raw),
            ProductChanged | StockChanged | UndecodableNotice,
        )


def test_a_webhook_names_a_product_or_an_item() -> None:
    body = b'{"product": "p-1", "item": "i-1"}'
    changed = read_notice(ShopTopic("products/update"), body)
    assert changed == ProductChanged(ShopProductId("p-1"))
    sold = read_notice(ShopTopic("inventory/update"), body)
    assert sold == StockChanged(ShopItemId("i-1"))


@given(header=strategies.one_of(strategies.none(), strategies.text(max_size=6)))
def test_we_wait_as_the_platform_asks_within_reason(header: str | None) -> None:
    assert reading.SOONEST <= reading.retry_after(header) <= reading.LATEST


@given(
    minor=strategies.integers(min_value=0, max_value=10**12),
    zeros=strategies.integers(min_value=0, max_value=6),
)
def test_zeros_at_the_end_of_a_price_say_nothing(minor: int, zeros: int) -> None:
    dong = f"{minor}.{'0' * zeros}" if zeros else str(minor)
    assert reading.price_of(dong, Currency.VND) == Money(minor, Currency.VND)
    dollars = f"{minor // 100}.{minor % 100:02}{'0' * zeros}"
    assert reading.price_of(dollars, Currency.SGD) == Money(minor, Currency.SGD)


def test_waits_and_codes_are_read_as_written() -> None:
    assert reading.retry_after("30") == timedelta(seconds=30)
    assert reading.hs_code("6204.49") == "620449"
    assert reading.hs_code("shirts") is None
    assert reading.sku("  LIN-M ") == "LIN-M"
    assert reading.sku("  ") is None
    assert reading.country("vn") is None
