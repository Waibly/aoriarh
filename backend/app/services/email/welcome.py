"""Mail de bienvenue envoyé à la fin d'une inscription self-service."""

import asyncio
import logging
from datetime import UTC, datetime

from app.core.config import settings
from app.services.email.sender import is_test_email, send_email
from app.services.email.templates import render_welcome_email

logger = logging.getLogger(__name__)

# Garde une référence sur les envois en cours : sans elle, une tâche asyncio
# peut être détruite avant d'avoir fini.
_pending: set[asyncio.Task] = set()


async def send_welcome_email(
    *,
    full_name: str,
    email: str,
    organisation_name: str,
    convention_label: str | None,
    trial_ends_at: datetime | None,
    google_login: bool,
) -> bool:
    """Best-effort : un échec est journalisé, jamais propagé."""
    if is_test_email(email):
        logger.info("Welcome email skipped for test address: %s", email)
        return False
    try:
        subject, html = render_welcome_email(
            full_name=full_name,
            email=email,
            organisation_name=organisation_name,
            convention_label=convention_label,
            trial_ends_at=trial_ends_at,
            google_login=google_login,
            now=datetime.now(UTC),
        )
        return await send_email(
            to_email=email,
            to_name=full_name,
            subject=subject,
            html_content=html,
            reply_to=settings.admin_email or None,
        )
    except Exception:
        logger.exception("Failed to send welcome email to %s", email)
        return False


def schedule_welcome_email(**kwargs) -> None:
    """Envoie en arrière-plan : la création d'organisation n'attend pas Brevo."""
    task = asyncio.create_task(send_welcome_email(**kwargs))
    _pending.add(task)
    task.add_done_callback(_pending.discard)
