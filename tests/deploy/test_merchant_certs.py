"""The server's job that gets merchants' addresses their certificates
(`deploy/merchant_certs.py`), against a stand-in for certbot."""

import grp
import os
import stat
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import deploy.merchant_certs


NOW = datetime(2027, 1, 15, 12, 0, tzinfo=UTC)
ABROAD = "abroad.fruit.example"
PAY = "checkout.fruit.example"

# Notes what it was asked; gives a certificate of as many days as `days` says, and none
# while that file is not there.
CERTBOT = """#!/bin/sh
echo "$*" >> "$(dirname "$0")/asked"
name=$(echo "$*" | sed 's/.*--cert-name=\\([^ ]*\\).*/\\1/')
live="$(dirname "$0")/letsencrypt/live/$name"
if [ "$1" = delete ]; then rm -r "$live"; exit 0; fi
[ -f "$(dirname "$0")/days" ] || exit 1
mkdir -p "$live"
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \\
    -keyout "$live/privkey.pem" -out "$live/fullchain.pem" \\
    -days "$(cat "$(dirname "$0")/days")" -subj "/CN=$name" 2>/dev/null
"""


@dataclass(frozen=True)
class Server:
    root: Path

    def run(self, now: datetime = NOW) -> int:
        return deploy.merchant_certs.main(
            [
                f"--folder={self.root / 'certs'}",
                f"--group={grp.getgrgid(os.getgid()).gr_name}",
                f"--letsencrypt={self.root / 'letsencrypt'}",
                f"--certbot={self.root / 'certbot'}",
                "--webroot=/var/www/letsencrypt",
                "--",
                "cat",
                str(self.root / "names"),
            ],
            now,
        )

    def wants(self, *names: str) -> None:
        (self.root / "names").write_text("".join(f"{name}\n" for name in names))

    def gives(self, days: int) -> None:
        (self.root / "days").write_text(str(days))

    def asked(self) -> int:
        asked = self.root / "asked"
        return len(asked.read_text().splitlines()) if asked.exists() else 0

    def pem(self, name: str) -> Path:
        return self.root / "certs" / f"{name}.pem"


def _server(root: Path) -> Server:
    certbot = root / "certbot"
    certbot.write_text(CERTBOT)
    certbot.chmod(0o755)
    return Server(root)


def test_a_name_gets_one_certificate_that_only_nginx_reads(tmp_path: Path) -> None:
    server = _server(tmp_path)
    server.wants(ABROAD, PAY)
    server.gives(90)
    assert server.run() == 0
    for name in (ABROAD, PAY):
        text = server.pem(name).read_text()
        assert "PRIVATE KEY" in text
        assert "BEGIN CERTIFICATE" in text
        assert stat.S_IMODE(server.pem(name).stat().st_mode) == 0o640
    assert server.run(NOW + timedelta(minutes=1)) == 0
    assert server.asked() == 2


def test_a_failed_name_waits_longer_each_time_and_holds_up_no_other(
    tmp_path: Path,
) -> None:
    server = _server(tmp_path)
    server.wants(ABROAD)
    assert server.run() == 1
    assert server.run(NOW + timedelta(minutes=59)) == 0
    assert server.asked() == 1
    assert server.run(NOW + timedelta(hours=1)) == 1
    assert server.run(NOW + timedelta(hours=2)) == 0
    assert server.asked() == 2

    server.gives(90)
    server.wants(ABROAD, PAY)
    assert server.run(NOW + timedelta(hours=2)) == 0
    assert server.pem(PAY).is_file()
    assert not server.pem(ABROAD).exists()
    assert server.run(NOW + timedelta(hours=3)) == 0
    assert server.pem(ABROAD).is_file()


def test_a_renewed_certificate_is_copied(tmp_path: Path) -> None:
    server = _server(tmp_path)
    server.wants(ABROAD)
    server.gives(90)
    assert server.run() == 0
    live = tmp_path / "letsencrypt" / "live" / ABROAD / "fullchain.pem"
    live.write_text(live.read_text() + "# renewed\n")
    assert server.run(NOW + timedelta(days=60)) == 0
    assert server.pem(ABROAD).read_text().endswith("# renewed\n")
    assert server.asked() == 1


def test_one_that_was_not_renewed_in_time_alerts(tmp_path: Path) -> None:
    server = _server(tmp_path)
    server.wants(ABROAD)
    server.gives(10)
    assert server.run() == 1
    assert server.pem(ABROAD).is_file()  # it serves while it lasts


def test_an_ended_name_keeps_its_certificate_while_that_lasts(tmp_path: Path) -> None:
    server = _server(tmp_path)
    server.wants(ABROAD)
    server.gives(90)
    assert server.run() == 0
    server.wants(PAY)
    server.gives(10)
    assert server.run() == 1
    assert server.pem(ABROAD).is_file()
    server.wants()
    assert server.run() == 0
    assert not server.pem(PAY).exists()
    assert not (tmp_path / "letsencrypt" / "live" / PAY).exists()


def test_no_list_removes_nothing_and_alerts_once_an_hour(tmp_path: Path) -> None:
    server = _server(tmp_path)
    server.wants(ABROAD)
    server.gives(10)
    assert server.run() == 1
    (tmp_path / "names").unlink()
    assert server.run() == 1
    assert server.run(NOW + timedelta(minutes=1)) == 0
    assert server.pem(ABROAD).is_file()


def test_a_line_that_is_no_name_reaches_neither_certbot_nor_a_path(
    tmp_path: Path,
) -> None:
    server = _server(tmp_path)
    server.gives(90)
    for line in ("../../etc/passwd", "--help", "*.fruit.example", "a b.example"):
        server.wants(line)
        server.run()
        assert server.asked() == 0
