import pytest
from email_kit.smtp import SmtpSettings

from mor.config import (
    DEFAULT_SELF_URL,
    DEV_SECRET_KEYS,
    Environment,
    Settings,
    load_settings,
)
from tests.helpers import KEYS


MAIL = {
    "SMTP_HOST": "mail.example",
    "SMTP_PORT": "587",
    "SMTP_USER": "mor",
    "SMTP_PASSWORD": "synthetic",
    "EMAIL_FROM": "Shop <no-reply@shops.example>",
}


def test_defaults_to_dev_and_the_local_dev_database() -> None:
    assert load_settings({}) == Settings(
        environment=Environment.DEV,
        database_url="postgresql:///mor_dev",
        self_url=DEFAULT_SELF_URL,
        fake_psp_origin="http://localhost:8741",
        storefront_origin="http://{slug}.localhost:8741",
        secret_keys=KEYS,
    )


def test_reads_environment_and_database_url() -> None:
    settings = load_settings(
        {
            "ENVIRONMENT": "prod",
            "DATABASE_URL": "postgresql:///other",
            "SELF_URL": "http://127.0.0.1:9000/",
            "SECRET_KEYS": DEV_SECRET_KEYS,
            "STOREFRONT_ORIGIN": "https://{slug}.shops.example",
            **MAIL,
        }
    )
    assert settings == Settings(
        environment=Environment.PROD,
        database_url="postgresql:///other",
        self_url="http://127.0.0.1:9000",
        fake_psp_origin="http://localhost:9000",
        storefront_origin="https://{slug}.shops.example",
        secret_keys=KEYS,
        smtp=SmtpSettings(
            host="mail.example",
            port=587,
            user="mor",
            password="synthetic",
            sender="Shop <no-reply@shops.example>",
        ),
        staff_sign_in_required=True,
    )


@pytest.mark.parametrize("environment", ["test", "prod"])
def test_no_secret_keys_are_refused_outside_dev(environment: str) -> None:
    with pytest.raises(ValueError, match="SECRET_KEYS"):
        load_settings({"ENVIRONMENT": environment})


def test_unknown_environment_is_refused_at_startup() -> None:
    with pytest.raises(ValueError, match="ENVIRONMENT"):
        load_settings({"ENVIRONMENT": "production"})


def test_prod_names_where_its_storefronts_are() -> None:
    env = {"ENVIRONMENT": "prod", "SECRET_KEYS": DEV_SECRET_KEYS}
    with pytest.raises(ValueError, match="STOREFRONT_ORIGIN"):
        load_settings(env)


@pytest.mark.parametrize(
    "origin",
    [
        "https://shops.example",
        "https://shops.example/{slug}",
        "https://{slug}.shops.example/",
        "ftp://{slug}.shops.example",
    ],
)
def test_an_address_without_a_host_per_storefront_is_refused(origin: str) -> None:
    with pytest.raises(ValueError, match="STOREFRONT_ORIGIN"):
        load_settings({"STOREFRONT_ORIGIN": origin})


def test_egress_ips_are_parsed_and_bad_ones_refused() -> None:
    settings = load_settings({"EGRESS_IPS": " 203.0.113.10 , 2001:db8::1/64 "})
    assert settings.egress_ips == ("203.0.113.10", "2001:db8::/64")
    with pytest.raises(ValueError, match="EGRESS_IPS"):
        load_settings({"EGRESS_IPS": "not-an-ip"})
    with pytest.raises(ValueError, match="EGRESS_IPS"):
        load_settings({"EGRESS_IPS": "203.0.113.10,"})


@pytest.mark.parametrize("name", list(MAIL))
def test_smtp_is_required_in_prod_optional_in_test_and_off_in_dev(name: str) -> None:
    env = {
        "SECRET_KEYS": DEV_SECRET_KEYS,
        "STOREFRONT_ORIGIN": "https://{slug}.shops.example",
        **MAIL,
    }
    assert load_settings({"ENVIRONMENT": "dev", **env}).smtp is None
    assert (
        load_settings({"ENVIRONMENT": "test", "SECRET_KEYS": DEV_SECRET_KEYS}).smtp
        is None
    )
    with pytest.raises(ValueError, match="SMTP_HOST"):
        load_settings(
            {
                "ENVIRONMENT": "test",
                "SECRET_KEYS": DEV_SECRET_KEYS,
                "SELF_URL": "https://sandbox.example",
            }
        )
    assert load_settings({"ENVIRONMENT": "test", **env}).smtp == SmtpSettings(
        host="mail.example",
        port=587,
        user="mor",
        password="synthetic",
        sender="Shop <no-reply@shops.example>",
    )
    del env[name]
    with pytest.raises(ValueError, match=name):
        load_settings({"ENVIRONMENT": "test", **env})
    with pytest.raises(ValueError, match=name):
        load_settings({"ENVIRONMENT": "prod", **env})


def test_staff_sign_in_is_required_outside_dev_and_optional_in_dev() -> None:
    assert load_settings({}).staff_sign_in_required is False
    assert load_settings({"STAFF_SIGN_IN": "1"}).staff_sign_in_required is True
    assert (
        load_settings(
            {"ENVIRONMENT": "test", "SECRET_KEYS": DEV_SECRET_KEYS}
        ).staff_sign_in_required
        is True
    )
    with pytest.raises(ValueError, match="STAFF_SIGN_IN"):
        load_settings(
            {
                "ENVIRONMENT": "test",
                "SECRET_KEYS": DEV_SECRET_KEYS,
                "STAFF_SIGN_IN": "0",
            }
        )
    with pytest.raises(ValueError, match="STAFF_SIGN_IN"):
        load_settings(
            {
                "ENVIRONMENT": "prod",
                "SECRET_KEYS": DEV_SECRET_KEYS,
                "STOREFRONT_ORIGIN": "https://{slug}.shops.example",
                "STAFF_SIGN_IN": "0",
                **MAIL,
            }
        )
