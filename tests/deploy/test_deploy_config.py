"""Deploy configuration, nginx templates, healthz route, and SQL checks
(`deploy/deploy.py`, `docs/plan-demo.md` step 2)."""

import asyncio
import random
import subprocess
from datetime import UTC, datetime
from pathlib import Path

from conventions_core.dates import rfc3339_seconds
from deploy_kit.config import DeployEnvironment
from deploy_kit.env_file import EnvRefused, render_env
from deploy_kit.vps import bootstrap_command, nginx_text

import deploy.deploy
from tests.helpers import wire


REPO = Path(__file__).resolve().parents[2]
DEPLOY_DIR = REPO / "deploy"
NOW = datetime(2027, 1, 15, 12, 0, tzinfo=UTC)


def test_healthz_answers_ok(database_url: str, rng: random.Random) -> None:
    async def body() -> None:
        wired = wire(database_url, lambda: NOW, lambda: rng)
        async with wired.http, wired.control:
            answer = await wired.control.get("http://mor/healthz")
        assert answer.status_code == 200
        assert answer.text == "ok\n"
        assert answer.headers["cache-control"] == "no-store"

    asyncio.run(body())


def test_env_renders_test_mode_and_refuses_secret_keys() -> None:
    config = deploy.deploy.server_config()
    assert config.env.environment == DeployEnvironment.TEST
    local = "\n".join(
        [
            "TELEGRAM_BOT_API_TOKEN=bot-token",
            "TELEGRAM_CHAT_ID_SENSITIVE=-100123",
            "HEALTHCHECKS_PING_URL=https://hc-ping.com/example",
            "SMTP_HOST=smtp.example",
            "SMTP_PORT=587",
            "SMTP_USER=noreply@bordertabby.com",
            "SMTP_PASSWORD=secret",
            "EMAIL_FROM=noreply@bordertabby.com",
        ]
    )
    rendered = render_env(config.env, local)
    assert isinstance(rendered, str)
    lines = rendered.splitlines()
    assert lines[0] == "ENVIRONMENT=test"
    assert "DATABASE_URL=postgresql:///mor" in lines
    assert "SELF_URL=https://sandbox.bordertabby.com" in lines
    assert "FAKE_PSP_BROWSER_ORIGIN=https://fake-psp.sandbox.bordertabby.com" in lines
    assert "STOREFRONT_ORIGIN=https://{slug}.sandbox.bordertabby.com" in lines
    assert "SECRET_KEYS" not in rendered
    assert isinstance(render_env(config.env, ""), EnvRefused)


def test_bootstrap_includes_weasyprint_packages() -> None:
    config = deploy.deploy.server_config()
    cmd = bootstrap_command(config, "/tmp/staged")
    for pkg in ("libpango-1.0-0", "libpangoft2-1.0-0", "libharfbuzz-subset0"):
        assert pkg in cmd


def test_nginx_templates_render_for_every_domain() -> None:
    config = deploy.deploy.server_config()
    for name in (config.nginx_config, config.nginx_stub_config):
        rendered = nginx_text((DEPLOY_DIR / name).read_text(), config)
        assert "__DOMAIN__" not in rendered
        for domain in config.domains:
            assert domain in rendered
    live = nginx_text((DEPLOY_DIR / config.nginx_config).read_text(), config)
    assert "Content-Security-Policy" not in live


def test_nginx_reads_merchants_certificates_where_the_job_puts_them() -> None:
    config = deploy.deploy.server_config()
    live = (DEPLOY_DIR / config.nginx_config).read_text()
    job = (DEPLOY_DIR / "mor-merchant-certs.service").read_text()
    folder = job.partition("--folder ")[2].partition(" ")[0]
    assert f"ssl_certificate {folder}/$ssl_server_name.pem;" in live
    assert f"ssl_certificate_key {folder}/$ssl_server_name.pem;" in live
    webroot = job.partition("--webroot ")[2].partition(" ")[0]
    assert f"root {webroot};" in live


def test_sql_checks_run_against_migrated_database(database_url: str) -> None:
    config = deploy.deploy.server_config()
    for check in config.sql_checks:
        done = subprocess.run(
            [
                "psql",
                "-XAt",
                "-F",
                "|",
                "-v",
                "ON_ERROR_STOP=1",
                "-v",
                f"checked_at={rfc3339_seconds(NOW)}",
                database_url,
            ],
            input=check.query,
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode == 0, f"{check.name}: {done.stderr}"
        out = done.stdout.strip()
        if check.expect == "zero":
            count, _, _ = out.partition("|")
            assert count == "0", f"{check.name} expected 0, got {out!r}"
        else:
            assert out != "", f"{check.name} returned empty output"


def test_enroll_staff_command_matches_mor_staff_cli() -> None:
    args = deploy.deploy.enroll_staff_args("staff@example.com")
    assert args[:3] == ["python", "-m", "mor.staff"]
    result = subprocess.run(
        ["uv", "run", "--no-sync", "python", "-m", "mor.staff", args[3], "--help"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_restore_counts_rows_of_tables_that_exist(database_url: str) -> None:
    backup = deploy.deploy.server_config().backup
    assert backup is not None
    for table in backup.restore_count_tables:
        done = subprocess.run(
            ["psql", "-XAt", "-d", database_url, "-c", f"SELECT count(*) FROM {table}"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode == 0, done.stderr
