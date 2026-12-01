"""Nothing in a Hypothesis run is timed (fuzzing.md): a test slower than
Hypothesis's 200 ms deadline, or slower than on its first run, fails on a busy
machine whatever the code does."""

from hypothesis import HealthCheck, settings


PROFILES = ("dev", "soak", "replay")


def test_no_profile_times_a_test() -> None:
    for name in PROFILES:
        profile = settings.get_profile(name)
        assert profile.deadline is None, name
        assert HealthCheck.too_slow in profile.suppress_health_check, name


def test_the_loaded_profile_times_no_test() -> None:
    """Also when HYPOTHESIS_PROFILE names one that is not listed above."""
    loaded = settings()
    assert loaded.deadline is None
    assert HealthCheck.too_slow in loaded.suppress_health_check


def test_every_profile_prints_the_blob_that_replays_a_failure() -> None:
    for name in PROFILES:
        assert settings.get_profile(name).print_blob, name
