"""Mail de bienvenue : envoyé une fois, à la fin de l'inscription self-service."""

from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import update

from app.models.account import Account
from app.services import organisation_service
from app.services.email import welcome
from app.services.email.templates import render_welcome_email
from tests.conftest import auth_header
from tests.conftest import test_session_factory as session_factory


@pytest.fixture
def scheduled(monkeypatch) -> list[dict]:
    calls: list[dict] = []
    monkeypatch.setattr(
        organisation_service, "schedule_welcome_email", lambda **kw: calls.append(kw)
    )
    return calls


async def _register(client: AsyncClient) -> str:
    res = await client.post(
        "/api/v1/auth/register",
        json={"email": "julie@test.com", "password": "Court1!x", "full_name": "Julie Durand"},
    )
    assert res.status_code == 201
    return res.json()["access_token"]


@pytest.mark.asyncio
async def test_welcome_sent_once_on_first_organisation(
    client: AsyncClient, scheduled: list[dict]
) -> None:
    headers = auth_header(await _register(client))
    res = await client.post(
        "/api/v1/organisations/",
        json={"name": "Atelier Durand", "convention_collective": "Syntec (IDCC 1486)"},
        headers=headers,
    )
    assert res.status_code == 201
    assert len(scheduled) == 1
    sent = scheduled[0]
    assert sent["email"] == "julie@test.com"
    assert sent["organisation_name"] == "Atelier Durand"
    assert sent["convention_label"] == "Syntec (IDCC 1486)"
    assert sent["trial_ends_at"] is not None
    assert sent["google_login"] is False

    # Une deuxième organisation n'est pas une inscription.
    await client.post("/api/v1/organisations/", json={"name": "Deuxième"}, headers=headers)
    assert len(scheduled) == 1


@pytest.mark.asyncio
async def test_no_welcome_without_ccn_label_when_not_subject(
    client: AsyncClient, scheduled: list[dict]
) -> None:
    headers = auth_header(await _register(client))
    await client.post(
        "/api/v1/organisations/",
        json={"name": "Asso", "not_subject_to_ccn": True, "convention_collective": "X (IDCC 1)"},
        headers=headers,
    )
    assert scheduled[0]["convention_label"] is None


@pytest.mark.asyncio
async def test_no_welcome_for_old_account(client: AsyncClient, scheduled: list[dict]) -> None:
    headers = auth_header(await _register(client))
    async with session_factory() as session:
        await session.execute(
            update(Account).values(created_at=datetime.now(UTC) - timedelta(days=30))
        )
        await session.commit()
    res = await client.post("/api/v1/organisations/", json={"name": "Tardive"}, headers=headers)
    assert res.status_code == 201
    assert scheduled == []


def test_render_shows_five_examples_with_convention() -> None:
    subject, html = render_welcome_email(
        full_name="Julie Durand",
        email="julie@exemple.fr",
        organisation_name="Atelier <Durand>",
        convention_label="Syntec (IDCC 1486)",
        trial_ends_at=datetime(2026, 12, 18, tzinfo=UTC),
        google_login=False,
        now=datetime(2026, 12, 4, tzinfo=UTC),
    )
    assert subject == "Bienvenue sur AORIA RH, votre compte est prêt"
    assert "Bienvenue, Julie !" in html
    assert "julie@exemple.fr" in html
    assert "Atelier &lt;Durand&gt;" in html
    assert "18 décembre 2026" in html
    assert "commencé le 30 octobre" in html
    assert "convention Syntec (IDCC 1486)" in html
    assert html.count("border-left:3px solid #652BB0") == 5
    assert "/chat" in html


def test_render_google_without_convention_has_four_examples() -> None:
    _, html = render_welcome_email(
        full_name="",
        email="x@exemple.fr",
        organisation_name="Org",
        convention_label=None,
        trial_ends_at=None,
        google_login=True,
        now=datetime(2026, 12, 4, tzinfo=UTC),
    )
    assert "avec votre compte Google" in html
    assert "x@exemple.fr" not in html
    assert "Essai gratuit" not in html
    assert "Appliquer votre convention" not in html
    assert html.count("border-left:3px solid #652BB0") == 4


@pytest.mark.asyncio
async def test_send_uses_reply_to_and_skips_test_addresses(monkeypatch) -> None:
    sent: list[dict] = []

    async def fake_send(**kw):
        sent.append(kw)
        return True

    monkeypatch.setattr(welcome, "send_email", fake_send)
    args = dict(
        full_name="Julie",
        organisation_name="Org",
        convention_label=None,
        trial_ends_at=None,
        google_login=False,
    )
    assert await welcome.send_welcome_email(email="julie@test.com", **args) is False
    assert sent == []
    assert await welcome.send_welcome_email(email="julie@client-reel.fr", **args) is True
    assert sent[0]["reply_to"] == "hello@aoriarh.fr"


@pytest.mark.asyncio
async def test_send_failure_never_raises(monkeypatch) -> None:
    async def boom(**kw):
        raise RuntimeError("brevo down")

    monkeypatch.setattr(welcome, "send_email", boom)
    ok = await welcome.send_welcome_email(
        full_name="J",
        email="j@client-reel.fr",
        organisation_name="Org",
        convention_label=None,
        trial_ends_at=None,
        google_login=False,
    )
    assert ok is False
