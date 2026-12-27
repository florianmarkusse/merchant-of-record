"""Which app answers at a host (docs/design-storefront.md §6): a storefront's
serves its pages alone, and ours none of them, so nothing of ours is ever under a
merchant's name."""

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from mor.config import Settings
from mor.storefront.addresses import slug_at


def by_host(settings: Settings, ours: ASGIApp, storefronts: ASGIApp) -> ASGIApp:
    async def wrapped(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            host = Headers(scope=scope).get("host", "")
            if slug_at(settings, host) is not None:
                await storefronts(scope, receive, send)
                return
        await ours(scope, receive, send)

    return wrapped
