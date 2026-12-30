"""Runs PHP syntax checks and unit tests for `extensions/php/`,
`extensions/woocommerce/`, and `extensions/magento/` so `agent_hook.py checks` covers
them too."""

import asyncio
from pathlib import Path


EXTENSIONS_DIR = Path(__file__).resolve().parents[2] / "extensions"


async def _run_php(*args: str) -> None:
    process = await asyncio.create_subprocess_exec(
        "php",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert process.returncode == 0, (
        f"php {' '.join(args)} failed:\n{stdout.decode()}\n{stderr.decode()}"
    )


def test_php_files_pass_lint_and_unit_tests() -> None:
    async def body() -> None:
        for pattern in ("*.php", "*.phtml"):
            for path in sorted(EXTENSIONS_DIR.rglob(pattern)):
                await _run_php("-l", str(path))
        await _run_php(str(EXTENSIONS_DIR / "php" / "tests" / "run.php"))
        await _run_php(str(EXTENSIONS_DIR / "woocommerce" / "tests" / "run.php"))
        await _run_php(str(EXTENSIONS_DIR / "magento" / "tests" / "run.php"))

    asyncio.run(body())
