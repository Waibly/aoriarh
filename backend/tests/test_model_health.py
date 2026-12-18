"""Daily model check: a retired model raises an incident, a working one does not."""

from unittest.mock import AsyncMock, MagicMock

import httpx
import openai
import pytest

from app.services import model_health


def _not_found(model: str) -> openai.NotFoundError:
    request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    response = httpx.Response(404, request=request)
    return openai.NotFoundError(
        f"The model `{model}` has been deprecated", response=response, body=None
    )


@pytest.fixture
def captured(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "app.observability.store.capture",
        lambda code, **fields: calls.append((code, fields)),
    )
    return calls


@pytest.mark.asyncio
async def test_retired_model_in_use_is_reported(monkeypatch, captured):
    monkeypatch.setattr(
        model_health,
        "models_to_check",
        AsyncMock(return_value={"gpt-alive": True, "gpt-retired": True, "gpt-option": False}),
    )

    async def create(*, model, **kwargs):
        if model != "gpt-alive":
            raise _not_found(model)
        return MagicMock()

    client = MagicMock()
    client.chat.completions.create = AsyncMock(side_effect=create)

    results = await model_health.run_model_checks(db=None, client=client)

    assert {r.model: r.ok for r in results} == {
        "gpt-alive": True,
        "gpt-retired": False,
        "gpt-option": False,
    }
    reasons = {fields["location"]: fields["reason"] for _, fields in captured}
    assert reasons == {"gpt-retired": "in_use", "gpt-option": "offered"}
    assert all(code == "model_unavailable" for code, _ in captured)
    # A real generation call, not models.retrieve: retired models still pass retrieve.
    assert client.chat.completions.create.await_count == 3


@pytest.mark.asyncio
async def test_network_failure_is_not_reported_as_retired_model(monkeypatch, captured):
    monkeypatch.setattr(
        model_health, "models_to_check", AsyncMock(return_value={"gpt-alive": True})
    )
    client = MagicMock()
    client.chat.completions.create = AsyncMock(
        side_effect=openai.APIConnectionError(request=httpx.Request("POST", "https://x"))
    )

    with pytest.raises(openai.APIConnectionError):
        await model_health.run_model_checks(db=None, client=client)
    assert captured == []


def test_no_retired_model_left_in_code():
    """gpt-5, gpt-5-mini and gpt-5-nano were refused by OpenAI on 18/12/2026."""
    import app.rag.config as rag_config
    from app.rag.active_model import AVAILABLE_MODEL_IDS

    retired = {"gpt-5", "gpt-5-mini", "gpt-5-nano"}
    assert rag_config.EXPAND_MODEL not in retired
    assert not AVAILABLE_MODEL_IDS & retired
