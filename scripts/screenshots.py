"""Capture synthetic page states with Chromium and the invoice with WeasyPrint."""

import argparse
import asyncio
import random
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import Browser, Route, async_playwright

from mor.db.connect import connect
from mor.invoices.records import InvoiceSection
from mor.invoices.store import invoice_for_order, invoice_lines_of
from mor.orders.store import order_by_session
from mor.web.invoice_html import invoice_document
from mor.web.invoice_pdf import render_invoice_pdf
from tests.cluster import SUITE_LOCK, TEST_DB, only_run
from tests.helpers import TEST_URL, empty_tables, recreate_test_database
from tests.payments.support import Setup, approve_at_the_psp, drain, with_setup
from tests.web.page_states import WIRING, PageState, page_states


REPO = Path(__file__).resolve().parents[1]
CSS = REPO / "static" / "css"
INVOICE = "/o/{token}/invoice"
ORIGIN = "http://mor"


@dataclass(frozen=True)
class Styles:
    folder: str
    css: dict[str, str]


@dataclass(frozen=True)
class InvoiceSample:
    goods_lines: int
    html: str


async def _git(*args: str) -> str:
    process = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=REPO,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await process.communicate()
    if process.returncode:
        raise SystemExit(err.decode().strip())
    return out.decode()


async def _styles(against: str | None) -> list[Styles]:
    current = {path.name: path.read_text() for path in CSS.glob("*.css")}
    styles = [Styles("current", current)]
    if against is not None:
        commit = (
            await _git(
                "rev-parse", "--verify", "--end-of-options", f"{against}^{{commit}}"
            )
        ).strip()
        names = await _git("ls-tree", "--name-only", "-z", f"{commit}:static/css")
        older: dict[str, str] = {}
        for name in names.split("\0"):
            if name.endswith(".css"):
                older[name] = await _git("show", f"{commit}:static/css/{name}")
        styles.append(Styles(f"against-{commit[:12]}", older))
    return styles


async def _select(route: str, state: str | None) -> list[PageState]:
    await recreate_test_database()
    pages = await page_states(TEST_URL, random.Random(0))
    on_route = [page for page in pages if page.route == route]
    if not on_route:
        routes = "\n".join(sorted({page.route for page in pages}))
        raise SystemExit(f"No page states for {route!r}. Available routes:\n{routes}")
    if state is None:
        return on_route
    selected = [page for page in on_route if page.state == state]
    if not selected:
        states = "\n".join(page.state for page in on_route)
        raise SystemExit(
            f"No state {state!r} for {route!r}. Available states:\n{states}"
        )
    return selected


async def _invoice_samples() -> list[InvoiceSample]:
    samples: list[InvoiceSample] = []

    async def collect(setup: Setup) -> None:
        await approve_at_the_psp(setup)
        await drain(setup)
        async with await connect(TEST_URL) as conn:
            order = await order_by_session(conn, setup.session_id)
            assert order is not None
            invoice = await invoice_for_order(conn, order.id)
            assert invoice is not None
            lines = await invoice_lines_of(conn, invoice.id)
        goods_lines = sum(line.section == InvoiceSection.GOODS for line in lines)
        samples.append(
            InvoiceSample(goods_lines, invoice_document(invoice, lines, True).markup)
        )

    for goods_lines in (1, 100):
        await empty_tables(TEST_URL)
        await with_setup(
            TEST_URL, WIRING, collect, random.Random(0), line_count=goods_lines
        )
        assert samples[-1].goods_lines == goods_lines
    return samples


async def _serve(request: Route, html: str, styles: Styles) -> None:
    url = urlsplit(request.request.url)
    if url.scheme != "http" or url.netloc != "mor":
        await request.abort()
        return
    if url.path == "/":
        await request.fulfill(content_type="text/html; charset=utf-8", body=html)
        return
    if url.path in ("/static/checkout.svg", "/static/staff.svg"):
        await request.fulfill(path=REPO / url.path.lstrip("/"))
        return
    css = styles.css.get(url.path.removeprefix("/static/css/"))
    if url.path.startswith("/static/css/") and css is not None:
        await request.fulfill(content_type="text/css; charset=utf-8", body=css)
        return
    await request.abort()


async def _screenshots(
    browser: Browser, state: PageState, styles: Styles, folder: Path
) -> None:
    folder.mkdir(parents=True, exist_ok=True)

    async def serve(request: Route) -> None:
        await _serve(request, state.html, styles)

    for width in (390, 1200):
        for theme in ("light", "dark"):
            page = await browser.new_page(
                viewport={"width": width, "height": 900},
                color_scheme=theme,
                java_script_enabled=False,
            )
            await page.route("**/*", serve)
            await page.goto(ORIGIN)
            await page.evaluate("document.fonts.ready.then(() => undefined)")
            missing = await page.locator('link[rel="stylesheet"]').evaluate_all(
                "(links) => links.filter(link => !link.sheet).map(link => link.href)"
            )
            if missing:
                raise SystemExit(
                    f"{styles.folder} is missing linked stylesheets: {missing}"
                )
            await page.screenshot(path=folder / f"{width}-{theme}.png", full_page=True)
            await page.close()


def _slug(label: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-") or "home"


async def _write(
    output: Path,
    pages: list[PageState],
    samples: list[InvoiceSample],
    styles: list[Styles],
) -> None:
    folders: set[Path] = set()
    async with async_playwright() as driver:
        browser = await driver.chromium.launch()
        for state in pages:
            folder = output / _slug(state.route) / _slug(state.state)
            assert folder not in folders, (state.route, state.state)
            folders.add(folder)
            for version in styles:
                await _screenshots(browser, state, version, folder / version.folder)
        await browser.close()
    if samples:
        for version in styles:
            pdfs = output / _slug(INVOICE) / "pdf" / version.folder
            pdfs.mkdir(parents=True, exist_ok=True)
            for sample in samples:
                pdf = render_invoice_pdf(sample.html, version.css["invoice.css"])
                (pdfs / f"{sample.goods_lines}-lines.pdf").write_bytes(pdf)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "route", help="route pattern as written in the app, e.g. /c/{session_id}"
    )
    parser.add_argument(
        "state", nargs="?", help="exact state name; omit for all states of the route"
    )
    parser.add_argument(
        "--against", help="also render with the stylesheets from this Git revision"
    )
    parser.add_argument(
        "--output", required=True, type=Path, help="directory for the PNGs and PDFs"
    )
    args = parser.parse_args()
    styles = asyncio.run(_styles(args.against))
    with only_run(SUITE_LOCK, 2, databases=(TEST_DB,)):
        pages = asyncio.run(_select(args.route, args.state))
        samples = asyncio.run(_invoice_samples()) if args.route == INVOICE else []
    asyncio.run(_write(args.output, pages, samples, styles))
    print(args.output.resolve())


if __name__ == "__main__":
    main()
