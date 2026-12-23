"""The invoice's PDF renders in a process of its own (docs/design-payments.md
§6): what it may not do holds there, and its failure is ours."""

import asyncio
import socket
from pathlib import Path

import pytest

from mor.web.invoice_pdf import PdfNotRendered, invoice_pdf


# A PNG of one black pixel.
PIXEL = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108000000003a7e9b55"
    "0000000a49444154789c6360000000020001e221bc330000000049454e44ae426082"
)


def test_the_renderer_fetches_nothing_an_invoice_names(tmp_path: Path) -> None:
    picture = tmp_path / "pixel.png"
    picture.write_bytes(PIXEL)
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.setblocking(False)
        port = server.getsockname()[1]
        pdf = asyncio.run(
            invoice_pdf(
                "<!DOCTYPE html><p>2 × Linen shirt</p>"
                f'<img src="http://127.0.0.1:{port}/pixel.png">'
                f'<img src="{picture.as_uri()}">'
            )
        )
        with pytest.raises(BlockingIOError):  # nobody called
            server.accept()
    assert pdf.startswith(b"%PDF-")
    assert b"/Subtype /Image" not in pdf


def test_a_renderer_that_fails_raises() -> None:
    with pytest.raises(PdfNotRendered) as raised:
        asyncio.run(invoice_pdf(""))
    assert raised.value.returncode == 1
