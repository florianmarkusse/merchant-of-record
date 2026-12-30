"""The Content-Security-Policy the app sends on every page of ours, in
every environment (decided 25-Nov-2026, AGENTS.md): dev, the browser smoke
suite and prod get the same header, so it cannot drift.

Our own scripts, styles and images come from 'self'; nothing inline. A
PSP's card fields bring their script and frames from the PSP's origins
(`mor.psp.registry.browser_origins`), and only those are added. The fakes
under /_fake/ stand for vendors with their own pages, so they get none.

The page that opens our app in a shop's admin has a policy of its own
(`embedded_policy`; docs/design-storefront.md §9), as only it may be framed and may
load that platform's script.
"""

from collections.abc import Sequence
from urllib.parse import urlsplit

from starlette.types import ASGIApp, Message, Receive, Scope, Send


HEADER = b"content-security-policy"
VENDOR_PREFIX = "/_fake/"


def _policy(
    scripts: Sequence[str],
    frames: str,
    framed_by: str,
    images: Sequence[str] = (),
    forms: Sequence[str] = (),
) -> str:
    sources = " ".join(scripts)
    directives = (
        "default-src 'self'",
        f"script-src 'self' {sources}".rstrip(),
        f"frame-src {frames}",
        "connect-src 'self'",
        " ".join(("img-src 'self'", *images)),
        "style-src 'self'",
        "font-src 'self'",
        " ".join(("form-action 'self'", *forms)),
        f"frame-ancestors {framed_by}",
        "base-uri 'none'",
        "object-src 'none'",
    )
    return "; ".join(directives)


def policy(psp_origins: tuple[str, ...]) -> str:
    return _policy(psp_origins, " ".join(psp_origins) or "'none'", "'none'")


def embedded_policy(script_url: str, framed_by: tuple[str, ...]) -> str:
    """`framed_by`: origins in full, as the platform's module made them from an address
    it took for a shop's."""
    script = urlsplit(script_url)
    origin = f"{script.scheme}://{script.netloc}"
    return _policy((origin,), "'none'", " ".join(framed_by))


def storefront_policy(checkout: str, images: tuple[str, ...]) -> str:
    """A storefront's pages show the pictures its shop's platform keeps, and the cart's
    form ends at `checkout`, another host, which a browser holds `form-action` to."""
    return _policy((), "'none'", "'none'", images, (checkout,))


def with_policy(app: ASGIApp, header: str) -> ASGIApp:
    """`app`, each of its responses outside /_fake/ carrying `header`, but for one that
    brings its own."""
    value = header.encode("ascii")

    async def wrapped(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or str(scope["path"]).startswith(VENDOR_PREFIX):
            await app(scope, receive, send)
            return

        async def send_with_policy(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                if not any(name.lower() == HEADER for name, _ in headers):
                    headers.append((HEADER, value))
                message = {**message, "headers": headers}
            await send(message)

        await app(scope, receive, send_with_policy)

    return wrapped
