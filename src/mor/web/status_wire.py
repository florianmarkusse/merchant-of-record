"""What the waiting script (`ts/`) polls on the checkout and order pages: the
page's state as one string, compared with the one the page was drawn with."""

from collections.abc import Mapping

import msgspec
from starlette.responses import Response


class _StatusOut(msgspec.Struct, frozen=True, forbid_unknown_fields=True):
    status: str


def status_response(status: str, headers: Mapping[str, str]) -> Response:
    return Response(
        msgspec.json.encode(_StatusOut(status)),
        media_type="application/json",
        headers=headers,
    )
