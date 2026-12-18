"""Daily check that every OpenAI model we call still answers.

OpenAI retires models without breaking `models.retrieve` (it kept answering for
gpt-5-mini, gpt-5-nano and gpt-5 after they were refused at generation): only a
real completion proves a model still works. Incident of 18/12/2026: the public
demo answered « Le routage de la question a échoué » for days unnoticed.

One tiny completion per distinct model (a few dozen tokens in total). A model
in use that fails raises an urgent alert; a model only offered in the admin
raises a technical one, so nobody selects a dead model.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import get_args

import openai
from openai import AsyncOpenAI

from app.core.config import settings

logger = logging.getLogger(__name__)

# Real refusals of the model itself (retired, unknown, not allowed for our key).
_MODEL_REFUSALS = (openai.NotFoundError, openai.PermissionDeniedError, openai.BadRequestError)


@dataclass(frozen=True)
class ModelCheck:
    model: str
    in_use: bool
    ok: bool
    error: str | None = None


async def models_to_check(db) -> dict[str, bool]:
    """Every model the code can call, mapped to True when it is in use right now."""
    import app.rag.config as rag_config
    from app.rag.active_model import AVAILABLE_MODEL_IDS, get_generation_model
    from app.services.fiche_service import FICHE_MODEL
    from app.services.linkedin_post_service import LINKEDIN_POST_MODEL
    from app.services.platform_settings import QualityReviewSettings, get_quality_review_settings
    from app.services.social_media_service import SOCIAL_MEDIA_MODEL
    from app.services.x_post_service import X_POST_MODEL

    reviewer = await get_quality_review_settings(db, use_cache=False)
    in_use = {
        await get_generation_model(use_cache=False),
        rag_config.LLM_MODEL,
        rag_config.DRAFTING_MODEL,
        rag_config.CONVERSATION_PLANNER_MODEL,
        rag_config.EXPAND_MODEL,
        settings.demo_llm_model,
        reviewer.reviewer_model,
        FICHE_MODEL,
        SOCIAL_MEDIA_MODEL,
        LINKEDIN_POST_MODEL,
        X_POST_MODEL,
    }
    offered = set(AVAILABLE_MODEL_IDS) | set(
        get_args(QualityReviewSettings.model_fields["reviewer_model"].annotation)
    )
    models = {model: False for model in offered}
    models.update({model: True for model in in_use})
    return models


async def check_model(client: AsyncOpenAI, model: str) -> str | None:
    """None when the model answers, otherwise a short error label."""
    try:
        await client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "Réponds : ok"}],
            max_completion_tokens=200,
            reasoning_effort="low",
        )
        return None
    except _MODEL_REFUSALS as exc:
        return f"{type(exc).__name__}: {str(exc)[:200]}"


async def run_model_checks(db, client: AsyncOpenAI | None = None) -> list[ModelCheck]:
    from app.observability.store import capture

    client = client or AsyncOpenAI(api_key=settings.openai_api_key, timeout=60, max_retries=2)
    day = datetime.now(UTC).strftime("%Y-%m-%d")
    results = []
    for model, in_use in sorted((await models_to_check(db)).items()):
        error = await check_model(client, model)
        results.append(ModelCheck(model=model, in_use=in_use, ok=error is None, error=error))
        if error is None:
            continue
        logger.error("Model unavailable: %s (in_use=%s) — %s", model, in_use, error)
        capture(
            "model_unavailable",
            key=f"model_unavailable:{model}:{day}",
            source="worker",
            job_name="run_model_health_check",
            location=model,
            reason="in_use" if in_use else "offered",
        )
    return results
