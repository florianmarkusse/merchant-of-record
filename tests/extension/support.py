"""An extension of ours in a merchant's shop, as its merchant and its buyers use it
(docs/design-in-shop.md §2, §5). The protocol's tests drive each through these steps
alone, so that all behave alike: the fake shop's here, a real platform's beside it once
there is one."""

import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass

import httpx2
import msgspec

from mor.extension.signing import SHOP_HEADER, SIGNATURE_HEADER, signature
from mor.ids import CountryCode, ShopDomain, ShopVariantId
from tests.shops.pages import send
from tests.shops.support import SHOP, Shops, at_the_platform


CHECKOUTS = "/extension/v1/checkouts"


@dataclass(frozen=True)
class Pressed:
    """What a buyer got for "Buy from abroad"."""

    leads_to: str | None  # None: it stayed at its cart
    says: str


@dataclass(frozen=True, kw_only=True)
class Extension:
    """Each cart is known by its address in the shop."""

    name: str
    put_in_key: Callable[[Shops, str], Awaitable[None]]
    fill_cart: Callable[[Shops, Mapping[ShopVariantId, int]], Awaitable[str]]
    buy_abroad: Callable[[Shops, str, CountryCode], Awaitable[Pressed]]
    look_at_cart: Callable[[Shops, str], Awaitable[str]]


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


async def _buy_abroad(shops: Shops, cart: str, country: CountryCode) -> Pressed:
    answer = await shops.wired.control.post(
        f"{cart}/abroad", data={"country": str(country)}
    )
    if answer.status_code == 303:
        return Pressed(answer.headers["location"], "")
    assert answer.status_code in (409, 503), answer.text
    return Pressed(None, answer.text)


async def _look_at_cart(shops: Shops, cart: str) -> str:
    answer = await shops.wired.control.get(cart)
    assert answer.status_code == 200, answer.text
    return answer.text


FAKE = Extension(
    name="the fake shop's",
    put_in_key=_put_in_key,
    fill_cart=_fill_cart,
    buy_abroad=_buy_abroad,
    look_at_cart=_look_at_cart,
)
EXTENSIONS = (FAKE,)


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


async def ask_standing(shops: Shops, key: str, checkout: str) -> httpx2.Response:
    shop, _, secret = key.partition(".")
    path = f"{CHECKOUTS}/{checkout}"
    signed = signature(secret, "GET", path, b"")
    return await shops.wired.control.get(
        f"http://mor{path}", headers={SHOP_HEADER: shop, SIGNATURE_HEADER: signed}
    )
