import copy
import random
import uuid
from datetime import UTC, datetime, timedelta

from hypothesis import given, strategies

from mor.ids import RANDOM_BITS, new_uuid7


EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
CENTURY_US = 100 * 365 * 24 * 60 * 60 * 1_000_000
SINCE_EPOCH = strategies.integers(0, CENTURY_US).map(
    lambda microseconds: timedelta(microseconds=microseconds)
)


@given(since=SINCE_EPOCH, rng=strategies.randoms(use_true_random=False))
def test_an_id_is_a_uuid7_that_holds_its_moment(
    since: timedelta, rng: random.Random
) -> None:
    made = new_uuid7(EPOCH + since, rng)
    assert made.version == 7
    assert made.variant == uuid.RFC_4122
    assert made.int >> 80 == since // timedelta(milliseconds=1)


@given(since=SINCE_EPOCH, rng=strategies.randoms(use_true_random=True))
def test_an_id_keeps_every_random_bit_it_drew(
    since: timedelta, rng: random.Random
) -> None:
    """A session's link is its own bearer token (`mor.public_ids`)."""
    drawn = copy.copy(rng).getrandbits(RANDOM_BITS)
    made = new_uuid7(EPOCH + since, rng)
    high = (made.int >> 64) & ((1 << 12) - 1)
    low = made.int & ((1 << 62) - 1)
    assert high << 62 | low == drawn


def test_the_same_source_makes_the_same_ids_again(rng: random.Random) -> None:
    now = datetime(2043, 11, 18, 9, 30, tzinfo=UTC)
    first = copy.deepcopy(rng)
    again = copy.deepcopy(rng)
    ids = [new_uuid7(now, first) for _ in range(100)]
    assert ids == [new_uuid7(now, again) for _ in range(100)]
    assert len(set(ids)) == 100
