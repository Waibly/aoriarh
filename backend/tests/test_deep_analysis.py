"""Analyse approfondie : fusion mécanique, sélection, branchement et repli."""

import asyncio
from types import SimpleNamespace

import pytest

from app.api.conversations import _await_deep_analysis, _merge_deep_sources
from app.rag import deep_analysis as da
from app.rag.search import SearchResult


def _r(doc, idx=0, text="x" * 10, source_type="code_travail", articles=None):
    return SearchResult(
        text=text,
        doc_name=doc,
        document_id=doc,
        source_type=source_type,
        norme_niveau=1,
        norme_poids=1.0,
        chunk_index=idx,
        score=1.0,
        article_nums=articles,
    )


def _fact(quote):
    return da.SensitiveFact(date="d", actor="a", quote=quote, why_it_matters="s", question_ids=[])


def _q(qid, articles=()):
    return da.LegalQuestion(
        id=qid, question=f"piste {qid}", candidate_articles=list(articles), needs=["legislation"]
    )


def _comp(facts, questions, employer=""):
    return da.Comprehension(
        case_employer=employer,
        user_position="p",
        deliverable="savoir",
        sensitive_facts=facts,
        legal_questions=questions,
    )


def test_merge_unions_facts_and_adds_new_articles_only():
    a = _comp([_fact("Donnez-moi le nom du référent")], [_q("1", ["L1132-1"])], "Nexalis")
    b = _comp(
        [_fact("donnez-moi le nom du référent !"), _fact("diagnostic confirmé")],
        [_q("x", ["L1132-1"]), _q("y", ["L1222-9"])],
    )
    merged = da.merge_comprehensions(a, b)
    assert [f.quote for f in merged.sensitive_facts] == [
        "Donnez-moi le nom du référent",
        "diagnostic confirmé",
    ]
    assert merged.case_employer == "Nexalis"
    # Lecture la plus riche (b) ; la piste de a vise un article déjà couvert.
    assert [q.id for q in merged.legal_questions] == ["x", "y"]


def test_select_sources_round_robin_within_budget():
    notes = [
        {"results": [_r("a1", text="x" * 40), _r("a2", text="x" * 40)]},
        {"results": [_r("b1", text="x" * 40), _r("a1", text="x" * 40)]},
    ]
    chosen = da.select_sources(notes, budget=100)
    assert [r.doc_name for r in chosen] == ["a1", "b1"]


@pytest.mark.asyncio
async def test_research_puts_named_article_first_and_follows_up_for_law():
    calls = []

    async def search(query):
        calls.append(query)
        if len(calls) == 1:
            return [_r("arret", source_type="arret_cour_cassation")]
        return [_r("other", articles=["L1"]), _r("code", articles=["L1222-9"])]

    note = await da._research(_q("1", ["L1222-9"]), search)
    assert len(calls) == 2  # aucune loi au premier passage : recherche complémentaire
    assert note["results"][0].doc_name == "code"


def _trace(task=True, error=None):
    plan = {"document_task": {"action": "documents", "objective": "lire"}} if task else {}
    return SimpleNamespace(search_plan=plan, error=error, search_plan_validation={})


def test_merge_deep_sources_keeps_case_documents_and_replaces_law():
    documents = [{"document_id": "doc"}]
    results = [_r("doc", source_type="divers"), _r("old_law")]
    deep = {"sources": [_r("new_law")], "objective": "Traite chaque fait", "trace": {"sources": 1}}
    trace = _trace()
    merged = _merge_deep_sources(results, documents, deep, trace)
    assert [r.doc_name for r in merged] == ["doc", "new_law"]
    task = trace.search_plan["document_task"]
    assert task["action"] == "documents_and_law"
    assert "Traite chaque fait" in task["objective"] and task["objective"].startswith("lire")
    assert trace.search_plan_validation["deep_analysis"]["status"] == "applied"


def test_merge_deep_sources_untouched_on_error_or_empty():
    results = [_r("doc", source_type="divers"), _r("old_law")]
    deep = {"sources": [], "objective": "o", "trace": {}}
    assert _merge_deep_sources(results, [{"document_id": "doc"}], deep, _trace()) == results
    assert (
        _merge_deep_sources(
            results,
            [{"document_id": "doc"}],
            {**deep, "sources": [_r("n")]},
            _trace(error="x"),
        )
        == results
    )


@pytest.mark.asyncio
async def test_failed_deep_analysis_is_recorded_and_not_raised():
    async def boom():
        raise RuntimeError("down")

    task = asyncio.ensure_future(boom())
    trace = _trace()
    events = [e async for e in _await_deep_analysis(task, trace)]
    assert events  # statut affiché pendant l'attente
    assert trace.search_plan_validation["deep_analysis"]["status"] == "error"
