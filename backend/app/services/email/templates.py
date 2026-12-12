from datetime import datetime, timedelta
from html import escape

from app.core.config import settings
from app.core.plans import PLAN_FEATURES

BASE_TEMPLATE = """\
<!DOCTYPE html>
<html lang="fr">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{subject}</title>
</head>
<body style="margin:0; padding:0; background-color:#f5f3ff; font-family:-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;">
  <div style="padding:24px;">
    <div style="max-width:600px; margin:0 auto; background:#ffffff; border-radius:12px; overflow:hidden; border:1px solid #ede9fe;">
      <div style="background-color:#652BB0; padding:28px 32px; text-align:center;">
        <img src="EMAIL_LOGO_URL" width="174" height="37" alt="AORIA RH" style="display:inline-block; width:174px; height:auto; border:0; color:#ffffff; font-size:22px; font-weight:700;">
      </div>
      <div style="padding:32px;">
        {content}
      </div>
      <div style="background-color:#f5f3ff; padding:16px 32px; text-align:center; font-size:12px; color:#5f6b6a;">
        <p style="margin:0 0 4px 0;">&copy; {year} AORIA RH. Tous droits réservés.</p>
        <p style="margin:0;">Cet email a été envoyé par AORIA RH. Si vous n'êtes pas concerné(e), ignorez ce message.</p>
      </div>
    </div>
  </div>
</body>
</html>"""

# Logo blanc servi par l'application (PNG : les messageries n'affichent pas le SVG).
EMAIL_LOGO_URL = f"{settings.frontend_url.rstrip('/')}/email-logo-white.png"
BASE_TEMPLATE = BASE_TEMPLATE.replace("EMAIL_LOGO_URL", EMAIL_LOGO_URL)

INVITATION_CONTENT = """\
<h2 style="margin-top:0; color:#652BB0; font-size:20px;">Vous êtes invité(e) !</h2>
<p style="color:#3f3f46; line-height:1.6;">Bonjour,</p>
<p style="color:#3f3f46; line-height:1.6;">
  <strong>{inviter_name}</strong> vous invite à rejoindre l'organisation
  <strong>{organisation_name}</strong> sur AORIA RH en tant que <strong>{role_label}</strong>.
</p>
<p style="color:#3f3f46; line-height:1.6;">Cliquez sur le bouton ci-dessous pour accepter l'invitation :</p>
<p style="text-align:center; margin:32px 0;">
  <a href="{accept_url}" style="display:inline-block; background-color:#652BB0; color:#ffffff; padding:14px 32px; border-radius:8px; text-decoration:none; font-weight:600; font-size:15px;">
    Accepter l'invitation
  </a>
</p>
<p style="color:#94a3b8; font-size:13px; line-height:1.5;">
  Ce lien est valable 7 jours. Si vous n'avez pas demandé cette invitation, ignorez ce message.
</p>"""


TEAM_INVITATION_CONTENT = """\
<h2 style="margin-top:0; color:#652BB0; font-size:20px;">Vous êtes invité(e) !</h2>
<p style="color:#3f3f46; line-height:1.6;">Bonjour,</p>
<p style="color:#3f3f46; line-height:1.6;">
  <strong>{inviter_name}</strong> vous invite à rejoindre l'équipe
  <strong>{account_name}</strong> sur AORIA RH en tant que <strong>{role_label}</strong>.
</p>
<p style="color:#3f3f46; line-height:1.6;">Cliquez sur le bouton ci-dessous pour accepter l'invitation :</p>
<p style="text-align:center; margin:32px 0;">
  <a href="{accept_url}" style="display:inline-block; background-color:#652BB0; color:#ffffff; padding:14px 32px; border-radius:8px; text-decoration:none; font-weight:600; font-size:15px;">
    Accepter l'invitation
  </a>
</p>
<p style="color:#94a3b8; font-size:13px; line-height:1.5;">
  Ce lien est valable 7 jours. Si vous n'avez pas demandé cette invitation, ignorez ce message.
</p>"""


def render_invitation_email(
    inviter_name: str,
    organisation_name: str,
    role_in_org: str,
    accept_url: str,
) -> tuple[str, str]:
    """Return (subject, html_body) for an invitation email."""
    role_label = "Manager" if role_in_org == "manager" else "Utilisateur"
    subject = f"Invitation à rejoindre {organisation_name} sur AORIA RH"

    content = INVITATION_CONTENT.format(
        inviter_name=inviter_name,
        organisation_name=organisation_name,
        role_label=role_label,
        accept_url=accept_url,
    )
    html = BASE_TEMPLATE.format(
        subject=subject,
        content=content,
        year=datetime.now().year,
    )
    return subject, html


ADMIN_NEW_SIGNUP_CONTENT = """\
<h2 style="margin-top:0; color:#652BB0; font-size:20px;">🆕 Nouvel inscrit AORIA RH</h2>
<p style="color:#3f3f46; line-height:1.6;">
  Un nouveau compte vient d'être créé sur AORIA RH.
</p>
<table cellpadding="0" cellspacing="0" border="0" style="width:100%; margin:24px 0; border-collapse:collapse;">
  <tr>
    <td style="padding:8px 12px; background:#f5f3ff; border:1px solid #ede9fe; color:#652BB0; font-weight:600; width:140px;">Nom</td>
    <td style="padding:8px 12px; background:#ffffff; border:1px solid #ede9fe; color:#3f3f46;">{full_name}</td>
  </tr>
  <tr>
    <td style="padding:8px 12px; background:#f5f3ff; border:1px solid #ede9fe; color:#652BB0; font-weight:600;">Email</td>
    <td style="padding:8px 12px; background:#ffffff; border:1px solid #ede9fe; color:#3f3f46;">{email}</td>
  </tr>
  <tr>
    <td style="padding:8px 12px; background:#f5f3ff; border:1px solid #ede9fe; color:#652BB0; font-weight:600;">Espace de travail</td>
    <td style="padding:8px 12px; background:#ffffff; border:1px solid #ede9fe; color:#3f3f46;">{workspace_name}</td>
  </tr>
  <tr>
    <td style="padding:8px 12px; background:#f5f3ff; border:1px solid #ede9fe; color:#652BB0; font-weight:600;">Plan</td>
    <td style="padding:8px 12px; background:#ffffff; border:1px solid #ede9fe; color:#3f3f46;">{plan_label}</td>
  </tr>
  <tr>
    <td style="padding:8px 12px; background:#f5f3ff; border:1px solid #ede9fe; color:#652BB0; font-weight:600;">Méthode</td>
    <td style="padding:8px 12px; background:#ffffff; border:1px solid #ede9fe; color:#3f3f46;">{auth_method}</td>
  </tr>
  <tr>
    <td style="padding:8px 12px; background:#f5f3ff; border:1px solid #ede9fe; color:#652BB0; font-weight:600;">Date</td>
    <td style="padding:8px 12px; background:#ffffff; border:1px solid #ede9fe; color:#3f3f46;">{signup_date}</td>
  </tr>
</table>
<p style="color:#94a3b8; font-size:13px; line-height:1.5;">
  Notification interne envoyée automatiquement à chaque nouvelle inscription.
</p>"""


def render_admin_new_signup_email(
    full_name: str,
    email: str,
    workspace_name: str,
    plan_label: str,
    auth_method: str,
) -> tuple[str, str]:
    """Email de notification interne envoyé à l'admin AORIA RH lors
    d'une nouvelle inscription self-service."""
    subject = f"🆕 Nouvel inscrit AORIA RH — {full_name} ({plan_label})"
    content = ADMIN_NEW_SIGNUP_CONTENT.format(
        full_name=full_name,
        email=email,
        workspace_name=workspace_name,
        plan_label=plan_label,
        auth_method=auth_method,
        signup_date=datetime.now().strftime("%d/%m/%Y à %H:%M"),
    )
    html = BASE_TEMPLATE.format(
        subject=subject,
        content=content,
        year=datetime.now().year,
    )
    return subject, html


def render_team_invitation_email(
    inviter_name: str,
    account_name: str,
    role_in_org: str,
    accept_url: str,
) -> tuple[str, str]:
    """Return (subject, html_body) for an account-level team invitation email."""
    role_label = "Manager" if role_in_org == "manager" else "Utilisateur"
    subject = f"Invitation à rejoindre l'équipe {account_name} sur AORIA RH"

    content = TEAM_INVITATION_CONTENT.format(
        inviter_name=inviter_name,
        account_name=account_name,
        role_label=role_label,
        accept_url=accept_url,
    )
    html = BASE_TEMPLATE.format(
        subject=subject,
        content=content,
        year=datetime.now().year,
    )
    return subject, html


# ---------------------------------------------------------------------------
# Trial lifecycle emails
# ---------------------------------------------------------------------------


TRIAL_REMINDER_CONTENT = """\
<h2 style="margin-top:0; color:#652BB0; font-size:20px;">Votre essai AORIA RH se termine {when_label}</h2>
<p style="color:#3f3f46; line-height:1.6;">Bonjour {full_name},</p>
<p style="color:#3f3f46; line-height:1.6;">
  Votre période d'essai gratuite de 14 jours prend fin <strong>{when_label}</strong>.
  Pour continuer à utiliser AORIA RH sans interruption, vous pouvez souscrire à l'offre
  qui vous convient dès maintenant.
</p>
<p style="text-align:center; margin:32px 0;">
  <a href="{upgrade_url}" style="display:inline-block; background-color:#652BB0; color:#ffffff; padding:14px 32px; border-radius:8px; text-decoration:none; font-weight:600; font-size:15px;">
    Choisir mon offre
  </a>
</p>
<p style="color:#3f3f46; line-height:1.6;">
  Pour rappel, nos offres commerciales :
</p>
<ul style="color:#3f3f46; line-height:1.8; padding-left:20px;">
  <li><strong>Solo</strong> — 79 €/mois · 2 utilisateurs inclus, 300 questions / mois partagées</li>
  <li><strong>Équipe</strong> — 149 €/mois · 5 utilisateurs, 900 questions / mois</li>
  <li><strong>Groupe</strong> — 279 €/mois · 10 utilisateurs, 2 400 questions / mois</li>
</ul>
<p style="color:#94a3b8; font-size:13px; line-height:1.5; margin-top:24px;">
  Vos documents et conversations seront conservés 30 jours après la fin de l'essai.
  Vous pourrez les retrouver si vous souscrivez pendant cette période.
</p>"""


TRIAL_EXPIRED_CONTENT = """\
<h2 style="margin-top:0; color:#652BB0; font-size:20px;">Votre essai AORIA RH est terminé</h2>
<p style="color:#3f3f46; line-height:1.6;">Bonjour {full_name},</p>
<p style="color:#3f3f46; line-height:1.6;">
  Votre période d'essai gratuite est arrivée à son terme. L'accès à AORIA RH est
  temporairement suspendu, mais vos données sont conservées <strong>30 jours</strong>.
</p>
<p style="color:#3f3f46; line-height:1.6;">
  Pour réactiver votre compte et retrouver vos documents, choisissez l'offre qui
  correspond à votre besoin :
</p>
<p style="text-align:center; margin:32px 0;">
  <a href="{upgrade_url}" style="display:inline-block; background-color:#652BB0; color:#ffffff; padding:14px 32px; border-radius:8px; text-decoration:none; font-weight:600; font-size:15px;">
    Souscrire maintenant
  </a>
</p>
<p style="color:#94a3b8; font-size:13px; line-height:1.5; margin-top:24px;">
  Après 30 jours sans souscription, vos documents, conversations et paramètres
  seront définitivement supprimés conformément à notre politique de conservation.
</p>"""


def render_trial_reminder_email(
    full_name: str,
    days_remaining: int,
    upgrade_url: str,
) -> tuple[str, str]:
    """Return (subject, html_body) for a trial reminder email (J-7 / J-3 / J-1)."""
    if days_remaining == 1:
        when_label = "demain"
        subject = "Votre essai AORIA RH se termine demain"
    elif days_remaining == 3:
        when_label = "dans 3 jours"
        subject = "Votre essai AORIA RH se termine dans 3 jours"
    else:
        when_label = f"dans {days_remaining} jours"
        subject = f"Votre essai AORIA RH se termine dans {days_remaining} jours"

    content = TRIAL_REMINDER_CONTENT.format(
        full_name=full_name,
        when_label=when_label,
        upgrade_url=upgrade_url,
    )
    html = BASE_TEMPLATE.format(
        subject=subject,
        content=content,
        year=datetime.now().year,
    )
    return subject, html


def render_trial_expired_email(
    full_name: str,
    upgrade_url: str,
) -> tuple[str, str]:
    """Return (subject, html_body) for the trial expiration notification."""
    subject = "Votre essai AORIA RH est terminé"
    content = TRIAL_EXPIRED_CONTENT.format(
        full_name=full_name,
        upgrade_url=upgrade_url,
    )
    html = BASE_TEMPLATE.format(
        subject=subject,
        content=content,
        year=datetime.now().year,
    )
    return subject, html


_BUTTON_STYLE = (
    "display:inline-block; background-color:#652BB0; color:#ffffff; padding:14px 32px; "
    "border-radius:8px; text-decoration:none; font-weight:600; font-size:15px;"
)
_CHOICE_STYLE = (
    "display:block; margin:0 0 8px 0; padding:12px 16px; border:1px solid #ddd6fe; "
    "border-radius:8px; color:#652BB0; text-decoration:none; font-weight:600; font-size:15px;"
)
# Les cinq étoiles mènent toutes au même lien Google (pas de tri des avis).
_STARS_STYLE = (
    "color:#F5B301; font-size:34px; letter-spacing:6px; line-height:1; text-decoration:none;"
)
_TEXT_STYLE = "color:#3f3f46; line-height:1.6;"
_SMALL_STYLE = "color:#71717a; font-size:13px; line-height:1.5;"


def render_trial_feedback_email(
    full_name: str,
    choices: list[tuple[str, str]],
    deletion_at: datetime,
    upgrade_url: str,
    review_url: str,
) -> tuple[str, str]:
    """Email J+3 after an unconverted trial: one question, review, offers.

    ``choices`` is a list of (label, url); each url opens the answer page with
    that reason preselected.
    """
    deletion_date = _format_french_date(deletion_at)
    subject = "Une question sur votre essai AORIA RH"
    buttons = "".join(
        f'<a href="{escape(url)}" style="{_CHOICE_STYLE}">{escape(label)}</a>'
        for label, url in choices
    )
    review_block = ""
    if review_url:
        review_block = f"""
<hr style="border:0; border-top:1px solid #ede9fe; margin:32px 0;">
<p style="{_TEXT_STYLE}"><strong>Vous avez trouvé l'essai utile ?</strong><br>
  Votre avis sur Google nous aide à continuer d'améliorer AORIA RH.
  Cela prend une minute.</p>
<p style="text-align:center; margin:24px 0 8px 0;">
  <a href="{escape(review_url)}" style="{_STARS_STYLE}">★★★★★</a>
</p>
<p style="text-align:center; margin:0 0 24px 0;">
  <a href="{escape(review_url)}" style="{_BUTTON_STYLE}">Laisser un avis</a>
</p>"""
    content = f"""\
<h2 style="margin-top:0; color:#652BB0; font-size:20px;">Une question sur votre essai</h2>
<p style="{_TEXT_STYLE}">Bonjour {escape(full_name)},</p>
<p style="{_TEXT_STYLE}">
  Votre essai d'AORIA RH s'est terminé il y a 3 jours. Pour améliorer l'outil,
  nous aimerions savoir ce qui vous a retenu de souscrire.
</p>
<p style="{_TEXT_STYLE}"><strong>Choisissez votre réponse :</strong></p>
<div style="margin:16px 0 8px 0;">{buttons}</div>
{review_block}
<hr style="border:0; border-top:1px solid #ede9fe; margin:32px 0;">
<p style="{_TEXT_STYLE}">
  Vos documents et conversations sont conservés jusqu'au <strong>{escape(deletion_date)}</strong>.
  Vous pouvez souscrire à tout moment pour les retrouver :
  <a href="{escape(upgrade_url)}" style="color:#652BB0;">voir les offres</a>.
</p>
<p style="{_SMALL_STYLE}">Une question ? Écrivez-nous à
  <a href="mailto:hello@aoriarh.fr" style="color:#652BB0;">hello@aoriarh.fr</a>.</p>"""
    html = BASE_TEMPLATE.format(subject=subject, content=content, year=datetime.now().year)
    return subject, html


def render_trial_deletion_warning_email(
    full_name: str,
    deletion_at: datetime,
    upgrade_url: str,
) -> tuple[str, str]:
    """Email J+23 after an unconverted trial: data deleted in 7 days."""
    deletion_date = _format_french_date(deletion_at)
    subject = f"Vos données AORIA RH seront supprimées le {deletion_date}"
    content = f"""\
<h2 style="margin-top:0; color:#652BB0; font-size:20px;">Vos données seront supprimées le {escape(deletion_date)}</h2>
<p style="{_TEXT_STYLE}">Bonjour {escape(full_name)},</p>
<p style="{_TEXT_STYLE}">
  Votre essai d'AORIA RH est terminé depuis 3 semaines. Comme prévu, vos documents,
  conversations et paramètres seront <strong>définitivement supprimés le {escape(deletion_date)}</strong>.
</p>
<p style="{_TEXT_STYLE}">
  Pour les conserver, il suffit de choisir une offre avant cette date. Vous retrouverez
  votre compte tel que vous l'avez laissé.
</p>
<p style="text-align:center; margin:32px 0;">
  <a href="{escape(upgrade_url)}" style="{_BUTTON_STYLE}">Choisir une offre</a>
</p>
<p style="{_TEXT_STYLE}">
  Si vous ne souhaitez pas continuer, vous n'avez rien à faire. Ce message est le dernier
  que vous recevrez à ce sujet.
</p>
<p style="{_SMALL_STYLE}">Une question ? Écrivez-nous à
  <a href="mailto:hello@aoriarh.fr" style="color:#652BB0;">hello@aoriarh.fr</a>.</p>"""
    html = BASE_TEMPLATE.format(subject=subject, content=content, year=datetime.now().year)
    return subject, html


# ---------------------------------------------------------------------------
# Over-quota (fair-use hard warning)
# ---------------------------------------------------------------------------


QUOTA_HARD_WARNING_CONTENT = """\
<h2 style="margin-top:0; color:#652BB0; font-size:20px;">Vous avez dépassé votre quota mensuel</h2>
<p style="color:#3f3f46; line-height:1.6;">Bonjour {full_name},</p>
<p style="color:#3f3f46; line-height:1.6;">
  Vous avez utilisé <strong>{used}</strong> questions ce mois-ci sur les
  <strong>{quota}</strong> incluses dans votre offre {plan_label}.
  Dans le cadre de notre politique « fair use », nous ne bloquons jamais
  vos questions &mdash; mais ce niveau d'usage suggère qu'un plan supérieur
  vous conviendrait mieux.
</p>
<p style="color:#3f3f46; line-height:1.6;">Deux options pour continuer sereinement&nbsp;:</p>
<ul style="color:#3f3f46; line-height:1.8; padding-left:20px;">
  <li><strong>Passer à l'offre supérieure</strong> &mdash; plus de questions, pas de limite à surveiller chaque mois.</li>
  <li><strong>Acheter un pack booster</strong> &mdash; +200 questions pour 39&nbsp;€&nbsp;HT, valables jusqu'à consommation complète.</li>
</ul>
<p style="text-align:center; margin:32px 0;">
  <a href="{upgrade_url}" style="display:inline-block; background-color:#652BB0; color:#ffffff; padding:14px 32px; border-radius:8px; text-decoration:none; font-weight:600; font-size:15px;">
    Gérer mon abonnement
  </a>
</p>
<p style="color:#94a3b8; font-size:13px; line-height:1.5;">
  Cet email est envoyé une seule fois par mois. Le quota se réinitialise au début du mois prochain.
</p>"""


def render_quota_hard_warning_email(
    full_name: str,
    plan_label: str,
    used: int,
    quota: int,
    upgrade_url: str,
) -> tuple[str, str]:
    """Return (subject, html_body) for the over-quota upsell email."""
    subject = f"Vous avez dépassé votre quota mensuel AORIA RH ({used}/{quota})"
    content = QUOTA_HARD_WARNING_CONTENT.format(
        full_name=full_name,
        plan_label=plan_label,
        used=used,
        quota=quota,
        upgrade_url=upgrade_url,
    )
    html = BASE_TEMPLATE.format(
        subject=subject,
        content=content,
        year=datetime.now().year,
    )
    return subject, html


# ---------------------------------------------------------------------------
# Subscription confirmation + cancellation
# ---------------------------------------------------------------------------


SUBSCRIPTION_CONFIRMED_CONTENT = """\
<h2 style="margin-top:0; color:#652BB0; font-size:20px;">Bienvenue sur {plan_label}</h2>
<p style="color:#3f3f46; line-height:1.6;">Bonjour {full_name},</p>
<p style="color:#3f3f46; line-height:1.6;">
  Votre abonnement à l'offre <strong>{plan_label}</strong> ({cycle_label}) est actif.
  Voici ce qui est inclus&nbsp;:
</p>
<ul style="color:#3f3f46; line-height:1.8; padding-left:20px; margin:12px 0;">
{features_list}
</ul>
<table style="width:100%; border-collapse:collapse; margin:24px 0; background:#f5f3ff; border-radius:8px;">
  <tr>
    <td style="padding:12px 16px; color:#3f3f46;">Prochaine échéance</td>
    <td style="padding:12px 16px; color:#3f3f46; text-align:right;"><strong>{next_billing_date}</strong></td>
  </tr>
</table>
<p style="text-align:center; margin:32px 0;">
  <a href="{billing_url}" style="display:inline-block; background-color:#652BB0; color:#ffffff; padding:14px 32px; border-radius:8px; text-decoration:none; font-weight:600; font-size:15px;">
    Gérer mon abonnement
  </a>
</p>
{invoice_section}
<p style="color:#94a3b8; font-size:13px; line-height:1.5;">
  Vous pouvez modifier ou résilier votre abonnement à tout moment depuis votre espace client.
  Un reçu officiel vous est également envoyé par Stripe à la même adresse.
</p>
<p style="color:#94a3b8; font-size:13px; line-height:1.5;">
  Une question ? Écrivez-nous à <a href="mailto:hello@aoriarh.fr" style="color:#652BB0;">hello@aoriarh.fr</a>.
</p>"""


SUBSCRIPTION_INVOICE_LINK = """\
<p style="text-align:center; margin:12px 0;">
  <a href="{invoice_url}" style="color:#652BB0; text-decoration:underline; font-size:13px;">
    Voir le reçu Stripe
  </a>
</p>"""


SUBSCRIPTION_CANCELED_CONTENT = """\
<h2 style="margin-top:0; color:#652BB0; font-size:20px;">Votre abonnement AORIA RH est résilié</h2>
<p style="color:#3f3f46; line-height:1.6;">Bonjour {full_name},</p>
<p style="color:#3f3f46; line-height:1.6;">
  Votre abonnement à l'offre <strong>{plan_label}</strong> a bien été résilié.
  Vous conservez l'accès jusqu'au <strong>{end_date}</strong> — au-delà, vos données
  seront conservées <strong>30 jours supplémentaires</strong> pour vous permettre de reprendre
  si vous changez d'avis.
</p>
<p style="text-align:center; margin:32px 0;">
  <a href="{billing_url}" style="display:inline-block; background-color:#652BB0; color:#ffffff; padding:14px 32px; border-radius:8px; text-decoration:none; font-weight:600; font-size:15px;">
    Réactiver mon abonnement
  </a>
</p>
<p style="color:#94a3b8; font-size:13px; line-height:1.5;">
  Après cette période de 30 jours, l'ensemble de vos documents, conversations et
  configurations seront définitivement supprimés, conformément à notre politique
  de conservation.
</p>
<p style="color:#94a3b8; font-size:13px; line-height:1.5;">
  Une remarque sur l'outil ? Un mail à hello@aoriarh.fr nous aide à l'améliorer.
</p>"""


SUBSCRIPTION_REACTIVATED_CONTENT = """\
<h2 style="margin-top:0; color:#652BB0; font-size:20px;">Votre abonnement AORIA RH est réactivé</h2>
<p style="color:#3f3f46; line-height:1.6;">Bonjour {full_name},</p>
<p style="color:#3f3f46; line-height:1.6;">
  Votre abonnement à l'offre <strong>{plan_label}</strong> est à nouveau actif —
  la résiliation prévue a bien été annulée. Aucune interruption de service
  n'aura lieu.
</p>
<table style="width:100%; border-collapse:collapse; margin:24px 0; background:#f5f3ff; border-radius:8px;">
  <tr>
    <td style="padding:12px 16px; color:#3f3f46;">Prochaine échéance</td>
    <td style="padding:12px 16px; color:#3f3f46; text-align:right;"><strong>{next_billing_date}</strong></td>
  </tr>
</table>
<p style="text-align:center; margin:32px 0;">
  <a href="{billing_url}" style="display:inline-block; background-color:#652BB0; color:#ffffff; padding:14px 32px; border-radius:8px; text-decoration:none; font-weight:600; font-size:15px;">
    Voir mon abonnement
  </a>
</p>"""


def render_subscription_confirmed_email(
    full_name: str,
    plan: str,
    plan_label: str,
    cycle: str,
    next_billing_date: str,
    billing_url: str,
    invoice_url: str | None = None,
) -> tuple[str, str]:
    """Return (subject, html_body) for the subscription confirmation email."""
    cycle_label = "mensuel" if cycle == "monthly" else "annuel"
    subject = f"Bienvenue sur AORIA RH {plan_label} — abonnement confirmé"

    invoice_section = ""
    if invoice_url:
        invoice_section = SUBSCRIPTION_INVOICE_LINK.format(invoice_url=invoice_url)

    features = PLAN_FEATURES.get(plan, [])
    features_list = (
        "\n".join(f"<li>{f}</li>" for f in features)
        or "<li>Accès complet à la plateforme AORIA RH</li>"
    )

    content = SUBSCRIPTION_CONFIRMED_CONTENT.format(
        full_name=full_name,
        plan_label=plan_label,
        cycle_label=cycle_label,
        next_billing_date=next_billing_date,
        billing_url=billing_url,
        invoice_section=invoice_section,
        features_list=features_list,
    )
    html = BASE_TEMPLATE.format(
        subject=subject,
        content=content,
        year=datetime.now().year,
    )
    return subject, html


def render_subscription_canceled_email(
    full_name: str,
    plan_label: str,
    end_date: str,
    billing_url: str,
) -> tuple[str, str]:
    """Return (subject, html_body) for the subscription cancellation email."""
    subject = "Votre abonnement AORIA RH est résilié"
    content = SUBSCRIPTION_CANCELED_CONTENT.format(
        full_name=full_name,
        plan_label=plan_label,
        end_date=end_date,
        billing_url=billing_url,
    )
    html = BASE_TEMPLATE.format(
        subject=subject,
        content=content,
        year=datetime.now().year,
    )
    return subject, html


def render_subscription_reactivated_email(
    full_name: str,
    plan_label: str,
    next_billing_date: str,
    billing_url: str,
) -> tuple[str, str]:
    """Return (subject, html_body) for the subscription reactivation email."""
    subject = "Votre abonnement AORIA RH est réactivé"
    content = SUBSCRIPTION_REACTIVATED_CONTENT.format(
        full_name=full_name,
        plan_label=plan_label,
        next_billing_date=next_billing_date,
        billing_url=billing_url,
    )
    html = BASE_TEMPLATE.format(
        subject=subject,
        content=content,
        year=datetime.now().year,
    )
    return subject, html



DOWNGRADE_OVERFLOW_CONTENT = """\
<h2 style="margin-top:0; color:#652BB0; font-size:20px;">Votre compte dépasse les limites de votre nouvelle offre</h2>
<p style="color:#3f3f46; line-height:1.6;">Bonjour {full_name},</p>
<p style="color:#3f3f46; line-height:1.6;">
  Votre abonnement vient de passer de l'offre <strong>{previous_plan}</strong>
  à l'offre <strong>{new_plan}</strong>. Votre compte contient actuellement plus
  d'éléments que l'offre <strong>{new_plan}</strong> n'en autorise&nbsp;:
</p>
<ul style="color:#3f3f46; line-height:1.8; padding-left:20px; margin:12px 0;">
{reasons_list}
</ul>
<p style="color:#3f3f46; line-height:1.6;">
  La création de nouveaux éléments est bloquée tant que votre compte n'est pas
  revenu sous ces limites. Merci de supprimer les éléments en trop sous 14 jours.
</p>
<p style="color:#3f3f46; line-height:1.6;">
  Pour conserver l'existant, vous pouvez passer à une offre supérieure.
</p>
<p style="text-align:center; margin:32px 0;">
  <a href="{billing_url}" style="display:inline-block; background-color:#652BB0; color:#ffffff; padding:14px 32px; border-radius:8px; text-decoration:none; font-weight:600; font-size:15px;">
    Voir les offres
  </a>
</p>"""


def render_downgrade_overflow_email(
    full_name: str,
    previous_plan: str,
    new_plan: str,
    reasons: list[str],
    billing_url: str,
) -> tuple[str, str]:
    """Return (subject, html_body) for the email sent when a downgrade leaves too much data."""
    subject = "Votre compte AORIA RH dépasse les limites de votre nouvelle offre"
    content = DOWNGRADE_OVERFLOW_CONTENT.format(
        full_name=escape(full_name or ""),
        previous_plan=escape(previous_plan),
        new_plan=escape(new_plan),
        reasons_list="\n".join(f"  <li>{escape(r)}</li>" for r in reasons),
        billing_url=escape(billing_url),
    )
    html = BASE_TEMPLATE.format(subject=subject, content=content, year=datetime.now().year)
    return subject, html

# ---------------------------------------------------------------------------
# Invite plan (admin-assigned free plan)
# ---------------------------------------------------------------------------


INVITE_PLAN_ASSIGNED_CONTENT = """\
<h2 style="margin-top:0; color:#652BB0; font-size:20px;">Votre plan Invité est actif</h2>
<p style="color:#3f3f46; line-height:1.6;">Bonjour {full_name},</p>
<p style="color:#3f3f46; line-height:1.6;">
  Nous vous offrons le plan <strong>Invité</strong> sur votre compte AORIA RH.
  Il est gratuit et accessible jusqu'au <strong>{end_date}</strong>.
</p>
<p style="color:#3f3f46; line-height:1.6;">Ce que comprend votre plan Invité&nbsp;:</p>
<ul style="color:#3f3f46; line-height:1.8; padding-left:20px; margin:12px 0;">
{features_list}
</ul>
<p style="color:#3f3f46; line-height:1.6;">
  Aucune action de votre part, c'est déjà actif sur votre compte.
</p>
<p style="text-align:center; margin:32px 0;">
  <a href="{billing_url}" style="display:inline-block; background-color:#652BB0; color:#ffffff; padding:14px 32px; border-radius:8px; text-decoration:none; font-weight:600; font-size:15px;">
    Ouvrir AORIA RH
  </a>
</p>
<p style="color:#3f3f46; line-height:1.6;">
  À l'expiration, votre compte reviendra automatiquement sur l'offre Essai.
  Pour continuer à utiliser AORIA RH au-delà, vous pourrez souscrire depuis
  votre espace Abonnement.
</p>
<p style="color:#3f3f46; line-height:1.6;">
  <strong>N'hésitez pas à nous faire des retours en passant par l'app, depuis le bouton
  en bas à droite de l'interface.</strong>
</p>
<p style="color:#3f3f46; line-height:1.6;">Merci de votre confiance.</p>
<p style="color:#3f3f46; line-height:1.6;">L'équipe AORIA RH</p>"""


_FRENCH_MONTHS = (
    "janvier",
    "février",
    "mars",
    "avril",
    "mai",
    "juin",
    "juillet",
    "août",
    "septembre",
    "octobre",
    "novembre",
    "décembre",
)


def _format_french_date(value: datetime) -> str:
    """Format a datetime as '22 novembre 2026' without depending on a system locale."""
    return f"{value.day} {_FRENCH_MONTHS[value.month - 1]} {value.year}"


def render_invite_plan_assigned_email(
    full_name: str,
    plan_expires_at: datetime,
    billing_url: str,
) -> tuple[str, str]:
    """Return (subject, html_body) for the "your account moved to the Invité plan" email."""
    subject = "Votre compte AORIA RH passe sur le plan Invité"

    features = PLAN_FEATURES.get("invite", [])
    features_list = "\n".join(f"<li>{f}</li>" for f in features)

    content = INVITE_PLAN_ASSIGNED_CONTENT.format(
        full_name=full_name or "",
        end_date=_format_french_date(plan_expires_at),
        features_list=features_list,
        billing_url=billing_url,
    )
    html = BASE_TEMPLATE.format(
        subject=subject,
        content=content,
        year=datetime.now().year,
    )
    return subject, html


# ---------------------------------------------------------------------------
# Bienvenue : envoyé quand l'inscription self-service se termine (création de
# la première organisation du compte). Les exemples montrent ce que l'outil
# sait faire, pas des questions que tout RH connaît déjà.
# ---------------------------------------------------------------------------
_WELCOME_RECAP_STYLE = (
    "background:#f5f3ff; border-radius:8px; padding:14px 18px; margin:18px 0; "
    "font-size:14px; color:#3f3f46; line-height:1.7;"
)
_WELCOME_EXAMPLE_STYLE = (
    "border-left:3px solid #652BB0; background:#faf8ff; padding:10px 14px; "
    "margin:0 0 10px 0; border-radius:0 6px 6px 0;"
)


def _welcome_example(title: str, question: str) -> str:
    return (
        f'<div style="{_WELCOME_EXAMPLE_STYLE}">'
        f'<div style="font-weight:600; color:#652BB0; font-size:14px;">{escape(title)}</div>'
        f'<div style="font-size:14px; color:#3f3f46; margin-top:2px;">{escape(question)}</div>'
        "</div>"
    )


def render_welcome_email(
    full_name: str,
    email: str,
    organisation_name: str,
    convention_label: str | None,
    trial_ends_at: datetime | None,
    google_login: bool,
    now: datetime,
) -> tuple[str, str]:
    """Return (subject, html_body) for the welcome email sent after signup."""
    subject = "Bienvenue sur AORIA RH, votre compte est prêt"
    first_name = (full_name or "").strip().split(" ")[0]
    greeting = f"Bienvenue, {escape(first_name)} !" if first_name else "Bienvenue !"

    login_line = (
        "Connexion : <strong>avec votre compte Google</strong>"
        if google_login
        else f"Identifiant : <strong>{escape(email)}</strong>"
    )
    recap = [f"<div>{login_line}</div>"]
    recap.append(f"<div>Organisation : <strong>{escape(organisation_name)}</strong></div>")
    if convention_label:
        recap.append(
            f"<div>Convention collective : <strong>{escape(convention_label)}</strong></div>"
        )
    if trial_ends_at is not None:
        recap.append(
            "<div>Essai gratuit jusqu'au "
            f"<strong>{_format_french_date(trial_ends_at)}</strong></div>"
        )

    # Date de début réaliste : 5 semaines avant l'envoi, pour que le renouvellement
    # de l'essai reste une vraie question au moment où le mail est lu.
    start = now - timedelta(weeks=5)
    start_label = f"{start.day} {_FRENCH_MONTHS[start.month - 1]}"
    examples = [
        _welcome_example(
            "Calculer une indemnité",
            "« Un salarié demande une rupture conventionnelle. 5 ans d'ancienneté, "
            "2 800 € brut par mois. Combien ça me coûte au minimum ? »",
        ),
        _welcome_example(
            "Trouver la date exacte d'un délai",
            f"« Une salariée a commencé le {start_label} avec 2 mois d'essai. "
            "Peut-on renouveler, et jusqu'à quelle date au plus tard ? »",
        ),
    ]
    if convention_label:
        first_ccn = convention_label.split(", ")[0]
        examples.append(
            _welcome_example(
                "Appliquer votre convention collective",
                "« Un salarié est en arrêt maladie depuis 10 jours. Que prévoit la "
                f"convention {first_ccn} pour le maintien de son salaire ? »",
            )
        )
    examples += [
        _welcome_example(
            "Relire un document",
            "Joignez un contrat de travail : « Y a-t-il des clauses manquantes, "
            "illégales ou contraires à notre convention ? »",
        ),
        _welcome_example(
            "Rédiger un courrier",
            "« Rédige un avertissement pour un salarié arrivé 5 fois en retard ce "
            "mois-ci, malgré un rappel oral. »",
        ),
    ]

    chat_url = f"{settings.frontend_url.rstrip('/')}/chat"
    content = f"""\
<h2 style="margin-top:0; color:#652BB0; font-size:20px;">{greeting}</h2>
<p style="{_TEXT_STYLE}">Votre inscription est bien enregistrée. Votre compte est prêt et vous pouvez poser vos questions dès maintenant.</p>
<div style="{_WELCOME_RECAP_STYLE}">{"".join(recap)}</div>
<p style="text-align:center; margin:26px 0;"><a href="{chat_url}" style="{_BUTTON_STYLE}">Poser ma première question</a></p>
<p style="{_TEXT_STYLE} margin-bottom:10px;">Voici ce que vous pouvez lui demander, avec un exemple à essayer :</p>
{"".join(examples)}
<p style="{_TEXT_STYLE} margin-top:16px;">Chaque réponse cite ses sources : Code du travail, convention collective, jurisprudence. Vous pouvez l'enregistrer en fiche pratique PDF.</p>
<p style="{_TEXT_STYLE}">Une question sur l'outil ? Répondez simplement à ce mail, nous vous lisons.</p>
<p style="{_TEXT_STYLE} margin-bottom:0;">À très vite,<br><strong>L'équipe Aoria RH</strong></p>
<p style="{_SMALL_STYLE} margin-top:22px;">Vous n'êtes pas à l'origine de cette inscription ? Répondez à ce mail et nous supprimerons le compte.</p>"""
    html = BASE_TEMPLATE.format(subject=subject, content=content, year=now.year)
    return subject, html
