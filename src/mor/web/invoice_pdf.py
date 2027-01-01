"""The invoice as a PDF, through WeasyPrint (docs/design-payments.md §6),
from the same HTML as the page.

Rendering takes 16 ms for a short invoice and 159 ms for the longest a session
may have, which would stop every other request, so it runs in a process of its
own: this module, started with the document on stdin, gives the PDF on stdout.

WeasyPrint gets a URL fetcher that allows no protocol at all: nothing in
an invoice (a merchant's line names, a buyer's address) can make the
server fetch a URL or read a file. The stylesheet is handed over as text.
"""

import asyncio
import sys
from dataclasses import dataclass

from weasyprint import CSS, HTML
from weasyprint.urls import URLFetcher

from mor.web.invoice_html import INVOICE_CSS


@dataclass(eq=False)
class PdfNotRendered(Exception):
    """The child failed: a bug, whose traceback it wrote to our own stderr."""

    returncode: int | None


async def invoice_pdf(markup: str) -> bytes:
    """The PDF of a whole invoice document."""
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-m",
        "mor.web.invoice_pdf",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    pdf, _ = await child.communicate(markup.encode())
    if child.returncode != 0:
        raise PdfNotRendered(child.returncode)
    return pdf


def render_invoice_pdf(markup: str, css: str) -> bytes:
    # WeasyPrint makes an empty page of nothing.
    assert markup, "no document on stdin"
    fetcher = URLFetcher(allowed_protocols=())
    stylesheet = CSS(string=css, url_fetcher=fetcher)
    document = HTML(string=markup, url_fetcher=fetcher)
    return document.write_pdf(stylesheets=[stylesheet])


if __name__ == "__main__":
    markup = sys.stdin.buffer.read().decode()
    sys.stdout.buffer.write(render_invoice_pdf(markup, INVOICE_CSS.read_text()))
