"""A page in a real browser, and what went wrong on it."""

from dataclasses import dataclass

from playwright.sync_api import Browser, ConsoleMessage, Error, Page


@dataclass(frozen=True)
class Watched:
    """A page, and what its console said against the CSP and every error
    its scripts raised, as they come."""

    page: Page
    refused: list[str]


def open_page(browser: Browser, url: str, javascript: bool = True) -> Watched:
    context = browser.new_context(java_script_enabled=javascript)
    page = context.new_page()
    refused: list[str] = []

    def on_console(message: ConsoleMessage) -> None:
        if "Refused to" in message.text or "Content Security Policy" in message.text:
            refused.append(message.text)

    def on_error(error: Error) -> None:
        refused.append(f"error: {error}")

    page.on("console", on_console)
    page.on("pageerror", on_error)
    page.goto(url)
    return Watched(page, refused)
