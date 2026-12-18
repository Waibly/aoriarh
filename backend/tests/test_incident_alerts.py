"""Slack wording: level, plain French, the client's name, mentions, morning summary."""

import json
import time
import uuid
from datetime import UTC, datetime

import httpx
import pytest

from app.observability import alerts, notifier, store
from app.observability.notifier import deliver_one, send_digest

WEBHOOK = "https://hooks.slack.com/services/test"


@pytest.fixture
def spool(tmp_path, monkeypatch):
    monkeypatch.setenv("INCIDENT_DB", str(tmp_path / "incidents.sqlite3"))
    monkeypatch.delenv("POSTGRES_HOST", raising=False)
    monkeypatch.delenv("AORIA_SLACK_MENTION_VANESSA", raising=False)
    monkeypatch.delenv("AORIA_SLACK_MENTION_DAVID", raising=False)
    token = store.context.set(None)
    yield
    store.context.reset(token)


def age_all():
    with store.connection() as db:
        db.execute("UPDATE incidents SET created=?", (time.time() - 10,))


async def send_all(monkeypatch=None, who=None):
    messages = []

    def accept(request):
        messages.append(json.loads(request.content))
        return httpx.Response(200, text="ok")

    if monkeypatch is not None:

        async def fake_identity(payload, db=None):
            return who or {}

        monkeypatch.setattr(notifier, "resolve_identity", fake_identity)
    async with httpx.AsyncClient(transport=httpx.MockTransport(accept)) as client:
        while await deliver_one(client, WEBHOOK):
            pass
    return messages


@pytest.mark.parametrize(
    "payload,level",
    [
        ({"code": "http_error", "status": 404, "location": "unmatched_route"}, "normal"),
        ({"code": "http_error", "status": 401, "user_id": "u"}, "normal"),
        ({"code": "http_error", "status": 422, "user_id": "u"}, "normal"),
        ({"code": "form_invalid"}, "normal"),
        ({"code": "resource_error", "user_id": "u"}, "normal"),
        (
            {
                "code": "http_error",
                "status": 400,
                "user_id": "u",
                "location": "/{conversation_id}/documents",
            },
            "client",
        ),
        ({"code": "stream_error", "user_id": "u"}, "client"),
        ({"code": "stream_error"}, "tech"),
        ({"code": "request_timeout", "user_id": "u"}, "client"),
        ({"code": "http_error", "status": 502, "user_id": "u"}, "client"),
        ({"code": "http_error", "status": 500}, "tech"),
        ({"code": "document_failed", "organisation_id": "o"}, "client"),
        ({"code": "document_failed"}, "tech"),
        ({"code": "sync_failed"}, "tech"),
        ({"code": "something_new"}, "tech"),
        ({"code": "stream_error", "reason": "provider_quota_exhausted"}, "urgent"),
        ({"code": "quality_answer_flagged"}, "urgent"),
        ({"code": "model_unavailable", "reason": "in_use", "location": "gpt-x"}, "urgent"),
        ({"code": "model_unavailable", "reason": "offered", "location": "gpt-x"}, "tech"),
    ],
)
def test_every_incident_gets_a_level(payload, level):
    assert alerts.classify(payload).level == level


async def test_normal_noise_is_never_sent_alone_but_kept(spool):
    for _ in range(5):
        store.capture(
            "http_error",
            source="backend",
            status=404,
            location="unmatched_route",
            request_id=str(uuid.uuid4()),
        )
    store.capture("http_error", source="app", status=401, request_id=str(uuid.uuid4()))
    age_all()
    assert await send_all() == []
    with store.connection() as db:
        rows = db.execute("SELECT state, last_error FROM incidents").fetchall()
    assert len(rows) == 6
    assert {tuple(r) for r in rows} == {("ignored", "summary_only")}


async def test_client_problem_names_the_client_and_links_to_the_account(spool, monkeypatch):
    account = str(uuid.uuid4())
    store.capture(
        "stream_error", source="app", user_id=str(uuid.uuid4()), request_id=str(uuid.uuid4())
    )
    age_all()
    who = {
        "name": "Julie <Martin>",
        "organisation": "Boulangerie & Co",
        "plan": "gratuit",
        "account_id": account,
    }
    [message] = await send_all(monkeypatch, who)
    text = json.dumps(message, ensure_ascii=False)
    assert "🟠 Une réponse s’est arrêtée en cours de route" in text
    assert "Julie &lt;Martin&gt;" in text and "*Boulangerie &amp; Co*" in text
    assert "(Essai)" in text
    assert f"https://app.aoriarh.fr/admin/clients/{account}" in text
    # Technical cause: David is named, Vanessa is not pinged.
    assert "*David*" in text and "Vanessa" not in text
    assert "user_id" not in text  # no raw identifiers in the readable part


async def test_tech_mentions_david_with_his_slack_id(spool, monkeypatch):
    monkeypatch.setenv("AORIA_SLACK_MENTION_DAVID", "U012ABCDEF")
    monkeypatch.setenv("AORIA_SLACK_MENTION_VANESSA", "U098ZYXWVU")
    store.capture("sync_failed", source="worker", sync_id=str(uuid.uuid4()), items_failed=2)
    age_all()
    [message] = await send_all(monkeypatch)
    text = json.dumps(message, ensure_ascii=False)
    assert "<@U012ABCDEF>" in text and "<@U098ZYXWVU>" not in text
    assert "🔵 Synchronisation en échec" in text
    assert "code=sync_failed" in text


async def test_quality_alert_keeps_its_references_and_shows_the_error_types(spool, monkeypatch):
    monkeypatch.setenv("AORIA_SLACK_MENTION_VANESSA", "U098ZYXWVU")
    account, message_id = str(uuid.uuid4()), str(uuid.uuid4())
    store.capture(
        "quality_answer_flagged",
        key="quality:" + message_id,
        source="worker",
        account_id=account,
        message_id=message_id,
        conversation_id=str(uuid.uuid4()),
        items_failed=1,
    )
    with store.connection() as db:
        payload = json.loads(db.execute("SELECT payload FROM incidents").fetchone()[0])
    # The fields dropped before this change are now stored (IDs only).
    assert payload["message_id"] == message_id and payload["account_id"] == account
    age_all()
    who = {
        "name": "Julie Martin",
        "organisation": "Boulangerie",
        "account_id": account,
        "account_name": "Boulangerie",
        "kinds": ["date"],
    }
    [message] = await send_all(monkeypatch, who)
    text = json.dumps(message, ensure_ascii=False)
    assert "🔴 Erreur confirmée dans une réponse" in text
    assert "<@U098ZYXWVU>" in text and "David" not in text
    assert "Date ou délai" in text
    assert "message_id=" + message_id in text
    assert message["blocks"][-1]["type"] == "actions"


async def test_morning_summary_once_a_day_after_nine(spool, monkeypatch):
    nine_past = datetime(2026, 12, 16, 8, 5, tzinfo=UTC).timestamp()  # 09:05 Paris
    yesterday = datetime(2026, 12, 15, 10, 0, tzinfo=UTC).timestamp()
    for code, extra in [
        ("http_error", {"status": 404, "location": "unmatched_route"}),
        ("http_error", {"status": 404, "location": "unmatched_route"}),
        ("stream_error", {"user_id": str(uuid.uuid4())}),
        ("sync_failed", {"sync_id": str(uuid.uuid4())}),
    ]:
        store.capture(code, source="app", request_id=str(uuid.uuid4()), **extra)
    with store.connection() as db:
        db.execute("UPDATE incidents SET created=?", (yesterday,))
    messages = []

    def accept(request):
        messages.append(json.loads(request.content))
        return httpx.Response(200, text="ok")

    async with httpx.AsyncClient(transport=httpx.MockTransport(accept)) as client:
        assert not await send_digest(client, WEBHOOK, now=nine_past - 3600)  # 08:05
        assert await send_digest(client, WEBHOOK, now=nine_past)
        assert not await send_digest(client, WEBHOOK, now=nine_past + 600)
    [message] = messages
    text = json.dumps(message, ensure_ascii=False)
    assert "Résumé d’hier, mardi 15 décembre" in text
    assert "Aucun problème grave" in text
    assert "1 client(s) gêné(s)" in text
    assert "2 robots sur des pages inexistantes" in text
    assert "Synchronisation en échec" in text


async def test_identity_lookup_failure_still_sends(spool, monkeypatch):
    monkeypatch.setenv("POSTGRES_HOST", "127.0.0.1")
    monkeypatch.setenv("POSTGRES_PORT", "1")
    monkeypatch.setenv("POSTGRES_USER", "x")
    monkeypatch.setenv("POSTGRES_PASSWORD", "x")
    monkeypatch.setenv("POSTGRES_DB", "x")
    store.capture(
        "stream_error", source="app", user_id=str(uuid.uuid4()), request_id=str(uuid.uuid4())
    )
    age_all()
    [message] = await send_all()
    assert "Client non retrouvé" in json.dumps(message, ensure_ascii=False)
