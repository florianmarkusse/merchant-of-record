"""One call to a vendor, as every client makes it. What a status below 500 means is the
vendor's own, so its module says it."""

import asyncio
from datetime import timedelta

import httpx2

from mor.vendor_failures import OutcomeUnknown, Unavailable


async def answer_to(
    http: httpx2.AsyncClient, timeout: timedelta, request: httpx2.Request
) -> httpx2.Response | Unavailable | OutcomeUnknown:
    """Any answer but a failure of the vendor's own:

    - connection refused or no such host: `Unavailable`, it never left;
    - a timeout, a dropped connection or a 5xx: `OutcomeUnknown`."""
    try:
        async with asyncio.timeout(timeout.total_seconds()):
            response = await http.send(request)
    except httpx2.ConnectError as error:
        return Unavailable(repr(error))
    except (httpx2.TransportError, TimeoutError) as error:
        return OutcomeUnknown(repr(error))
    if response.status_code >= 500:
        return OutcomeUnknown(f"status {response.status_code}")
    return response
