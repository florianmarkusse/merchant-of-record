"""Our pages in a shop's admin, asked for as the shell's script does: each request with
a new session of the platform's (docs/design-storefront.md §9)."""

import httpx2

from mor.ids import ShopDomain
from tests.shops.support import SHOP, Shops, session_token


def address(shops: Shops, path: str) -> str:
    return f"http://mor/shops/{shops.app.id}/{path}"


async def fetch(shops: Shops, path: str, shop: ShopDomain = SHOP) -> httpx2.Response:
    token = await session_token(shops, shop)
    return await shops.wired.control.get(
        address(shops, path), headers={"authorization": f"Bearer {token}"}
    )


async def send(
    shops: Shops, path: str, form: dict[str, str], shop: ShopDomain = SHOP
) -> httpx2.Response:
    """The form's own answer, before the page it leads to."""
    token = await session_token(shops, shop)
    return await shops.wired.control.post(
        address(shops, path), data=form, headers={"authorization": f"Bearer {token}"}
    )


async def enter(
    shops: Shops, path: str, form: dict[str, str], shop: ShopDomain = SHOP
) -> str:
    """The page a form leads to once it did its work."""
    answer = await send(shops, path, form, shop)
    assert answer.status_code == 303, (answer.status_code, answer.text)
    leads_to = answer.headers["location"].partition(f"{shops.app.id}/")[2]
    page = await fetch(shops, leads_to, shop)
    assert page.status_code == 200, page.text
    return page.text
