"""How a fake vendor answers in JSON: from a record of its own wire format,
never from a dict."""

import msgspec
from starlette.responses import Response


def json_answer(record: msgspec.Struct, status: int = 200) -> Response:
    return Response(
        msgspec.json.encode(record), status_code=status, media_type="application/json"
    )
