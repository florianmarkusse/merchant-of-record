"""An extension of ours in a merchant's shop, as its merchant and its buyers use it
(docs/design-in-shop.md §2, §5). The protocol's tests drive each through these steps
alone, so that all behave alike: the fake shop's here, and the PHP extensions beside it
through `extensions/php/tests/bridge.php`."""

import asyncio
import re
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx2
import msgspec
from conventions_core import json_utils

from mor.extension.signing import SHOP_HEADER, SIGNATURE_HEADER, signature
from mor.ids import CountryCode, ShopDomain, ShopVariantId
from tests.shops.pages import send
from tests.shops.support import SHOP, Shops, at_the_platform


CHECKOUTS = "/extension/v1/checkouts"
COUNTRIES = "/extension/v1/countries"
PHP_BRIDGE = (
    Path(__file__).resolve().parents[2] / "extensions" / "php" / "tests" / "bridge.php"
)


@dataclass(frozen=True)
class Pressed:
    """What a buyer got for "Buy from abroad"."""

    leads_to: str | None  # None: it stayed at its cart
    says: str


@dataclass(frozen=True, kw_only=True)
class DrivenExtension:
    """A live extension instance for one test. Each cart is known by its address."""

    put_in_key: Callable[[str], Awaitable[None]]
    fill_cart: Callable[[Mapping[ShopVariantId, int]], Awaitable[str]]
    # With what the buyer typed in the shop's own form, by our names for the fields.
    buy_abroad: Callable[[str, CountryCode, Mapping[str, str]], Awaitable[Pressed]]
    look_at_cart: Callable[[str], Awaitable[str]]
    countries: Callable[[], Awaitable[list[str]]]  # where it would lead a buyer to us


@dataclass(frozen=True, kw_only=True)
class Extension:
    """An extension under test; `open` yields a driver bound to one `Shops` run."""

    name: str
    open: Callable[[Shops], AbstractAsyncContextManager[DrivenExtension]]


# --- the fake shop's -----------------------------------------------------------------


async def _put_in_key(shops: Shops, key: str) -> None:
    url = f"{shops.app.base_url}/{SHOP}/extension-key"
    await at_the_platform(shops, url, {"key": key})


async def _fill_cart(shops: Shops, quantities: Mapping[ShopVariantId, int]) -> str:
    answer = await shops.wired.control.post(
        f"{shops.app.base_url}/{SHOP}/cart",
        data={
            "variant": [str(variant) for variant in quantities],
            "quantity": [str(quantity) for quantity in quantities.values()],
        },
    )
    assert answer.status_code == 303, answer.text
    return f"{shops.app.base_url}/{SHOP}/{answer.headers['location']}"


async def _buy_abroad(
    shops: Shops, cart: str, country: CountryCode, details: Mapping[str, str]
) -> Pressed:
    answer = await shops.wired.control.post(
        f"{cart}/abroad", data={"country": str(country), **details}
    )
    if answer.status_code == 303:
        return Pressed(answer.headers["location"], "")
    assert answer.status_code in (409, 503), answer.text
    return Pressed(None, answer.text)


class _Countries(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    countries: list[str]


async def _countries(shops: Shops) -> list[str]:
    url = f"{shops.app.base_url}/{SHOP}/countries"
    answer = await shops.wired.control.get(url)
    assert answer.status_code == 200, answer.text
    return msgspec.json.decode(answer.content, type=_Countries).countries


async def _look_at_cart(shops: Shops, cart: str) -> str:
    answer = await shops.wired.control.get(cart)
    assert answer.status_code == 200, answer.text
    return answer.text


@asynccontextmanager
async def _open_fake(shops: Shops) -> AsyncGenerator[DrivenExtension]:
    async def put_in_key(key: str) -> None:
        await _put_in_key(shops, key)

    async def fill_cart(quantities: Mapping[ShopVariantId, int]) -> str:
        return await _fill_cart(shops, quantities)

    async def buy_abroad(
        cart: str, country: CountryCode, details: Mapping[str, str]
    ) -> Pressed:
        return await _buy_abroad(shops, cart, country, details)

    async def countries() -> list[str]:
        return await _countries(shops)

    async def look_at_cart(cart: str) -> str:
        return await _look_at_cart(shops, cart)

    yield DrivenExtension(
        put_in_key=put_in_key,
        fill_cart=fill_cart,
        buy_abroad=buy_abroad,
        look_at_cart=look_at_cart,
        countries=countries,
    )


FAKE = Extension(name="the fake shop's", open=_open_fake)


# --- PHP extensions (WooCommerce, and Magento next) ----------------------------------


class _BridgeLine(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    variant: ShopVariantId
    quantity: int


class _SetKeyCmd(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    op: str
    key: str


class _FillCartCmd(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    op: str
    lines: list[_BridgeLine]


class _BuyAbroadCmd(
    msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True
):
    op: str
    cart: str
    country: CountryCode
    details: dict[str, str]


class _CountriesCmd(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    op: str
    now: int


class _LookAtCartCmd(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    op: str
    cart: str


class _HttpReply(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    status: int
    body: str
    network_error: bool


async def _php_rpc(
    process: asyncio.subprocess.Process,
    shops: Shops,
    command: bytes,
) -> object:
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(command + b"\n")
    await process.stdin.drain()
    while True:
        raw = await process.stdout.readline()
        assert raw != b"", "PHP extension bridge exited unexpectedly"
        message = json_utils.object_or_empty(json_utils.loads(raw))
        if "done" in message:
            return message["done"]
        http = json_utils.object_or_empty(message.get("http"))
        method = str(http["method"])
        url = str(http["url"])
        headers_raw = json_utils.object_or_empty(http.get("headers"))
        headers: dict[str, str] = {}
        for header_name, header_value in headers_raw.items():
            headers[header_name] = str(header_value)
        body = str(http.get("body", "")).encode()
        try:
            async with httpx2.AsyncClient(transport=shops.wired.from_fakes) as client:
                response = await client.request(
                    method, url, headers=headers, content=body
                )
            reply = _HttpReply(
                status=response.status_code,
                body=response.text,
                network_error=False,
            )
        except httpx2.HTTPError:
            reply = _HttpReply(status=0, body="", network_error=True)
        process.stdin.write(msgspec.json.encode(reply) + b"\n")
        await process.stdin.drain()


def php_extension(name: str, cart_base: str) -> Extension:
    """Drives the shared PHP `CheckoutClient` + `Signing` over stdio."""

    @asynccontextmanager
    async def open_php(shops: Shops) -> AsyncGenerator[DrivenExtension]:
        process = await asyncio.create_subprocess_exec(
            "php",
            str(PHP_BRIDGE),
            "http://mor",
            cart_base,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        try:

            async def put_in_key(key: str) -> None:
                await _php_rpc(
                    process, shops, msgspec.json.encode(_SetKeyCmd("set_key", key))
                )

            async def fill_cart(quantities: Mapping[ShopVariantId, int]) -> str:
                lines: list[_BridgeLine] = []
                for variant, quantity in quantities.items():
                    lines.append(_BridgeLine(variant, quantity))
                done = json_utils.object_or_empty(
                    await _php_rpc(
                        process,
                        shops,
                        msgspec.json.encode(_FillCartCmd("fill_cart", lines)),
                    )
                )
                return str(done["cart"])

            async def buy_abroad(
                cart: str, country: CountryCode, details: Mapping[str, str]
            ) -> Pressed:
                done = json_utils.object_or_empty(
                    await _php_rpc(
                        process,
                        shops,
                        msgspec.json.encode(
                            _BuyAbroadCmd(
                                op="buy_abroad",
                                cart=cart,
                                country=country,
                                details=dict(details),
                            )
                        ),
                    )
                )
                leads = done.get("leads_to")
                return Pressed(
                    leads if isinstance(leads, str) else None, str(done.get("says", ""))
                )

            async def look_at_cart(cart: str) -> str:
                done = json_utils.object_or_empty(
                    await _php_rpc(
                        process,
                        shops,
                        msgspec.json.encode(_LookAtCartCmd("look_at_cart", cart)),
                    )
                )
                return str(done.get("text", ""))

            async def countries() -> list[str]:
                now = int(shops.clock[0].timestamp())
                done = json_utils.object_or_empty(
                    await _php_rpc(
                        process,
                        shops,
                        msgspec.json.encode(_CountriesCmd("countries", now)),
                    )
                )
                return [
                    str(each) for each in json_utils.list_or_empty(done["countries"])
                ]

            yield DrivenExtension(
                put_in_key=put_in_key,
                fill_cart=fill_cart,
                buy_abroad=buy_abroad,
                look_at_cart=look_at_cart,
                countries=countries,
            )
        finally:
            if process.stdin is not None:
                process.stdin.close()
            await process.wait()

    return Extension(name=name, open=open_php)


WOOCOMMERCE = php_extension("WooCommerce's", f"https://{SHOP}/cart")
MAGENTO = php_extension("Magento's", f"https://{SHOP}/checkout/cart")
EXTENSIONS = (FAKE, WOOCOMMERCE, MAGENTO)


# --- its key, and a request of our own making ----------------------------------------


async def new_key(shops: Shops, number: int = 0, shop: ShopDomain = SHOP) -> str:
    """The merchant makes one on its page, which shows it. `number`: of the change the
    page showed, 0 before the first."""
    answer = await send(shops, "selling/key", {"number": str(number)}, shop)
    assert answer.status_code == 200, answer.text
    found = re.search(r"shop_[0-9a-f]{32}\.[A-Za-z0-9_-]{43}", answer.text)
    assert found is not None, answer.text
    return found.group(0)


async def ask(
    shops: Shops, key: str, body: Mapping[str, object], *, signed_with: str = ""
) -> httpx2.Response:
    """`signed_with`: another secret than the key's."""
    shop, _, secret = key.partition(".")
    raw = msgspec.json.encode(body)
    signed = signature(signed_with or secret, "POST", CHECKOUTS, raw)
    return await shops.wired.control.post(
        f"http://mor{CHECKOUTS}",
        content=raw,
        headers={SHOP_HEADER: shop, SIGNATURE_HEADER: signed},
    )


async def ask_countries(shops: Shops, key: str) -> httpx2.Response:
    shop, _, secret = key.partition(".")
    signed = signature(secret, "GET", COUNTRIES, b"")
    return await shops.wired.control.get(
        f"http://mor{COUNTRIES}", headers={SHOP_HEADER: shop, SIGNATURE_HEADER: signed}
    )


async def ask_standing(shops: Shops, key: str, checkout: str) -> httpx2.Response:
    shop, _, secret = key.partition(".")
    path = f"{CHECKOUTS}/{checkout}"
    signed = signature(secret, "GET", path, b"")
    return await shops.wired.control.get(
        f"http://mor{path}", headers={SHOP_HEADER: shop, SIGNATURE_HEADER: signed}
    )
