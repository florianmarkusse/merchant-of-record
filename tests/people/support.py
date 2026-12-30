"""Signing in as a browser does it, over HTTP (docs/design-sign-in.md)."""

import random
import re
from datetime import datetime

import httpx2
from postgresql_kit.connection import transaction

from mor.audit import Actor, ActorKind
from mor.db.connect import connect
from mor.ids import ActorId, CountryCode, MerchantId
from mor.merchants.store import create_merchant
from mor.public_ids import merchant_public_id
from tests.helpers import Wired


SITE = "http://mor"
STAFF = Actor(ActorKind.STAFF, ActorId("test"))


async def new_seller(
    url: str, name: str, now: datetime, rng: random.Random
) -> MerchantId:
    async with await connect(url) as conn, transaction(conn):
        seller = await create_merchant(
            conn, f"{name} Co.", name, CountryCode("VN"), 100, STAFF, now, rng
        )
    return seller.id


async def fetch(wired: Wired, path: str, token: str | None) -> httpx2.Response:
    wired.control.cookies.clear()
    headers = {} if token is None else {"cookie": f"session={token}"}
    return await wired.control.get(f"{SITE}{path}", headers=headers)


async def post(
    wired: Wired, path: str, form: dict[str, str], token: str | None = None
) -> httpx2.Response:
    headers = {"origin": SITE}
    if token is not None:
        headers["cookie"] = f"session={token}"
    # The client keeps no cookie: a test says which browser it is.
    wired.control.cookies.clear()
    answer = await wired.control.post(f"{SITE}{path}", data=form, headers=headers)
    wired.control.cookies.clear()
    return answer


async def give(wired: Wired, merchant_id: MerchantId, email: str) -> None:
    path = f"/staff/merchants/{merchant_public_id(merchant_id)}/people"
    answer = await post(wired, path, {"email": email})
    assert answer.status_code == 303, answer.text


async def ask(wired: Wired, email: str) -> str:
    """The address of the code's page."""
    answer = await post(wired, "/sign-in", {"email": email})
    assert answer.status_code == 303, answer.text
    return answer.headers["location"]


def newest_code(wired: Wired) -> str:
    found = re.search(r"\b[0-9]{6}\b", wired.mailbox[-1].body)
    assert found is not None, wired.mailbox[-1].body
    return found.group()


async def answer_with(wired: Wired, code_page: str, code: str) -> str | None:
    """The new session's token; None: refused, with the one answer there is."""
    answer = await post(wired, code_page, {"code": code})
    if answer.status_code == 422:
        assert "That is not the code, or it does not work any more" in answer.text
        assert "set-cookie" not in answer.headers
        return None
    assert answer.status_code == 303, answer.text
    assert answer.headers["location"] == "/merchant"
    found = re.match(r"session=([0-9a-f]{64});", answer.headers["set-cookie"])
    assert found is not None, answer.headers["set-cookie"]
    return found.group(1)


async def sign_in(wired: Wired, email: str) -> str:
    token = await answer_with(wired, await ask(wired, email), newest_code(wired))
    assert token is not None
    return token


async def home(wired: Wired, token: str | None) -> httpx2.Response:
    return await fetch(wired, "/merchant", token)
