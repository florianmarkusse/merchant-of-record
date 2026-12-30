# BorderTabby backups

This folder holds the backups of https://sandbox.bordertabby.com. It is written
by `uv run python deploy/deploy.py backup-setup` in the merchant-of-record repo;
the full deploy guide is `deploy/README.md` there.

## What the files are

`mor-<UTC date and time>.tar.age`: one per night. Each is a tar, encrypted with
[age](https://age-encryption.org), holding:

- `mor.dump`: the whole PostgreSQL database (`pg_dump --format=custom`).
- `data/`: the server state directory (`/var/lib/mor/data`).

Do not copy them anywhere else, upload them, or commit them.

## How they get here

1. The server makes one every night at about 03:30 UTC (`mor-backup.timer`
   there) and keeps the last 14 days.
2. This laptop pulls new ones with the systemd user timer
   `mor-backup-pull.timer`, three times a day, and catches up after the laptop
   was off. This folder also keeps 14 days.

Check it:

```bash
systemctl --user list-timers mor-backup-pull.timer
journalctl --user -u mor-backup-pull -n 20
systemctl --user start mor-backup-pull   # pull right now
```

`deploy/deploy.py status` fails when the newest file here is more than 2 days
old.

## The keys

| What | Where | Notes |
|---|---|---|
| Decryption key (age private key) | `~/.config/mor/backup.key` | Keep a copy in your password manager: without it these files can never be opened. |
| Encryption key (age public key) | `deploy/backup-age.pub` in the repo, `/etc/mor/backup-age.pub` on the server | Public; it can only encrypt. |
| SSH key for pulling | `~/.ssh/mor_backup` (+ `.pub` in `deploy/backup-ssh.pub`) | No passphrase; on the server it can only read the backups folder (`rrsync -ro`). |

## Restoring

Test a backup into a local database `mor_restore` (never touches the server or
`mor_dev`):

```bash
uv run python deploy/deploy.py restore                  # the newest file here
uv run python deploy/deploy.py restore <file>.tar.age   # a specific one
```

Restoring onto a (new) server: copy `mor.dump` and `data/` there, stop
`mor.service` and `mor-worker.service`, run
`pg_restore --clean --if-exists --no-owner --role mor --dbname mor mor.dump` as
the `postgres` user, put `data/` in `/var/lib/mor/data` owned by `mor`, and
start the services.
