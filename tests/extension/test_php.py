"""Runs PHP syntax checks and unit tests for `extensions/php/`,
`extensions/woocommerce/`, and `extensions/magento/` so `agent_hook.py checks` covers
them too."""

import asyncio
import xml.etree.ElementTree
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


def test_magento_can_extend_every_class_of_the_module() -> None:
    """Magento generates a subclass of a class another module hooks into, by itself
    or by an interface, and `setup:di:compile` stops a shop's deploy at a final one."""
    final: list[str] = []
    for path in sorted((EXTENSIONS_DIR / "magento").rglob("*.php")):
        for line in path.read_text().splitlines():
            if line.startswith(("final class ", "final readonly class ")):
                final.append(f"{path.name}: {line}")
    assert final == []


def test_magento_is_told_which_settings_it_must_decrypt() -> None:
    """The admin page encrypts a field by `system.xml`; a shop's page reads it back
    in the clear only where `config.xml` names the same backend model."""
    module = EXTENSIONS_DIR / "magento" / "etc"
    fields = xml.etree.ElementTree.parse(module / "adminhtml/system.xml")
    defaults = xml.etree.ElementTree.parse(module / "config.xml")
    encrypted: list[str] = []
    for field in fields.iter("field"):
        model = field.findtext("backend_model")
        if model is None:
            continue
        encrypted.append(field.attrib["id"])
        default = defaults.find(f"default/bordertabby/general/{field.attrib['id']}")
        assert default is not None, field.attrib["id"]
        assert default.attrib["backend_model"] == model
    assert encrypted == ["selling_key", "write_key"]
