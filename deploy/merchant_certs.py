#!/usr/bin/python3
"""Runs ON the server as root, each minute: gets a certificate for every address of a
merchant's own that may have one (docs/design-in-shop.md §3), and puts it where nginx
reads it by the name a browser asks for (`nginx-mor.conf`), so no reload is needed.

    mor-merchant-certs --folder DIR --group www-data --letsencrypt /etc/letsencrypt \
        --certbot /usr/bin/certbot --webroot DIR -- COMMAND THAT PRINTS THE NAMES

Certbot's own timer renews them; a renewed one is copied by the next run. A name whose
certificate cannot be had, or is not renewed in time, is tried again after 1 hour, then
2, 4 and so on up to a day, as the authority allows few failures. Each try that fails
ends the run with 1, which alerts. Standard library only, Python 3.12+ (the server's
python3).
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path


# What may stand in a path and after certbot's options, whatever the app printed.
NAME = re.compile(r"[a-z0-9][a-z0-9-]*(\.[a-z0-9][a-z0-9-]*)+")
# Certbot renews 30 days before the end, so one this near it was not renewed.
RENEWED_BEFORE = timedelta(days=14)
LONGEST_WAIT_HOURS = 24
# Stands for the list of names itself: no name is without a dot.
THE_LIST = "names"


@dataclass(frozen=True, kw_only=True)
class Setup:
    folder: Path  # nginx reads <name>.pem here
    group: str  # nginx's workers
    letsencrypt: Path
    certbot: str
    webroot: str


def _failures(setup: Setup, name: str) -> Path:
    return setup.folder / "failures" / name


def may_try(setup: Setup, name: str, now: datetime) -> bool:
    noted = _failures(setup, name)
    if not noted.is_file():
        return True
    count = len(noted.read_text())
    hours = min(2 ** min(count - 1, 10), LONGEST_WAIT_HOURS)
    return now.timestamp() >= noted.stat().st_mtime + hours * 3600


def note_failure(setup: Setup, name: str, now: datetime) -> None:
    """One mark for each in a row; the file's time is the last one's."""
    noted = _failures(setup, name)
    with noted.open("a") as file:
        file.write("x")
    os.utime(noted, (now.timestamp(), now.timestamp()))


def forget_failures(setup: Setup, name: str) -> None:
    _failures(setup, name).unlink(missing_ok=True)


def lasts(pem: Path) -> bool:
    """Whether it is there and will not end soon."""
    if not pem.is_file():
        return False
    seconds = str(int(RENEWED_BEFORE.total_seconds()))
    shown = subprocess.run(
        ["openssl", "x509", "-noout", "-checkend", seconds, "-in", str(pem)],
        stdout=subprocess.DEVNULL,
        check=False,
    )
    return shown.returncode == 0


def copy_certificate(setup: Setup, name: str) -> None:
    """Key and chain in one file, renamed into place, so nginx never reads a new one
    with an old other."""
    live = setup.letsencrypt / "live" / name
    if not (live / "fullchain.pem").is_file():
        return
    both = (live / "privkey.pem").read_bytes() + (live / "fullchain.pem").read_bytes()
    target = setup.folder / f"{name}.pem"
    if target.is_file() and target.read_bytes() == both:
        return
    partial = setup.folder / f"{name}.partial"
    partial.unlink(missing_ok=True)
    with open(os.open(partial, os.O_WRONLY | os.O_CREAT, 0o600), "wb") as file:
        file.write(both)
    shutil.chown(partial, group=setup.group)
    partial.chmod(0o640)
    partial.replace(target)
    print(f"{name}: certificate in place")


def get_certificate(setup: Setup, name: str) -> bool:
    done = subprocess.run(
        [
            setup.certbot,
            "certonly",
            "--webroot",
            f"--webroot-path={setup.webroot}",
            "--non-interactive",
            "--agree-tos",
            "--register-unsafely-without-email",
            f"--cert-name={name}",
            f"--domain={name}",
        ],
        check=False,
    )
    return done.returncode == 0


def remove_ended(setup: Setup, wanted: list[str]) -> None:
    """A name that is no longer a merchant's keeps its certificate while that lasts, so
    one that comes back needs no new one; then it goes, as its renewal fails."""
    for pem in sorted(setup.folder.glob("*.pem")):
        name = pem.name.removesuffix(".pem")
        if name in wanted or lasts(pem):
            continue
        subprocess.run(
            [setup.certbot, "delete", "--non-interactive", f"--cert-name={name}"],
            check=False,
        )
        pem.unlink()
        forget_failures(setup, name)
        print(f"{name}: certificate removed")


def wanted_names(command: list[str]) -> list[str] | None:
    """None: the app gave no list, which is not an empty one."""
    asked = subprocess.run(command, stdout=subprocess.PIPE, text=True, check=False)
    if asked.returncode != 0:
        return None
    names: list[str] = []
    for line in asked.stdout.splitlines():
        if NAME.fullmatch(line) is None:
            print(f"no name: {line!r}", file=sys.stderr)
            return None
        names.append(line)
    return names


def run(setup: Setup, names_command: list[str], now: datetime) -> int:
    setup.folder.mkdir(mode=0o750, parents=True, exist_ok=True)
    shutil.chown(setup.folder, group=setup.group)
    (setup.folder / "failures").mkdir(mode=0o700, exist_ok=True)

    names = wanted_names(names_command)
    if names is None:
        # Asked again each minute, but told of no more often than a name's failure.
        if not may_try(setup, THE_LIST, now):
            return 0
        note_failure(setup, THE_LIST, now)
        print("the app gave no list of names", file=sys.stderr)
        return 1
    forget_failures(setup, THE_LIST)

    failed = False
    for name in names:
        copy_certificate(setup, name)
        if lasts(setup.folder / f"{name}.pem"):
            forget_failures(setup, name)
            continue
        if not may_try(setup, name, now):
            continue
        if get_certificate(setup, name):
            copy_certificate(setup, name)
        if lasts(setup.folder / f"{name}.pem"):
            forget_failures(setup, name)
        else:
            note_failure(setup, name, now)
            print(f"{name}: no certificate", file=sys.stderr)
            failed = True
    remove_ended(setup, names)
    return 1 if failed else 0


def main(argv: list[str], now: datetime) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--folder", required=True, type=Path)
    parser.add_argument("--group", required=True)
    parser.add_argument("--letsencrypt", required=True, type=Path)
    parser.add_argument("--certbot", required=True)
    parser.add_argument("--webroot", required=True)
    parser.add_argument("names_command", nargs="+")
    args = parser.parse_args(argv)
    setup = Setup(
        folder=args.folder,
        group=args.group,
        letsencrypt=args.letsencrypt,
        certbot=args.certbot,
        webroot=args.webroot,
    )
    return run(setup, args.names_command, now)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], datetime.now(UTC)))
