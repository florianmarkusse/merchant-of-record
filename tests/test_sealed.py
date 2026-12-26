import random

import pytest

from mor.sealed import CannotOpen, parse_secret_keys, seal, unseal


OLD = "1:" + "11" * 32
NEW = "2:" + "22" * 32


def test_a_sealed_secret_opens_in_its_own_place_only(rng: random.Random) -> None:
    keys = parse_secret_keys(OLD)
    sealed = seal(keys, "shop:1:token", "tok_secret", rng)
    assert b"tok_secret" not in sealed
    assert unseal(keys, "shop:1:token", sealed, 1) == "tok_secret"
    with pytest.raises(CannotOpen):
        unseal(keys, "shop:2:token", sealed, 1)


def test_a_changed_secret_does_not_open(rng: random.Random) -> None:
    keys = parse_secret_keys(OLD)
    sealed = bytearray(seal(keys, "place", "tok_secret", rng))
    sealed[-1] ^= 1
    with pytest.raises(CannotOpen):
        unseal(keys, "place", bytes(sealed), 1)


def test_a_new_key_seals_while_the_old_one_still_opens(rng: random.Random) -> None:
    before = seal(parse_secret_keys(OLD), "place", "tok_secret", rng)
    keys = parse_secret_keys(f"{OLD},{NEW}")
    assert keys.current.number == 2
    assert unseal(keys, "place", before, 1) == "tok_secret"
    after = seal(keys, "place", "tok_secret", rng)
    with pytest.raises(CannotOpen):
        unseal(parse_secret_keys(OLD), "place", after, 2)


@pytest.mark.parametrize(
    "text", ["", "11", "1:zz", "1:1111", "0:" + "11" * 32, f"{OLD},{OLD}"]
)
def test_bad_keys_are_refused_without_being_shown(text: str) -> None:
    with pytest.raises(ValueError, match="SECRET_KEYS") as refused:
        parse_secret_keys(text)
    assert "1111" not in str(refused.value)


def test_keys_do_not_show_in_a_repr() -> None:
    assert "11" * 4 not in repr(parse_secret_keys(OLD))
