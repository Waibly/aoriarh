"""Rédactions sur un modèle dédié (16/12/2026).

Les questions passent sur le modèle actif (Luna) ; quand le préparateur classe
une demande en rédaction (courrier, note de service, lettre…), la réponse est
rédigée par DRAFTING_MODEL (Terra), quel que soit le modèle actif.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from app.rag.agent import RagTrace
from app.rag.config import DRAFTING_MODEL
from app.services.conversation_orchestrator import PreparedConversation
from tests.conftest import auth_header
from tests.test_chat_stream_timeouts import (
    _fake_result,
    _make_conversation,
    _passthrough_intent,
)


@pytest.mark.parametrize("drafting", [True, False])
async def test_drafting_uses_dedicated_model(
    client: AsyncClient, manager_user: dict, monkeypatch, drafting: bool
) -> None:
    conv_id = await _make_conversation(client, manager_user)
    seen: dict = {}

    async def prepare(*args, **kwargs):
        return PreparedConversation(
            results=[_fake_result()],
            reformulated="question",
            trace=RagTrace(query_original="q", model="gpt-6-luna"),
            documents=[],
            references=[],
            drafting=drafting,
        )

    async def generate(self, *args, **kwargs):
        seen["model_override"] = kwargs.get("model_override")
        yield "Réponse\n"

    monkeypatch.setattr("app.api.conversations.classify_intent", _passthrough_intent)
    monkeypatch.setattr(
        "app.services.conversation_orchestrator.prepare_conversation_context", prepare
    )
    monkeypatch.setattr("app.rag.agent.RAGAgent.stream_generate", generate)
    res = await client.post(
        f"/api/v1/conversations/{conv_id}/chat/stream",
        headers=auth_header(manager_user["token"]),
        json={"message": "Rédige une note de service"},
    )
    assert "chat_done" in res.text
    assert seen["model_override"] == (DRAFTING_MODEL if drafting else None)


def test_drafting_model_is_priced() -> None:
    from app.services.cost_tracker import PRICING

    assert any(model == DRAFTING_MODEL for _, model in PRICING)
