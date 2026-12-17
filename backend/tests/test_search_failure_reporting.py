"""A failed search keeps its real cause and is logged at ERROR (Slack alert)."""

import logging

import httpx

from app.rag.agent import _error_chain, _log_retrieval_failure
from app.rag.parent_expansion import RetrievalError
from app.rag.reranker import RerankingError


def _voyage_failure() -> RetrievalError:
    request = httpx.Request("POST", "https://api.voyageai.com/v1/rerank")
    response = httpx.Response(
        400,
        request=request,
        text='{"detail":"The example at index 0 has too many tokens"}',
    )
    try:
        try:
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise RerankingError("reranker_http_400") from exc
        except RerankingError as exc:
            raise RetrievalError("chronological_catalogue_failed") from exc
    except RetrievalError as exc:
        return exc


def test_cause_chain_keeps_provider_message():
    chain = _error_chain(_voyage_failure())
    assert chain[0].startswith("RetrievalError: chronological_catalogue_failed")
    assert chain[1].startswith("RerankingError: reranker_http_400")
    assert "too many tokens" in chain[2]


def test_failure_is_logged_at_error_level(caplog):
    with caplog.at_level(logging.ERROR, logger="app.rag.agent"):
        chain = _log_retrieval_failure("chronology", _voyage_failure())
    assert any(
        r.levelno == logging.ERROR and "chronology" in r.getMessage() for r in caplog.records
    )
    assert len(chain) == 3
