"""The demo shops' control script (`deploy/demo_shops/shops.py`)."""

import random
import stat
from pathlib import Path

import deploy.demo_shops.shops
import deploy.deploy
from mor.dev_vendors.psp import CARD_APPROVES, CARD_ASKS_3DS, CARD_DECLINES


SHOPS = Path(deploy.demo_shops.shops.__file__).parent


def test_passwords_are_made_once_and_only_the_owner_reads_them(
    tmp_path: Path, rng: random.Random
) -> None:
    deploy.demo_shops.shops.write_settings(tmp_path, "127.0.0.1", rng)
    passwords = tmp_path / "passwords.env"
    first = passwords.read_text()
    assert stat.S_IMODE(passwords.stat().st_mode) == 0o600
    values: list[str] = []
    for line in first.splitlines():
        values.append(line.partition("=")[2])
    assert len(set(values)) == len(deploy.demo_shops.shops.PASSWORDS) + 1

    deploy.demo_shops.shops.write_settings(tmp_path, "0.0.0.0", rng)
    assert passwords.read_text() == first
    assert (tmp_path / "address.env").read_text() == "BIND_ADDRESS=0.0.0.0\n"


def test_built_extension_holds_the_shared_php_and_no_tests(tmp_path: Path) -> None:
    for shop, extension in (("wordpress", "woocommerce"), ("magento", "magento")):
        deploy.demo_shops.shops.gather_build(tmp_path, shop, extension)
        built = tmp_path / "build" / shop
        assert (built / "bordertabby/lib/Signing.php").is_file()
        assert (built / "shared/products.json").is_file()
        assert list(built.rglob("tests")) == []


def test_nginx_and_the_certificate_cover_every_shop_name() -> None:
    nginx = (SHOPS / "nginx/shops.conf").read_text()
    certbot = deploy.demo_shops.shops.certbot_command(Path("state"), "a@example.com")
    for domain in deploy.demo_shops.shops.DOMAINS:
        assert f"server_name {domain};" in nginx
        assert domain in certbot


def test_landing_page_links_every_shop_and_storefront_and_names_the_test_cards() -> (
    None
):
    page = (SHOPS / "landing/index.html").read_text()
    for domain in deploy.demo_shops.shops.DOMAINS[1:]:
        assert f'href="https://{domain}"' in page
    storefronts = 0
    for domain in deploy.deploy.DOMAINS:
        if "-demo." in domain:
            storefronts += 1
            assert f'href="https://{domain}"' in page
    assert storefronts == 4
    for number in (CARD_APPROVES, CARD_DECLINES, CARD_ASKS_3DS):
        assert number in page.replace(" ", "")
