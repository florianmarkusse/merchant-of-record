# The test setup

Status: built (slice 3) on the laptop; the deploy waits for a
VPS (§1). A running copy with `ENVIRONMENT=test`: web (with the fakes
under `/_fake/`) and worker, its own database with synthetic data only,
where every flow can be walked by hand in every mode and the long fuzz
runs happen (`design-architecture.md` §6).

## 1. Where it runs

- **On the developer's laptop for now** (there is no server
  yet). Web on `127.0.0.1:8741`, bound to loopback only, so
  nothing is reachable from outside and the page needs no login yet.
- Database `mor_sandbox`, never `mor_dev` (local development) or
  a test database: both suites and the soak run on a cluster of their
  checkout's own (`tests/cluster.py`), not on the system one.
- **Deferred until a VPS exists:** `deploy/deploy.sh` (bootstrap, deploy,
  env, status), nginx with TLS on a subdomain, a login for the page
  (nginx basic auth; merchants will need one), the Healthchecks.io
  heartbeat. A heartbeat from a laptop that is off at night would only
  raise false alarms. The shape follows fruggals' `deploy/`.

## 2. Running it for real

- `python -m mor.web.serve`: uvicorn serving `make_app`, fakes mounted
  outside prod (refused in prod, as `make_app` already does).
- Setting `SELF_URL` (e.g. `http://127.0.0.1:8741`): the fake's webhooks
  go there over real HTTP, and seeded accounts reach the fakes at
  `SELF_URL/_fake/…`, as design-architecture §6 says ("the worker reaches
  them at the dev server's own address").
- `SECRET_KEYS`, required outside dev: what the secrets in the database are encrypted
  with (`mor.sealed`), as `number:key` pairs, each key 32 bytes in hex
  (`openssl rand -hex 32`). Everything started against one database needs the same
  value: server, worker, seed, migrations. A new key goes in front under the next
  number, and the old one stays until no row names it. Dev has a fixed dummy key.
  - The sandbox's is in `.env.sandbox` at the root of the main checkout, which git
    ignores. It is made once, and never over an existing file (`set -C` refuses that),
    as the secrets already stored could then not be read:
    `(umask 077; set -C; echo "SECRET_KEYS=1:$(openssl rand -hex 32)" > .env.sandbox)`.
    Nothing reads the file by itself: `uv run --env-file .env.sandbox python -m …`.
    If it is lost, make a new one and a new sandbox database.
  - Prod gets a key of its own, with a copy kept apart from the database backups. A
    backup with its key beside it is as good as unencrypted, and without the key every
    merchant has to open our app in its shop again, and our apps' own secrets are
    entered anew.
- Shopify reaches the laptop only through a tunnel, opened with the owner's yes and closed
  after: `cloudflared tunnel --url http://127.0.0.1:8750` before
  `scripts/shop_gateway.py`, which shows only our app's pages, the webhooks and their
  files. Its address is new each time, so a copy of `extensions/shopify/shopify.app.toml`
  with that address and the app's id is deployed first (`shopify app deploy`). The
  address can take a few minutes to resolve: a new tunnel does not help.
- Two processes, as in prod: the server and `python -m
  mor.messaging.worker`. On the laptop they run as systemd user units.
- Outside prod both restart when a `.py` file under `src/` changes:
  the server through uvicorn's `--reload` (with an app
  factory, `create_app`), the worker under `watchfiles.run_process`. A
  restart is a crash the worker is built to survive. A reload does not
  migrate, load markets or seed: run those by hand after a change that
  needs them.

## 3. Seed

`python -m mor.seed`, refused in prod, with the server running: an
account at the fake duty vendor and the fake carrier for every vendor the
market data names (pushing carriers subscribe their webhooks at the fake), one
fake PSP account per wiring with a default route, one fake bank account per
currency, a fake payout rail for VND (pushing, with keys) and one for USD (polled, without),
both paying out of those bank accounts,
and the Sandbox Shop merchant with its API
key and two products, one of them waiting for our HS code, and our app at the fake shop
platform per way it gives tokens, in a shop linked to that merchant. Synthetic data only.
Our app opens in that shop's admin at
`/_fake/shop/{flavour}/sandbox-{flavour}/sandbox-shop.example/admin`, with the flavours of
`mor.dev_vendors.shop`; its products are put there with `POST …/products`. To buy from
abroad in that shop, make a key in our app there (Sell in your shop), put it in with
`POST …/extension-key`, and fill a cart at `…/cart`. Running it again changes nothing: insert, and a
conflict means it was done.

## 4. The page

One HTML page under `/_fake/`, built with html-builder, working without
JavaScript, for the vendors' side of what a person tries by hand: per fake PSP
account, cut a settlement with a chosen fault and bank fault; per fake rail account, put
money in it (a payout waits until it is there) and settle its conversions; per refund the PSP
made, and per payout transfer the rail took, pay it, fail it or send its money back; per fake bank account, book its day; per
fake carrier account, bill its labels. The seed's keyed PSP accounts, the default one
included, leave a refund waiting for this page; the others pay at once.

Every POST is guarded against cross-site forgery: its `Origin` must name
the host it was sent to. There is no login or session cookie yet, so a
`SameSite` cookie would guard nothing; it comes with the login. Nothing of
it exists in prod.

## 5. Nightly soak

The shared runner `fuzz_check.soak_runner` (`uv run soak run`), its targets
data in `deploy/soak.toml`, run by a systemd user timer
(`deploy/mor-soak.timer`, 02:00, `Persistent=true`, so a night the laptop
was off runs at the next start; niced and on idle I/O, since that start
may be while it is in use; `uv run soak install` sets it up):

- It tests the last commit on `main`, in a git worktree of its own under
  `~/.local/state/soak/mor/`, never the working tree, so a half-edited
  file is never what runs at night.
- Its checkout has its own test cluster and `.hypothesis/`, so a pytest run
  by hand never drops a database under it. Two runs in one checkout take
  turns on the cluster's run lock (`tests/cluster.py`). The cluster stops
  when its last run ends, and its data goes with it.
- Targets, as plain data in `deploy/soak.toml`: one per flow fuzzer, one
  for the concurrent shipment runs, one for the browser smoke suite and one
  for the pure properties. Each gets an example budget (`SOAK_EXAMPLES`,
  read by the soak profile) sized from a measured run (the file's
  comment has the figures), stops at its first failure, and has a time
  limit only as a guard against a hang, at about twice its measured time.
  A target past its guard is killed with every process it started, or it
  would keep the run lock from the next one. Ending a target by its time
  limit instead lost failures pytest had already found.
- The targets are read from the tested commit's copy of `soak.toml`, not
  from the working tree's, so a target for an uncommitted test file
  cannot break a run against `main`.
- Every test file that uses Hypothesis is in a target, checked by
  `tests/test_soak_targets.py`.
- After the targets comes the replay check, about 22 minutes: each flow
  fuzzer twice on the seed, the traces compared (`design-replay.md`). Traces
  that differ are kept beside the log, and the alert says where they part.
- A fuzzer's "no advisory lock left held" check counts only the test's
  own database (`tests/test_helpers.py` pins it): the run holds its lock in
  another.
- A target is judged by its log: a `FAILED` line is a failure, else exit 0
  is a pass, else the run broke. A replay target whose traces differ did
  not replay, whatever else its log says. A target that does not pass sends
  a Telegram message to `TELEGRAM_CHAT_ID_SENSITIVE` as soon as it ends (token
  and chat id from `.env`, never committed): the commit, the seed and the
  log's path; for a failure also the failing test and the errors in its log
  with their `@reproduce_failure` blobs (as far as one message holds them),
  for a broken run the log's last line. Nothing is sent on a pass.
- Each run draws one Hypothesis seed, and every log opens with it, the
  commit, the budget and the Python and PostgreSQL versions.
  `SOAK_SEED=<seed> SOAK_REF=<commit> uv run soak run` (or `--seed` and
  `--ref`) reruns it.
- A run that ends any other way (stopped by SIGTERM, SIGINT or SIGHUP, or
  the runner failing once it has read `soak.toml`) sends one message on its
  way out, naming what it was doing and the targets it finished. The
  systemd unit has no time limit of its own; the targets' guards bound
  the run, since a unit limit can go stale and cut a run short before
  its alerts; nothing waits for the end of the run to alert.
- `uv run soak test-alert` sends one test message; `SOAK_QUICK=1`,
  `SOAK_DRY_ALERT=1` and `SOAK_REF=<commit>` are for checking the soak
  itself.

## 6. Still to build, when a VPS exists

`deploy/`, nginx, TLS, a login for the page, the heartbeat (§1).

## 7. Rules this applies

One environment setting decides fakes or real; registries refuse real
providers outside prod. Time only starts the soak. Seed and page are
idempotent; forms are answered with pages; every POST is guarded. No real
data anywhere. Server config, once there is a server, lives in the repo.
