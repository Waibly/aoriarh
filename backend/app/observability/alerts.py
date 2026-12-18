"""Turn a technical incident into a Slack message a non-technical reader can act on.

Four levels:
- urgent: the product is wrong or unavailable for everyone -> immediate, mentions Vanessa;
- client: one identified customer had a visible problem -> immediate;
- tech: nothing a customer saw, for the developer -> immediate, mentions David;
- normal: expected noise (scanners, expired sessions, refused input) -> never sent
  on its own, only counted in the morning summary.

Every Slack text is built here from fixed labels plus names read from our own database,
escaped. Nothing supplied by a browser is rendered as Slack markup, and no question,
answer or document content is ever included.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from app.core.plans import PLAN_LABELS

URGENT, CLIENT, TECH, NORMAL = "urgent", "client", "tech", "normal"
PARIS = ZoneInfo("Europe/Paris")
EMOJI = {URGENT: "🔴", CLIENT: "🟠", TECH: "🔵"}

KIND_LABELS = {
    "montant": "Montant ou calcul",
    "date": "Date ou délai",
    "conclusion": "Conclusion",
    "contradiction": "Contradiction avec la source",
    "article": "Article mal cité",
    "jurisprudence": "Décision mal citée",
    "citation_introuvable": "Référence introuvable",
}

TECH_TITLES = {
    "sync_failed": "Synchronisation en échec",
    "sync_result_failed": "Synchronisation terminée avec des erreurs",
    "sync_stalled": "Synchronisation bloquée puis interrompue",
    "schedule_missing": "Tâche planifiée non lancée",
    "job_failed": "Tâche de fond en échec",
    "job_stalled": "Tâche de fond bloquée",
    "job_queue_stalled": "Tâche en attente depuis plus de 30 minutes",
    "job_cancelled": "Tâche de fond annulée",
    "job_enqueue_failed": "Tâche impossible à mettre en file",
    "job_tracking_failed": "Suivi d’une tâche de fond en échec",
    "worker_heartbeat_failed": "Le worker ne donne plus signe de vie",
    "watchdog_failed": "La surveillance documentaire a échoué",
    "python_error": "Erreur dans le code",
    "unhandled_exception": "Erreur serveur non gérée",
    "stream_warning": "Avertissement pendant une réponse",
    "model_unavailable": "Modèle d’IA indisponible",
    "document_indexation_failed": "Document du corpus non indexé",
    "document_failed": "Document du corpus non indexé",
    "document_stalled": "Document du corpus bloqué en indexation",
    "existing_document_errors": "Documents déjà en erreur à la mise en service",
    "existing_stalled_documents": "Documents déjà bloqués à la mise en service",
    "existing_stalled_syncs": "Synchronisations déjà bloquées à la mise en service",
}

# Codes that are expected and need nobody: only counted in the morning summary.
NORMAL_CODES = {
    "form_invalid",
    "turnstile_error",
    "turnstile_timeout",
    "resource_error",
    "network_error",
    "ui_error",
}
NORMAL_HTTP = {400, 401, 403, 404, 405, 409, 422, 429}
STREAM_CODES = {"stream_error", "stream_incomplete", "stream_parse_error", "stream_exception"}
PAGE_CODES = {"javascript_error", "unhandled_rejection", "react_error", "server_render_error"}
DOCUMENT_CODES = {"document_indexation_failed", "document_failed", "document_stalled"}


@dataclass(frozen=True)
class Alert:
    level: str
    title: str
    what: str = ""
    todo: str = ""
    for_david: bool = False


def classify(p: dict) -> Alert:
    """Decide the level and the plain-French wording of one incident payload."""
    code = p.get("code") or ""
    reason = p.get("reason")
    status = p.get("status")
    user = bool(p.get("user_id"))

    if code == "quality_answer_flagged":
        return Alert(
            URGENT,
            "Erreur confirmée dans une réponse",
            "Le contrôle qualité automatique a trouvé une erreur dans une réponse "
            "donnée à ce client.",
            "Relire la réponse. Si l’erreur est réelle, envoyer la correction depuis l’admin.",
        )
    if code == "model_unavailable":
        model = p.get("location") or "inconnu"
        if reason == "in_use":
            return Alert(
                URGENT,
                "Un modèle d’IA que nous utilisons ne répond plus",
                f"OpenAI refuse le modèle {model} : les fonctions qui l’utilisent "
                "échouent (questions, démo, fiches ou contrôle qualité selon le modèle).",
                "David remplace le modèle dans le code et livre la correction.",
                for_david=True,
            )
        return Alert(
            TECH,
            f"Modèle d’IA proposé dans l’admin indisponible : {model}",
            "OpenAI refuse ce modèle. Il n’est pas utilisé aujourd’hui.",
            "Ne pas le choisir dans l’admin ; David le retire de la liste.",
        )
    if reason == "provider_quota_exhausted":
        return Alert(
            URGENT,
            "Plus personne ne peut poser de question",
            "Le compte OpenAI n’a plus de crédit : toutes les questions échouent.",
            "Recharger le compte OpenAI. Les questions repartent toutes seules ensuite.",
            for_david=True,
        )
    if reason == "provider_rate_limited":
        return Alert(
            CLIENT,
            "Le service d’IA est saturé",
            "Une question n’a pas abouti : le service d’IA a freiné nos demandes.",
            "Si ça se répète, proposer au client de reposer sa question dans quelques minutes.",
            for_david=True,
        )
    if reason == "server_error":
        return Alert(
            CLIENT,
            "Le service d’IA a répondu en erreur",
            "Une question n’a pas abouti à cause d’une panne passagère du service d’IA.",
            "Si ça se répète, proposer au client de reposer sa question un peu plus tard.",
            for_david=True,
        )
    if code in NORMAL_CODES:
        return Alert(NORMAL, normal_category(p))
    if code == "http_error":
        if isinstance(status, int) and status >= 500:
            if user:
                return Alert(
                    CLIENT,
                    "Une action a échoué chez un client",
                    "Le client a eu un message d’erreur à cause d’une panne de notre côté.",
                    "David regarde. Si le client écrit, lui répondre que c’est en cours.",
                    for_david=True,
                )
            return Alert(TECH, f"Erreur serveur {status}")
        if status in (400, 413) and user and "documents" in str(p.get("location", "")):
            return Alert(
                CLIENT,
                "Un fichier joint a été refusé",
                "Le client a essayé de joindre un fichier à sa question, sans succès.",
                "Il a peut-être abandonné : un mot pour l’aider "
                "(PDF ou Word, taille raisonnable) ?",
            )
        return Alert(NORMAL, normal_category(p))
    if code == "request_timeout":
        if user:
            return Alert(
                CLIENT,
                "Une page a mis trop de temps à répondre",
                "Le client a attendu trop longtemps puis a vu un message d’erreur.",
                "Rien à faire si c’est isolé. Si ça se répète pour lui, David regarde.",
                for_david=True,
            )
        return Alert(TECH, "Délai de réponse dépassé (client non identifié)")
    if code in STREAM_CODES:
        if user:
            return Alert(
                CLIENT,
                "Une réponse s’est arrêtée en cours de route",
                "Le client a posé une question mais la réponse ne s’est pas affichée en entier.",
                "Si ça se répète, lui écrire pour s’excuser et l’inviter à reposer sa question.",
                for_david=True,
            )
        return Alert(TECH, "Réponse interrompue (client non identifié)")
    if code in PAGE_CODES:
        if user:
            return Alert(
                CLIENT,
                "Une page a planté chez un client",
                "Le client a vu une erreur d’affichage dans l’application.",
                "David regarde. Recharger la page suffit en général.",
                for_david=True,
            )
        return Alert(TECH, "Erreur d’affichage (client non identifié)")
    if code in DOCUMENT_CODES and p.get("organisation_id"):
        return Alert(
            CLIENT,
            "Un document importé n’a pas pu être lu",
            "Un document ajouté par le client n’a pas été intégré : "
            "il ne sert pas dans ses réponses.",
            "David regarde. Le client peut aussi le réimporter, en PDF de préférence.",
            for_david=True,
        )
    return Alert(TECH, TECH_TITLES.get(code, "Incident technique"))


def normal_category(p: dict) -> str:
    """Short label used to count expected noise in the morning summary."""
    code, status = p.get("code"), p.get("status")
    if code in ("network_error", "ui_error"):
        return "connexion coupée côté client"
    if code == "resource_error":
        return "fichier du site non chargé par un navigateur"
    if code in ("turnstile_error", "turnstile_timeout"):
        return "vérification anti-robot non passée"
    if status == 404:
        return (
            "robots sur des pages inexistantes"
            if p.get("location") == "unmatched_route"
            else "pages introuvables"
        )
    if status == 401:
        return "sessions expirées"
    if status == 403:
        return "accès refusés (droits)"
    if status == 429:
        return "trop de demandes d’un coup"
    return "saisies refusées"


# --- Slack rendering ---------------------------------------------------------

_SLACK_ID = re.compile(r"^[UW][A-Z0-9]{5,20}$")


def app_url() -> str:
    return os.environ.get("AORIA_APP_URL", "https://app.aoriarh.fr").rstrip("/")


def mention(person: str) -> str:
    """Slack mention of a configured member ID, or the plain first name."""
    value = os.environ.get(f"AORIA_SLACK_MENTION_{person.upper()}", "").strip()
    return f"<@{value}>" if _SLACK_ID.fullmatch(value) else f"*{person}*"


def esc(value) -> str:
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def paris(ts: float, with_day: bool = True) -> str:
    when = datetime.fromtimestamp(ts, UTC).astimezone(PARIS)
    today = datetime.now(PARIS).date()
    clock = when.strftime("%H:%M")
    if not with_day or when.date() == today:
        return clock
    return when.strftime("%d/%m à ") + clock


def client_line(who: dict) -> str:
    """'Julie Martin, *Boulangerie des Halles* (Essai)' from a resolved identity."""
    parts = []
    if who.get("name"):
        parts.append(esc(who["name"]))
    if who.get("organisation"):
        parts.append(f"*{esc(who['organisation'])}*")
    line = ", ".join(parts) or esc(who.get("email") or "Client non retrouvé")
    if who.get("plan"):
        line += f" ({esc(PLAN_LABELS.get(who['plan'], who['plan']))})"
    if who.get("staff"):
        line += " — compte de l’équipe Aoria RH"
    return line


def technical_line(p: dict, incident_id: str) -> str:
    keys = ("code", "status", "reason", "location", "exception_type", "job_name", "sync_type")
    bits = [f"{k}={p[k]}" for k in keys if p.get(k) not in (None, "")]
    if p.get("release"):
        bits.append("version " + str(p["release"])[:7])
    bits.append("réf. " + incident_id[:8])
    return "Technique : " + esc(" · ".join(bits))


def slack_message(row, batch=None, who: dict | None = None) -> dict:
    """Block Kit message for one incident (or a group of identical incidents)."""
    import json

    p = json.loads(row["payload"])
    who = who or {}
    alert = classify(
        {**p, **({"organisation_id": who["organisation_id"]} if who.get("organisation_id") else {})}
    )
    count = len(batch) if batch else 1
    title = f"{EMOJI.get(alert.level, '🔵')} {alert.title}"
    if count > 1:
        title += f" ({count} fois)"

    mentions = []
    if alert.level == URGENT:
        mentions.append(mention("Vanessa"))
    if alert.level == TECH or alert.for_david:
        mentions.append(mention("David"))

    head = f"*{esc(title)}*"
    if mentions:
        head += "\n" + " ".join(mentions)
    blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": head}}]
    if alert.what:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": esc(alert.what)}})

    first, last = row["created"], (batch[-1]["created"] if batch else row["created"])
    when = (
        paris(first)
        if count == 1
        else f"{count} fois, de {paris(first)} à {paris(last, with_day=False)}"
    )
    facts = []
    if p.get("user_id") or who.get("name") or who.get("organisation"):
        facts.append(("Client", client_line(who)))
    if who.get("kinds"):
        facts.append(("Type d’erreur", esc(", ".join(KIND_LABELS.get(k, k) for k in who["kinds"]))))
    facts.append(("Quand", esc(when)))
    blocks.append(
        {
            "type": "section",
            "fields": [{"type": "mrkdwn", "text": f"*{k}*\n{v}"} for k, v in facts],
        }
    )
    if alert.todo:
        blocks.append(
            {
                "type": "context",
                "elements": [{"type": "mrkdwn", "text": "À faire : " + esc(alert.todo)}],
            }
        )

    buttons = []
    base = app_url()
    account_id = who.get("account_id")
    if p.get("code") == "quality_answer_flagged" and account_id:
        query = {
            "account_id": account_id,
            "account_name": who.get("account_name") or who.get("organisation") or "Client",
            "days": "30",
        }
        if p.get("message_id"):
            query["message_id"] = p["message_id"]
        buttons.append(("Voir la réponse", f"{base}/admin/quality?{urlencode(query)}"))
    if account_id:
        buttons.append(("Fiche client", f"{base}/admin/clients/{account_id}"))
    if alert.level == TECH or alert.for_david:
        buttons.append(("Détail technique", f"{base}/admin/incidents"))
    if buttons:
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": label},
                        "url": url,
                        **({"style": "primary"} if i == 0 and alert.level != TECH else {}),
                    }
                    for i, (label, url) in enumerate(buttons)
                ],
            }
        )
    if alert.level == TECH or alert.for_david:
        blocks.append(
            {
                "type": "context",
                "elements": [{"type": "mrkdwn", "text": technical_line(p, row["id"])}],
            }
        )
    return {"text": f"{title} — {alert.what or 'voir le détail'}", "blocks": blocks}


def digest_message(day_label: str, rows: list[dict], who_by_user: dict[str, dict]) -> dict:
    """Morning summary of yesterday's incidents, sent even when nothing happened."""
    urgent, clients, tech, normal = [], {}, {}, {}
    for p in rows:
        alert = classify(p)
        if alert.level == URGENT:
            urgent.append(alert.title)
        elif alert.level == CLIENT:
            who = who_by_user.get(p.get("user_id") or "", {})
            name = who.get("organisation") or who.get("name") or "client non retrouvé"
            clients.setdefault(name, set()).add(alert.title.lower())
        elif alert.level == TECH:
            tech[alert.title] = tech.get(alert.title, 0) + 1
        else:
            normal[alert.title] = normal.get(alert.title, 0) + 1

    lines = []
    if urgent:
        lines.append(
            f"🔴 *{len(urgent)} problème(s) grave(s)* : "
            + esc(", ".join(sorted(set(urgent))))
            + "."
        )
    else:
        lines.append("🟢 *Aucun problème grave.*")
    if clients:
        detail = " ; ".join(
            f"{esc(n)} ({esc(', '.join(sorted(t)))})" for n, t in sorted(clients.items())
        )
        lines.append(f"🟠 *{len(clients)} client(s) gêné(s)* : {detail}.")
    else:
        lines.append("🟠 Aucun client gêné.")
    total_normal = sum(normal.values())
    if total_normal:
        detail = ", ".join(
            f"{n} {esc(k)}" for k, n in sorted(normal.items(), key=lambda kv: -kv[1])
        )
        lines.append(f"⚪ {total_normal} alerte(s) normale(s), rien à faire ({detail}).")
    else:
        lines.append("⚪ Aucune alerte normale.")
    if tech:
        detail = ", ".join(f"{esc(k)} ×{n}" if n > 1 else esc(k) for k, n in sorted(tech.items()))
        lines.append(f"🔵 Technique (pour David) : {detail}.")
    else:
        lines.append("🔵 Technique : rien à signaler.")
    title = f"Résumé d’hier, {day_label}"
    return {
        "text": title,
        "blocks": [
            {"type": "section", "text": {"type": "mrkdwn", "text": f"*{esc(title)}*"}},
            {"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(lines)}},
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Tous les incidents"},
                        "url": f"{app_url()}/admin/incidents",
                    }
                ],
            },
        ],
    }
