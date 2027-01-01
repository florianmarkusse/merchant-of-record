"""Deploys BorderTabby sandbox (`sandbox.bordertabby.com`) from the laptop
(deploy/README.md).

The server is declared below as deploy-kit data; the kit runs the standard
commands (`deploy_kit/vps.py` lists them). BorderTabby's own subcommands:

    deploy.py migrate             run mor.db.migrate and mor.dev_vendors.migrate
    deploy.py load-markets        load docs/markets/ into the server database
    deploy.py seed                seed fake PSP/carrier/duty/bank/rail accounts
    deploy.py probe               run mor.probe to verify the worker is healthy
    deploy.py enroll-staff EMAIL  enroll a staff person (prints TOTP secret/QR)
"""

import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import deploy_kit.vps
from deploy_kit.config import (
    BackupSpec,
    DeployEnvironment,
    EnvSpec,
    EnvStatic,
    InstalledFile,
    SqlCheck,
    VpsDeployConfig,
)
from deploy_kit.remote import Failed, VpsContext, app_uv_run


# VPS 1 — BorderTabby sandbox (`docs/plan-demo.md` step 2).
HOST: Final = "159.195.147.238"
HOST_IPV6: Final = "2a0a:4cc0:c1:c6f6:e817:d7ff:febe:6c6c"
DEPLOY_USER: Final = "ubuntu"

DOMAINS: Final = (
    "sandbox.bordertabby.com",
    "fake-psp.sandbox.bordertabby.com",
    "shopify-demo.sandbox.bordertabby.com",
    "bigcommerce-demo.sandbox.bordertabby.com",
    "woo-demo.sandbox.bordertabby.com",
    "magento-demo.sandbox.bordertabby.com",
)

# The on-box checks read their moment as :'checked_at' (deploy-kit's SqlCheck),
# never the database's clock.
# Scheduled future deliveries (e.g. monthly payout runs) have `not_before` in
# the future, so stuckness and backlog count only due deliveries.
OUTBOX_STUCK: Final = """
    SELECT count(*), coalesce(string_agg(DISTINCT
        d.consumer::text || ': ' || coalesce(nullif(d.last_error, ''), 'no error yet'),
        '; '), '') || '; journalctl -u mor-worker'
    FROM outbox_delivery d
    WHERE d.handled_at IS NULL
      AND d.not_before < :'checked_at'::timestamptz - interval '10 minutes'
"""

OUTBOX_BACKLOG: Final = """
    SELECT count(*) || ' due, oldest '
        || coalesce(
            date_trunc(
                'second',
                :'checked_at'::timestamptz - min(d.not_before)
            )::text,
            '-'
        )
    FROM outbox_delivery d
    WHERE d.handled_at IS NULL
      AND d.not_before <= :'checked_at'::timestamptz
"""

# Payouts waiting past 3 days (local) or 7 days (SWIFT) since approval
# (`docs/design-payouts.md` §6, mirrors `mor.payouts.review.late_payouts`).
LATE_PAYOUTS: Final = """
    SELECT count(*),
           coalesce(
               string_agg(
                   m.display_name || ' (' || r.month || ', ' || p.state::text || ')',
                   ', '
                   ORDER BY d.decided_at, p.id
               ),
               ''
           )
    FROM merchant_payout p
    JOIN merchant_payout_decision d ON d.payout_id = p.id
    JOIN merchant_payout_run r ON r.id = p.run_id
    JOIN merchant m ON m.id = r.merchant_id
    WHERE p.state IN ('funding', 'instructed')
      AND d.decided_at <= CASE
            WHEN (SELECT c.method FROM payout_currency c
                  WHERE c.currency = p.currency
                  ORDER BY c.number DESC LIMIT 1) = 'swift'
            THEN :'checked_at'::timestamptz - interval '7 days'
            ELSE :'checked_at'::timestamptz - interval '3 days'
          END
"""

# Transfers whose money returned to the merchant's balance and have not been
# superseded by a later run (`docs/design-payouts.md` §6, mirrors
# `mor.payouts.review.not_arrived`).
NOT_ARRIVED_PAYOUTS: Final = """
    SELECT count(*),
           coalesce(
               string_agg(
                   m.display_name || ' (' || r.month || ', ' || i.state::text || ')',
                   ', '
                   ORDER BY i.updated_at DESC, i.id
               ),
               ''
           )
    FROM payout_instruction i
    JOIN merchant_payout p ON p.id = i.payout_id
    JOIN merchant_payout_run r ON r.id = p.run_id
    JOIN merchant m ON m.id = r.merchant_id
    WHERE i.state IN ('failed', 'returned', 'given_up')
      AND NOT EXISTS (
        SELECT 1 FROM merchant_payout_run later
        LEFT JOIN merchant_payout again ON again.run_id = later.id
        WHERE later.merchant_id = r.merchant_id
          AND later.updated_at > i.updated_at
          AND (later.state = 'nothing_due' OR again.state <> 'withdrawn')
      )
"""


def server_config() -> VpsDeployConfig:
    return VpsDeployConfig(
        project="mor",
        host=HOST,
        deploy_user=DEPLOY_USER,
        domains=DOMAINS,
        web_ports=(8741,),
        web_units=("mor",),
        worker_units=("mor-worker",),
        timer_units=(
            "mor-backup.timer",
            "mor-checks.timer",
            "mor-merchant-certs.timer",
        ),
        unit_files=(
            "mor.service",
            "mor-worker.service",
            "mor-backup.service",
            "mor-backup.timer",
            "mor-checks.service",
            "mor-checks.timer",
            "mor-merchant-certs.service",
            "mor-merchant-certs.timer",
        ),
        healthz_path="/healthz",
        env=EnvSpec(
            environment=DeployEnvironment.TEST,
            required=(
                "TELEGRAM_BOT_API_TOKEN",
                "TELEGRAM_CHAT_ID_SENSITIVE",
                "HEALTHCHECKS_PING_URL",
                "SMTP_HOST",
                "SMTP_PORT",
                "SMTP_USER",
                "SMTP_PASSWORD",
                "EMAIL_FROM",
            ),
            static=(
                EnvStatic(key="DATABASE_URL", value="postgresql:///mor"),
                EnvStatic(key="SELF_URL", value="https://sandbox.bordertabby.com"),
                EnvStatic(
                    key="FAKE_PSP_BROWSER_ORIGIN",
                    value="https://fake-psp.sandbox.bordertabby.com",
                ),
                EnvStatic(
                    key="STOREFRONT_ORIGIN",
                    value="https://{slug}.sandbox.bordertabby.com",
                ),
                EnvStatic(key="EGRESS_IPS", value=f"{HOST},{HOST_IPV6}"),
            ),
            # Generated once on the server; never copied from the laptop
            # (`docs/design-test-setup.md` §2).
            kept_on_server=("SECRET_KEYS",),
        ),
        backup=BackupSpec(
            data_subdir="data",
            server_days=14,
            laptop_days=14,
            laptop_max_age_days=2,
            restore_count_tables=(
                "merchant",
                "order_",
                "journal_entry",
                "merchant_payout",
            ),
        ),
        nginx_config="nginx-mor.conf",
        nginx_stub_config="nginx-mor-stub.conf",
        sql_checks=(
            SqlCheck(name="outbox delivering", query=OUTBOX_STUCK, expect="zero"),
            SqlCheck(name="outbox backlog", query=OUTBOX_BACKLOG, expect="any"),
            SqlCheck(name="late payouts", query=LATE_PAYOUTS, expect="zero"),
            SqlCheck(
                name="not-arrived payouts",
                query=NOT_ARRIVED_PAYOUTS,
                expect="zero",
            ),
        ),
        pre_deploy_checks=(
            (
                "python3",
                "/home/florian/Desktop/conventions/hooks/agent_hook.py",
                "checks",
            ),
        ),
        build_frontend=("npx", "tsc"),
        # System libraries required by WeasyPrint for PDF invoices/credit notes.
        extra_packages=(
            "libpango-1.0-0",
            "libpangoft2-1.0-0",
            "libharfbuzz-subset0",
            "fonts-dejavu-core",
        ),
        extra_files=(
            InstalledFile(
                source="merchant_certs.py",
                target="/usr/local/bin/mor-merchant-certs",
                mode="755",
            ),
            InstalledFile(
                source="journald-retention.conf",
                target="/etc/systemd/journald.conf.d/mor-retention.conf",
                mode="644",
                restart=("systemd-journald",),
            ),
        ),
        rsync_excludes=("/logs", "/.hypothesis"),
        alert_label="sandbox.bordertabby.com",
    )


EXTRA_USAGE: Final = "migrate | load-markets | seed | probe | enroll-staff EMAIL"


def migrate(ctx: VpsContext) -> Failed | None:
    print("==> Running database migrations")
    if app_uv_run(ctx, ["python", "-m", "mor.db.migrate"]) != 0:
        return Failed("mor.db.migrate")
    if ctx.config.env.environment != DeployEnvironment.PROD:
        if app_uv_run(ctx, ["python", "-m", "mor.dev_vendors.migrate"]) != 0:
            return Failed("mor.dev_vendors.migrate")
    return None


def load_markets(ctx: VpsContext) -> Failed | None:
    print("==> Loading market data")
    if app_uv_run(ctx, ["python", "-m", "mor.markets.load", "--write"]) != 0:
        return Failed("mor.markets.load")
    return None


def seed(ctx: VpsContext) -> Failed | None:
    print("==> Seeding fake vendor accounts and demo data")
    if app_uv_run(ctx, ["python", "-m", "mor.seed"]) != 0:
        return Failed("mor.seed")
    return None


def probe(ctx: VpsContext) -> Failed | None:
    print("==> Running worker probe")
    if app_uv_run(ctx, ["python", "-m", "mor.probe"]) != 0:
        return Failed("mor.probe")
    return None


def enroll_staff_args(email: str) -> list[str]:
    return ["python", "-m", "mor.staff", "enroll", email]


def enroll_staff(ctx: VpsContext, email: str) -> Failed | None:
    print(f"==> Enrolling staff person {email}")
    if app_uv_run(ctx, enroll_staff_args(email)) != 0:
        return Failed("mor.staff enroll")
    return None


def report(failed: Failed | None) -> int:
    if failed is not None:
        print(f"FAILED: {failed.step}")
        return 1
    return 0


def main(argv: list[str], ctx: VpsContext) -> int:
    match argv:
        case ["migrate"]:
            return report(migrate(ctx))
        case ["load-markets"]:
            return report(load_markets(ctx))
        case ["seed"]:
            return report(seed(ctx))
        case ["probe"]:
            return report(probe(ctx))
        case ["enroll-staff", email]:
            return report(enroll_staff(ctx, email))
        case _:
            return deploy_kit.vps.main(ctx, argv, EXTRA_USAGE)


if __name__ == "__main__":
    repo = Path(__file__).resolve().parent.parent
    context = VpsContext(
        config=server_config(),
        repo=repo,
        home=Path.home(),
        now=datetime.now(UTC),
        sleep=time.sleep,
    )
    sys.exit(main(sys.argv[1:], context))
