"""Runs the demo shops (deploy/demo_shops/README.md), on the laptop and on VPS 2.
Standard library only, as the server has no project environment.

    shops.py up [--public]  make what is missing, build and start everything
    shops.py install        install both shops, or bring them up to date
    shops.py cert EMAIL     get or renew the Let's Encrypt certificate (VPS 2)
    shops.py down           stop everything, keeping the shops' data
    shops.py reset          delete both shops' data, so `up` and `install` start anew
"""

import base64
import os
import random
import shutil
import subprocess
import sys
from pathlib import Path


FOLDER = Path(__file__).resolve().parent
EXTENSIONS = FOLDER.parents[1] / "extensions"
DOMAINS = (
    "demo.bordertabby.com",
    "woo.demo.bordertabby.com",
    "magento.demo.bordertabby.com",
)
PASSWORDS = (
    "WORDPRESS_DB_PASSWORD",
    "WORDPRESS_ADMIN_PASSWORD",
    "MAGENTO_DB_PASSWORD",
    "MAGENTO_ADMIN_PASSWORD",
)
TOTP_SECRET = "MAGENTO_ADMIN_TOTP_SECRET"


def write_settings(state: Path, bind_address: str, rng: random.Random) -> None:
    """The passwords once, as the shops' data keeps them; the address every time."""
    passwords = state / "passwords.env"
    if not passwords.exists():
        lines = ""
        for name in PASSWORDS:
            # Magento wants a letter and a digit in an admin password.
            lines += f"{name}=a1{rng.randbytes(16).hex()}\n"
        totp_secret = base64.b32encode(rng.randbytes(20)).decode()
        lines += f"{TOTP_SECRET}={totp_secret}\n"
        with open(os.open(passwords, os.O_WRONLY | os.O_CREAT, 0o600), "w") as file:
            file.write(lines)
    (state / "address.env").write_text(f"BIND_ADDRESS={bind_address}\n")


def gather_build(state: Path, shop: str, extension_name: str) -> None:
    """One folder with all an image is built from, our extension as a merchant
    gets it: the shared PHP in lib/, no tests."""
    build = state / "build" / shop
    shutil.rmtree(build, ignore_errors=True)
    shutil.copytree(FOLDER / shop, build)
    shutil.copytree(FOLDER / "shared", build / "shared")
    no_tests = shutil.ignore_patterns("tests")
    extension = build / "bordertabby"
    shutil.copytree(EXTENSIONS / extension_name, extension, ignore=no_tests)
    shutil.copytree(EXTENSIONS / "php", extension / "lib", ignore=no_tests)


def self_signed_command(tls: Path) -> list[str]:
    names = ",".join(f"DNS:{domain}" for domain in DOMAINS)
    return [
        *("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes"),
        *("-days", "365", "-subj", f"/CN={DOMAINS[0]}"),
        *("-addext", f"subjectAltName={names}"),
        *("-keyout", str(tls / "privkey.pem"), "-out", str(tls / "fullchain.pem")),
    ]


def compose(state: Path, *args: str) -> list[str]:
    return [
        *("docker", "compose", "-f", str(FOLDER / "compose.yaml")),
        *("--env-file", str(state / "passwords.env")),
        *("--env-file", str(state / "address.env")),
        *args,
    ]


def certbot_command(state: Path, email: str) -> list[str]:
    command = compose(state, "run", "--rm", "certbot", "certonly", "--webroot")
    command += ["-w", "/var/www/letsencrypt", "--cert-name", DOMAINS[0]]
    command += ["--email", email, "--agree-tos", "--non-interactive"]
    command += ["--keep-until-expiring"]
    for domain in DOMAINS:
        command += ["-d", domain]
    return command


def run(command: list[str]) -> None:
    subprocess.run(command, check=True)


def up(state: Path, bind_address: str, rng: random.Random) -> None:
    for name in ("tls", "acme", "letsencrypt"):
        (state / name).mkdir(parents=True, exist_ok=True)
    write_settings(state, bind_address, rng)
    if not (state / "tls/fullchain.pem").exists():
        run(self_signed_command(state / "tls"))
    gather_build(state, "wordpress", "woocommerce")
    gather_build(state, "magento", "magento")
    run(compose(state, "up", "--build", "--detach", "--wait"))


def install(state: Path) -> None:
    www = ("exec", "-T", "--user", "www-data")
    # The shell in the container fills in the passwords, so none is on a command
    # line of the host's.
    wordpress = '/opt/demo/setup.sh "$ADMIN_PASSWORD"'
    magento = '/opt/demo/setup.sh "$DB_PASSWORD" "$ADMIN_PASSWORD" "$ADMIN_TOTP_SECRET"'
    run(compose(state, *www, "wordpress", "sh", "-c", wordpress))
    run(compose(state, *www, "magento", "sh", "-c", magento))
    run(compose(state, "restart", "wordpress", "magento", "magento-cron", "nginx"))


def cert(state: Path, email: str) -> None:
    run(certbot_command(state, email))
    # certbot writes as root, and its live/ folder holds links: copy from inside.
    copy = "cp -L /etc/letsencrypt/live/$0/*.pem /tls/"
    tls = f"{state / 'tls'}:/tls"
    run(
        compose(
            state,
            *("run", "--rm", "--volume", tls, "--entrypoint", "sh"),
            *("certbot", "-c", copy, DOMAINS[0]),
        )
    )
    run(compose(state, "exec", "-T", "nginx", "nginx", "-s", "reload"))


def main(argv: list[str], state: Path, rng: random.Random) -> int:
    if shutil.which("docker") is None:
        print("Docker with its compose plugin is needed.")
        return 1
    match argv:
        case ["up"]:
            up(state, "127.0.0.1", rng)
        case ["up", "--public"]:
            up(state, "0.0.0.0", rng)
        case ["install"]:
            install(state)
        case ["cert", email]:
            cert(state, email)
        case ["down"]:
            run(compose(state, "down"))
        case ["reset"]:
            run(compose(state, "down", "--volumes"))
        case _:
            print(__doc__)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], FOLDER / "state", random.SystemRandom()))
