"""What of the local server a tunnel may show (docs/design-test-setup.md §2): our app's
pages in a shop's admin, a shop platform's webhooks, and the files those pages load. The
staff pages and the fakes have no login, so everything else is a 404 here.

    uv run scripts/shop_gateway.py            # on 127.0.0.1:8750, before SELF_URL

A tunnel is pointed at this address, never at the server's own.
"""

import os
import re
from collections.abc import Mapping

import httpx2
import uvicorn
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from mor.config import load_settings


HOST = "127.0.0.1"
PORT = 8750
METHODS = ("GET", "HEAD", "POST")
TIMEOUT_SECONDS = 30
# Whole segments of these letters only: nothing encoded, empty, or made of dots.
SHOWN = re.compile(r"/(shops|webhooks/shop|static)(/[A-Za-z0-9_-][A-Za-z0-9_.-]*)+")
# About one connection and not the message, or worked out anew here.
OWN = frozenset(
    {
        "accept-encoding",
        "connection",
        "content-encoding",
        "content-length",
        "host",
        "keep-alive",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)


def is_shown(raw_path: bytes) -> bool:
    """`raw_path`: as it was sent, before anything decoded it."""
    return SHOWN.fullmatch(raw_path.decode("latin-1")) is not None


def _passed_on(headers: Mapping[str, str]) -> dict[str, str]:
    kept: dict[str, str] = {}
    for name, value in headers.items():
        if name.lower() not in OWN:
            kept[name] = value
    return kept


async def _answer(
    request: Request, server_url: str, http: httpx2.AsyncClient
) -> Response:
    raw_path = request.scope["raw_path"]
    assert isinstance(raw_path, bytes)  # uvicorn always gives it
    if request.method not in METHODS or not is_shown(raw_path):
        return PlainTextResponse("Not found", status_code=404)
    query = request.url.query
    address = f"{server_url}{raw_path.decode('ascii')}"
    try:
        answer = await http.request(
            request.method,
            f"{address}?{query}" if query else address,
            content=await request.body(),
            headers=_passed_on(request.headers),
        )
    except httpx2.TransportError as error:
        return PlainTextResponse(f"No server: {type(error).__name__}", status_code=502)
    return Response(answer.content, answer.status_code, _passed_on(answer.headers))


def make_gateway(server_url: str, http: httpx2.AsyncClient) -> ASGIApp:
    async def gateway(scope: Scope, receive: Receive, send: Send) -> None:
        assert scope["type"] == "http"  # uvicorn runs without the other kinds
        response = await _answer(Request(scope, receive), server_url, http)
        await response(scope, receive, send)

    return gateway


if __name__ == "__main__":
    uvicorn.run(
        make_gateway(
            load_settings(os.environ).self_url,
            httpx2.AsyncClient(timeout=TIMEOUT_SECONDS),
        ),
        host=HOST,
        port=PORT,
        lifespan="off",
        ws="none",
    )
