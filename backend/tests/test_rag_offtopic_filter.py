"""Retrait du hors sujet évident : protections et repli technique."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from app.rag import offtopic_filter
from app.rag.search import SearchResult


def _r(source_type, articles=None, text="texte"):
    return SearchResult(
        text=text,
        doc_name="Code du travail" if source_type.startswith("code") else "Doc",
        document_id=f"d-{source_type}-{articles}",
        source_type=source_type,
        norme_niveau=1,
        norme_poids=1.0,
        chunk_index=0,
        score=1.0,
        article_nums=articles,
    )


class FakeLLM:
    def __init__(self, payload=None, exc=None, delay=0.0):
        self.payload, self.exc, self.delay = payload, exc, delay
        self.seen = None
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    async def create(self, **kwargs):
        self.seen = kwargs
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.exc:
            raise self.exc
        return SimpleNamespace(
            usage=None,
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(self.payload)))],
        )


def _removed(*indexes):
    return {"removed": [{"index": i, "reason": "autre sujet"} for i in indexes]}


@pytest.mark.asyncio
async def test_removes_flagged_public_sources_only():
    results = [
        _r("code_travail", ["L6315-1"]),
        _r("code_travail", ["L2314-1"]),
        _r("convention_collective_nationale"),
        _r("arret_cour_cassation"),
    ]
    llm = FakeLLM(_removed(1, 2, 3))
    kept, removed = await offtopic_filter.remove_off_topic(
        llm, "Entretien professionnel et évaluation ?", results, cost_ctx={}
    )
    # La CCN n'est jamais proposée au tri ni retirée.
    assert kept == [results[0], results[2]]
    assert len(removed) == 2
    assert "[2]" not in llm.seen["messages"][1]["content"]


@pytest.mark.asyncio
async def test_article_cited_in_question_is_kept():
    results = [_r("code_travail", ["L.1222-9"]), _r("code_travail", ["L2314-1"])]
    kept, _ = await offtopic_filter.remove_off_topic(
        FakeLLM(_removed(0, 1)), "Que prévoit l'article L1222‑9 ?", results, cost_ctx={}
    )
    assert kept == [results[0]]


@pytest.mark.asyncio
async def test_error_keeps_everything():
    results = [_r("code_travail", ["L2314-1"])]
    kept, removed = await offtopic_filter.remove_off_topic(
        FakeLLM(exc=RuntimeError("boom")), "q", results, cost_ctx={}
    )
    assert kept == results and removed == []


@pytest.mark.asyncio
async def test_timeout_keeps_everything(monkeypatch):
    monkeypatch.setattr(offtopic_filter, "TIMEOUT_S", 0.01)
    results = [_r("code_travail", ["L2314-1"])]
    kept, removed = await offtopic_filter.remove_off_topic(
        FakeLLM(_removed(0), delay=0.5), "q", results, cost_ctx={}
    )
    assert kept == results and removed == []


@pytest.mark.asyncio
async def test_out_of_range_or_protected_indexes_ignored():
    results = [_r("accord_entreprise"), _r("code_travail", ["L1"])]
    kept, removed = await offtopic_filter.remove_off_topic(
        FakeLLM(_removed(0, 7, -1)), "q", results, cost_ctx={}
    )
    assert kept == results and removed == []


@pytest.mark.asyncio
async def test_nothing_filterable_makes_no_call():
    llm = FakeLLM(_removed(0))
    results = [_r("convention_collective_nationale")]
    kept, _ = await offtopic_filter.remove_off_topic(llm, "q", results, cost_ctx={})
    assert kept == results and llm.seen is None
