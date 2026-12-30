"""The frame of a merchant's pages, in its shop's admin (docs/design-storefront.md §9)
and behind our own sign-in (docs/design-sign-in.md §5).

In the admin it is the shell that the admin opens, which holds no data, and what stands
around each page its script (`ts/shop_app.ts`) fetches into it. The script puts a
fetched page's `#page` in the place of the shell's. Where a form is refused (422) it
keeps the page it has, and shows the answer's `role="alert"` at the form. Behind our
sign-in the browser shows the same pages by itself."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from html_builder import (
    Child,
    Html,
    a,
    body,
    div,
    document,
    h1,
    head,
    header,
    html,
    link,
    main,
    meta,
    nav,
    noscript,
    p,
    script,
    strong,
    title,
)
from starlette.responses import HTMLResponse, Response

from mor.ids import ShopAppId
from mor.shops.port import AdminFrame, RetryHeader
from mor.shops.records import ShopApp
from mor.web.csp import embedded_policy
from mor.web.staff_layout import static_url


NAME = "International shop"
SIGN_IN = "/sign-in"
HOME = "/merchant"  # whose pages a person who signed in to us has
OPEN_AGAIN = "Open the app again from your shop's admin."

# By the error `mor.web.shops.open_app` answers with; the script shows the last for
# whatever else goes wrong.
FAILURES = (
    ("not_installed", "Your shop does not have this app any more: install it again."),
    ("no_answer", f"Your shop gave us no answer. {OPEN_AGAIN}"),
    ("session_refused", f"Your session is over. {OPEN_AGAIN}"),
    ("failed", "That did not work, and nothing you typed is lost. Try it again."),
)


def base_of(app_id: ShopAppId) -> str:
    return f"/shops/{app_id}"


def shop_document(
    name: str, extra: list[Child], attrs: Mapping[str, str], *content: Child
) -> Html:
    return document(
        html(
            {"lang": "en"},
            head(
                {},
                meta({"charset": "utf-8"}),
                extra,
                meta(
                    {
                        "name": "viewport",
                        "content": "width=device-width, initial-scale=1",
                    }
                ),
                title({}, f"{name} · {NAME}"),
                link({"rel": "stylesheet", "href": static_url("css/shop.css")}),
            ),
            body(attrs, content),
        )
    )


def shell(app: ShopApp, frame: AdminFrame) -> Response:
    """The platform wants its own script before any other."""
    failures: list[Child] = []
    for error, words in FAILURES:
        failures.append(
            p(
                {
                    "class": "notice bad",
                    "role": "alert",
                    "data-failure": error,
                    "hidden": True,
                },
                words,
            )
        )
    page = shop_document(
        "Opening",
        [
            meta(
                {
                    "name": frame.client_id_meta,
                    "content": str(app.client_id or ""),
                }
            ),
            script({"src": frame.script_url}),
            script({"src": static_url("js/shop_app.js"), "type": "module"}),
        ],
        {"data-base": base_of(app.id)},
        div({"id": "failures"}, failures),
        div(
            {"id": "page"},
            main(
                {},
                h1({}, NAME),
                p({"role": "status"}, "Opening…"),
                noscript({}, p({}, "This app needs JavaScript in your browser.")),
            ),
        ),
    )
    policy = embedded_policy(frame.script_url, frame.framed_by)
    return HTMLResponse(page.markup, headers={"Content-Security-Policy": policy})


@dataclass(frozen=True)
class MenuLink:
    address: str
    words: str
    is_current: bool = False


def shop_page(
    menu: Sequence[MenuLink],
    heading: str,
    said: str | None,
    refused: str | None,
    *content: Child,
) -> Response:
    """`refused`: why the form that this page answers did nothing."""
    links: list[Child] = []
    for each in menu:
        current = "page" if each.is_current else None
        links.append(a({"href": each.address, "aria-current": current}, each.words))
    page = shop_document(
        heading,
        [],
        {},
        div(
            {"id": "page"},
            header({"class": "top"}, nav({"aria-label": "Pages"}, links)),
            main(
                {},
                h1({"tabindex": "-1"}, heading),
                p({"role": "status"}, strong({}, said)) if said else None,
                p({"class": "notice bad", "role": "alert"}, refused)
                if refused
                else None,
                content,
            ),
        ),
    )
    return HTMLResponse(
        page.markup,
        status_code=200 if refused is None else 422,
        headers={"Cache-Control": "no-store"},
    )


# --- why there is no page ------------------------------------------------------------


def _refusal(
    status: int, heading: str, words: str, headers: Mapping[str, str] | None = None
) -> Response:
    page = shop_document(
        heading,
        [],
        {},
        div(
            {"id": "page"},
            main(
                {},
                h1({"tabindex": "-1"}, heading),
                p({"class": "notice bad", "role": "alert"}, words),
            ),
        ),
    )
    return HTMLResponse(page.markup, status_code=status, headers=headers)


def not_found() -> Response:
    return _refusal(404, "Not found", "There is no such page here any more.")


def no_shop() -> Response:
    """The shell, opened outside a shop's admin."""
    return _refusal(400, NAME, "Open this app from your shop's admin.")


def session_over(retry: RetryHeader) -> Response:
    return _refusal(401, "Your session is over", OPEN_AGAIN, {retry.name: retry.value})


def not_connected() -> Response:
    return _refusal(409, "Your shop is not connected", OPEN_AGAIN)


def shop_gone() -> Response:
    """As `not_connected`, to someone who signed in to us: no admin opens our app."""
    return _refusal(
        409,
        "Your shop is not connected",
        "We cannot read your shop any more. Write to us, and we connect it again.",
    )
