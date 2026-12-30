"""How a fake vendor reads requests and answers: JSON from a record of its own wire
format, never from a dict, and minimal HTML pages."""

import msgspec
from html_builder import Child, body, document, head, html, link, meta, title
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response


class ErrorAnswer(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    error: str


def json_answer(record: msgspec.Struct, status: int = 200) -> Response:
    return Response(
        msgspec.json.encode(record), status_code=status, media_type="application/json"
    )


def error_response(status: int, code: str) -> Response:
    return json_answer(ErrorAnswer(code), status)


async def read_json[T](request: Request, body_type: type[T]) -> T | None:
    try:
        return msgspec.json.decode(await request.body() or b"{}", type=body_type)
    except msgspec.DecodeError:
        return None


def fake_page(page_title: str, *content: Child, status: int = 200) -> HTMLResponse:
    page = html(
        {"lang": "en"},
        head(
            {},
            meta({"charset": "utf-8"}),
            meta(
                {"name": "viewport", "content": "width=device-width, initial-scale=1"}
            ),
            link({"rel": "icon", "href": "data:,"}),
            title({}, page_title),
        ),
        body({}, content),
    )
    return HTMLResponse(document(page).markup, status_code=status)
