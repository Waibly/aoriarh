"""Modèle qui rédige les réponses, choisi depuis l'admin (Coûts techniques).

Le choix est stocké dans Redis pour être partagé par tous les processus : l'API
tourne sur plusieurs workers, et un réglage gardé en mémoire dans un seul
processus ne s'appliquerait qu'à une partie des questions. Chaque processus
relit Redis au plus toutes les `_CACHE_TTL_SECONDS` secondes ; sans Redis, la
valeur de configuration (`rag_config.LLM_MODEL`) sert de repli.
"""

from __future__ import annotations

import logging
import time

import app.rag.config as rag_config

logger = logging.getLogger(__name__)

REDIS_KEY = "aoriarh:llm_model"
_CACHE_TTL_SECONDS = 10.0

# Modèles proposés dans l'admin. Prix en dollars par million de jetons (entrée, sortie).
AVAILABLE_MODELS: list[dict] = [
    {"id": "gpt-6-luna", "label": "GPT-6 Luna", "input_1m": 0.10, "output_1m": 0.50},
    {"id": "gpt-5.6-terra", "label": "GPT-5.6 Terra", "input_1m": 2.00, "output_1m": 12.00},
    {"id": "gpt-5.2", "label": "GPT-5.2", "input_1m": 1.75, "output_1m": 14.00},
    {"id": "gpt-5", "label": "GPT-5", "input_1m": 1.25, "output_1m": 10.00},
]
AVAILABLE_MODEL_IDS = frozenset(m["id"] for m in AVAILABLE_MODELS)

# (instant de lecture, valeur lue dans Redis ou None si absente / illisible)
_cache: tuple[float, str | None] | None = None


async def _redis():
    import redis.asyncio as aioredis

    from app.core.config import settings

    return aioredis.from_url(
        settings.redis_url, decode_responses=True, socket_connect_timeout=1, socket_timeout=1
    )


async def _read_redis() -> str | None:
    try:
        r = await _redis()
        try:
            return await r.get(REDIS_KEY)
        finally:
            await r.aclose()
    except Exception:
        logger.warning("Active LLM model: Redis unreadable, using config default")
        return None


async def get_generation_model(*, use_cache: bool = True) -> str:
    """Modèle de rédaction actif, identique pour tous les processus."""
    global _cache
    now = time.monotonic()
    if not (use_cache and _cache and now - _cache[0] < _CACHE_TTL_SECONDS):
        _cache = (now, await _read_redis())
    stored = _cache[1]
    if stored:
        rag_config.LLM_MODEL = stored
        return stored
    return rag_config.LLM_MODEL


async def set_generation_model(model: str) -> None:
    """Enregistre le choix pour tous les processus. Lève une erreur si Redis échoue."""
    global _cache
    if model not in AVAILABLE_MODEL_IDS:
        raise ValueError(f"Modèle inconnu : {model}")
    r = await _redis()
    try:
        await r.set(REDIS_KEY, model)
    finally:
        await r.aclose()
    rag_config.LLM_MODEL = model
    _cache = (time.monotonic(), model)


def clear_cache() -> None:
    global _cache
    _cache = None
