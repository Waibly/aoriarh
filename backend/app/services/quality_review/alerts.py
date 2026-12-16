"""Warn the team when the automated review confirms an error in an answer.

Two channels, both best effort (an alert failure never fails the review):
- Slack, through the incident pipeline (the notifier owns the webhook and the wording);
- an e-mail to the admin address.
Only confirmed findings alert: the reviewer's unconfirmed doubts stay in the admin page.
"""

from __future__ import annotations

import logging
from datetime import datetime
from html import escape
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from app.core.config import settings

logger = logging.getLogger(__name__)

_PARIS = ZoneInfo("Europe/Paris")
_KIND_LABELS = {
    "montant": "Montant ou calcul",
    "date": "Date ou délai",
    "conclusion": "Conclusion",
    "contradiction": "Contradiction avec la source",
    "article": "Article mal cité",
    "jurisprudence": "Décision mal citée",
    "citation_introuvable": "Référence introuvable",
}


def admin_link(account_id, organisation_name, message_id=None) -> str:
    params = {"account_id": str(account_id or ""), "account_name": organisation_name or "", "days": "30"}
    if message_id:
        params["message_id"] = str(message_id)
    query = urlencode(params)
    return f"{settings.frontend_url.rstrip('/')}/admin/quality?{query}"


def alert_email(organisation_name, answered_at, findings, link) -> tuple[str, str]:
    subject = f"Aoria RH : erreur détectée dans une réponse ({organisation_name})"
    items = "".join(
        "<li style='margin-bottom:12px'>"
        f"<strong>{escape(_KIND_LABELS.get(f.kind, f.kind or 'Erreur'))}</strong><br>"
        f"{escape(f.explanation or '')}"
        + (f"<br><em>Extrait : « {escape((f.answer_excerpt or '')[:300])} »</em>" if f.answer_excerpt else "")
        + "</li>"
        for f in findings
    )
    when = answered_at.astimezone(_PARIS).strftime("%d/%m/%Y à %H h %M")
    html = (
        "<h2 style='margin-top:0;color:#652BB0;font-size:20px'>Erreur détectée dans une réponse</h2>"
        f"<p style='color:#3f3f46;line-height:1.6'>Le contrôle qualité automatique a confirmé "
        f"{len(findings)} erreur(s) dans une réponse donnée à <strong>{escape(organisation_name)}</strong> "
        f"le {when} (heure de Paris).</p>"
        f"<ul style='color:#3f3f46;line-height:1.5;padding-left:20px'>{items}</ul>"
        f"<p style='text-align:center;margin:28px 0'><a href='{escape(link)}' style='display:inline-block;"
        "background-color:#652BB0;color:#ffffff;padding:12px 28px;border-radius:8px;text-decoration:none;"
        "font-weight:600'>Voir la conversation</a></p>"
    )
    return subject, html


async def notify_confirmed_errors(*, organisation_name, account_id, answered_at, findings,
                                  message_id, conversation_id) -> None:
    link = admin_link(account_id, organisation_name, message_id)
    try:
        from app.observability.store import capture

        # Only identifiers: the outbox drops free text. The notifier reads the
        # organisation, the client and the confirmed error types at send time.
        capture(
            "quality_answer_flagged",
            key=f"quality:{message_id}",
            source="worker",
            account_id=str(account_id) if account_id else None,
            conversation_id=str(conversation_id),
            message_id=str(message_id),
            items_failed=len(findings),
        )
    except Exception:
        logger.exception("[QUALITY] Slack alert failed for answer %s", message_id)
    try:
        from app.services.email.sender import send_email
        from app.services.email.templates import BASE_TEMPLATE

        subject, content = alert_email(organisation_name, answered_at, findings, link)
        html = BASE_TEMPLATE.format(subject=subject, content=content, year=datetime.now(_PARIS).year)
        await send_email(settings.admin_email, "Équipe Aoria RH", subject, html)
    except Exception:
        logger.exception("[QUALITY] E-mail alert failed for answer %s", message_id)
