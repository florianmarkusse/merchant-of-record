"""A shop's own words for its products, read into what our tables take, the same for
every platform (docs/design-storefront.md §4). What is left out or no such thing
becomes None: the variant then lacks it, and the merchant sees that. Pure."""

import math
import re
from datetime import timedelta
from fractions import Fraction
from typing import TypeIs

from conventions_core import json_utils

from mor.ids import BrandColor, CountryCode, HsCode, MerchantSku
from mor.money.amount import InvalidAmount, Money, parse_major
from mor.money.currency import Currency
from mor.vendor_failures import UndecodableBody


# No character of these belongs in a name, and PostgreSQL stores no NUL.
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")
_COUNTRY = re.compile(r"[A-Z]{2}")
_HS_CODE = re.compile(r"[0-9]{4,10}")
_COLOR = re.compile(r"#[0-9a-f]{6}")
_SECONDS = re.compile(r"[0-9]{1,4}")
_BIGGEST = 2**31 - 1  # an `integer` column's
_MOST_MINOR = 2**53  # far over any price, and exact in every JSON reader
SOONEST = timedelta(seconds=1)
LATEST = timedelta(hours=1)


def text(value: object) -> str | None:
    """One line, trimmed; None if nothing is left."""
    if not isinstance(value, str):
        return None
    line = _CONTROL.sub(" ", value).strip()
    return None if line == "" else line


def texts(value: object) -> tuple[str, ...] | None:
    """A list of names, in its order; None if it is no such list."""
    if not json_utils.is_list(value):
        return None
    found: list[str] = []
    for each in value:
        if not isinstance(each, str):
            return None
        found.append(text(each) or "")
    return tuple(found)


def is_count(value: object) -> TypeIs[int]:
    """A whole number that fits our columns; JSON's `true` is none."""
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and -_BIGGEST <= value <= _BIGGEST
    )


def is_price(value: object) -> TypeIs[int]:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 0 <= value <= _MOST_MINOR
    )


def sku(value: object) -> MerchantSku | None:
    found = text(value)
    return None if found is None else MerchantSku(found)


def weight_g(value: object) -> int | None:
    """Zero is how a shop says that it does not know."""
    return value if is_count(value) and value > 0 else None


def country(value: object) -> CountryCode | None:
    if not isinstance(value, str) or _COUNTRY.fullmatch(value) is None:
        return None
    return CountryCode(value)


def hs_code(value: object) -> HsCode | None:
    """Digits only, as we hold them: a shop writes `6204.49` too."""
    if not isinstance(value, str):
        return None
    digits = value.replace(".", "").replace(" ", "")
    return None if _HS_CODE.fullmatch(digits) is None else HsCode(digits)


def https_only(urls: tuple[str, ...]) -> tuple[str, ...]:
    """Our pages link to them, so any other address is left out."""
    kept: list[str] = []
    for url in urls:
        if url.startswith("https://"):
            kept.append(url)
    return tuple(kept)


def brand_color(value: object) -> BrandColor | None:
    if not isinstance(value, str) or _COLOR.fullmatch(value.lower()) is None:
        return None
    return BrandColor(value.lower())


def picture(value: object) -> str | None:
    """The address of one, as `https_only` takes it."""
    if not isinstance(value, str) or not value.startswith("https://"):
        return None
    return value


def retry_after(header: str | None) -> timedelta:
    """How long the platform asks us to wait, within reason."""
    if header is None or _SECONDS.fullmatch(header) is None:
        return SOONEST
    return wait_of(int(header))


def wait_of(seconds: float) -> timedelta:
    most = LATEST.total_seconds()
    return timedelta(
        seconds=math.ceil(min(max(seconds, SOONEST.total_seconds()), most))
    )


def weight_grams(raw_weight: object, unit_grams: Fraction) -> int | None:
    if raw_weight is None or isinstance(raw_weight, bool):
        return None
    try:
        weight = Fraction(str(raw_weight))
    except ValueError:
        return None
    if weight <= 0:
        return None
    return max(1, math.ceil(weight * unit_grams))


def price_of(raw_price: object, currency: Currency) -> Money | UndecodableBody:
    """Zeros at the end say nothing: `890000.00` is a price in VND too."""
    if isinstance(raw_price, bool) or not isinstance(raw_price, (int, float, str)):
        return UndecodableBody(f"price {raw_price!r}")
    written = str(raw_price)
    if "." in written:
        written = written.rstrip("0").removesuffix(".")
    parsed = parse_major(written, currency)
    if isinstance(parsed, InvalidAmount):
        return UndecodableBody(f"price {raw_price!r}")
    return parsed
