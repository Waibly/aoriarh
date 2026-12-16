"""Modèle de rédaction partagé entre processus via Redis."""

import pytest

import app.rag.config as rag_config
from app.rag import active_model


class _FakeRedis:
    store: dict[str, str] = {}

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value):
        self.store[key] = value

    async def aclose(self):
        pass


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    _FakeRedis.store = {}
    active_model.clear_cache()
    monkeypatch.setattr(rag_config, "LLM_MODEL", "gpt-5.6-terra")

    async def fake_redis():
        return _FakeRedis()

    monkeypatch.setattr(active_model, "_redis", fake_redis)
    yield
    active_model.clear_cache()


@pytest.mark.asyncio
async def test_falls_back_to_config_when_nothing_stored():
    assert await active_model.get_generation_model() == "gpt-5.6-terra"


@pytest.mark.asyncio
async def test_switch_made_by_another_process_is_seen_after_cache_expiry(monkeypatch):
    assert await active_model.get_generation_model() == "gpt-5.6-terra"
    _FakeRedis.store[active_model.REDIS_KEY] = "gpt-6-luna"  # autre processus
    monkeypatch.setattr(active_model, "_CACHE_TTL_SECONDS", 0.0)
    assert await active_model.get_generation_model() == "gpt-6-luna"
    assert rag_config.LLM_MODEL == "gpt-6-luna"


@pytest.mark.asyncio
async def test_set_rejects_unknown_model():
    with pytest.raises(ValueError):
        await active_model.set_generation_model("gpt-5-mini")


@pytest.mark.asyncio
async def test_set_then_get():
    await active_model.set_generation_model("gpt-6-luna")
    assert _FakeRedis.store[active_model.REDIS_KEY] == "gpt-6-luna"
    assert await active_model.get_generation_model() == "gpt-6-luna"


@pytest.mark.asyncio
async def test_redis_down_uses_config(monkeypatch):
    async def broken():
        raise ConnectionError("down")

    monkeypatch.setattr(active_model, "_redis", broken)
    assert await active_model.get_generation_model() == "gpt-5.6-terra"


def test_luna_is_priced_for_cost_tracking():
    from app.services.cost_tracker import PRICING

    for m in active_model.AVAILABLE_MODELS:
        assert ("openai", m["id"]) in PRICING
        assert PRICING[("openai", m["id"])] == (m["input_1m"], m["output_1m"])


def test_reviewer_accepts_luna():
    from app.services.platform_settings import QualityReviewSettings

    assert QualityReviewSettings(reviewer_model="gpt-6-luna").reviewer_model == "gpt-6-luna"
