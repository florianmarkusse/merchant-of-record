"""How we send an email (docs/design-sign-in.md §4): over SMTP in prod, and nowhere
outside it, where one to `@example.com` is written to a file to be read by hand."""

from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path

import email_kit.dev
import email_kit.smtp
from email_kit.address import EmailAddress
from email_kit.dev import OutgoingEmail
from email_kit.smtp import EmailDeliveryError, RenderedEmail, SmtpSettings


type SendEmail = Callable[
    [EmailAddress, str, RenderedEmail, datetime], Awaitable[EmailDeliveryError | None]
]

PREVIEW_FILE = Path(__file__).resolve().parents[2] / "logs" / "emails.log"


def over_smtp(smtp: SmtpSettings) -> SendEmail:
    async def send(
        to: EmailAddress, subject: str, rendered: RenderedEmail, now: datetime
    ) -> EmailDeliveryError | None:
        return await email_kit.smtp.send_smtp(to, subject, rendered, smtp)

    return send


def into_mailbox(
    mailbox: list[OutgoingEmail], preview_file: Path | None = None
) -> SendEmail:
    async def send(
        to: EmailAddress, subject: str, rendered: RenderedEmail, now: datetime
    ) -> EmailDeliveryError | None:
        return await email_kit.dev.send_dev(
            to, subject, rendered, now, sent=mailbox, preview_file=preview_file
        )

    return send
