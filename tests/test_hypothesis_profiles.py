"""Nothing in a Hypothesis run is timed, every profile prints its replayable
blob, and the replay profile draws only from the seed (fuzzing.md)."""

from fuzz_check.profiles import assert_hypothesis_profiles


PROFILES = ("dev", "soak", "replay")


def test_hypothesis_profiles() -> None:
    assert_hypothesis_profiles(PROFILES, replay_profile="replay")
