"""What every form POST of ours shares: the cross-site guard and decoding
the form into its record, with the file beside it where it carries one."""

from dataclasses import dataclass
from urllib.parse import parse_qsl, urlsplit

import msgspec
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response


def same_origin(request: Request) -> bool:
    """The cross-site guard for every POST that no bearer signs: the browser's
    Origin must name the host the request was sent to. The staff pages have no login
    yet, so a SameSite cookie guards the merchants' alone (docs/design-sign-in.md
    §3)."""
    origin = request.headers.get("origin")
    host = request.headers.get("host")
    if origin is None or host is None:
        return False
    return urlsplit(origin).netloc == host


def whole_number(text: str, max_digits: int) -> int | None:
    """What a person typed, if it is one: digits 0 to 9 alone."""
    if not (text.isascii() and text.isdigit() and len(text) <= max_digits):
        return None
    return int(text)


async def typed_fields(request: Request) -> dict[str, str]:
    """What was typed, to show it again in a form that is refused."""
    try:
        body = (await request.body()).decode("utf-8")
    except UnicodeDecodeError:
        return {}
    return dict(parse_qsl(body, strict_parsing=False))


async def read_form[T](request: Request, form_type: type[T]) -> T | None:
    """A URL-encoded form into its record, or None if it is not one."""
    body = await request.body()
    try:
        fields = dict(parse_qsl(body.decode("utf-8"), strict_parsing=False))
        return msgspec.convert(fields, form_type)
    except UnicodeDecodeError, msgspec.ValidationError:
        return None


async def posted_form[T](request: Request, form_type: type[T]) -> T | Response:
    """The form of a POST from our own pages, or the answer that refuses it."""
    if not same_origin(request):
        return Response("cross-site POST refused", status_code=403)
    sent = await read_form(request, form_type)
    if sent is None:
        return Response("bad form", status_code=400)
    return sent


FILE_FIELD = "file"


@dataclass(frozen=True)
class Upload[T]:
    form: T
    body: bytes


@dataclass(frozen=True)
class TooLarge:
    """Refused by the length the request states, before any of it is read."""


async def read_upload[T](
    request: Request, form_type: type[T], max_bytes: int
) -> Upload[T] | TooLarge | None:
    """A multipart form with one file, named `FILE_FIELD`, or None if it is not
    one. `max_bytes` is of the whole request; up to 1 MB Starlette keeps the file
    in memory, and a larger one it writes to disk from a thread. The server hands
    over no more than the stated length, so a request without one (no browser
    sends such) is refused too."""
    stated = request.headers.get("content-length", "")
    if not (stated.isascii() and stated.isdigit()):
        return None
    if int(stated) > max_bytes:
        return TooLarge()
    fields: dict[str, str] = {}
    body: bytes | None = None
    try:
        async with request.form(max_files=1, max_fields=20) as sent:
            for name, value in sent.multi_items():
                if not isinstance(value, UploadFile):
                    fields[name] = value
                elif name == FILE_FIELD:
                    body = await value.read()
        form = msgspec.convert(fields, form_type)
    except HTTPException, msgspec.ValidationError:
        return None
    if body is None:
        return None
    return Upload(form, body)
