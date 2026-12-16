"""Cited articles are checked against their official text; only clear mismatches count."""

import json
from types import SimpleNamespace

import pytest

from app.rag import citation_check
from app.rag.citation_check import (
    NOTICE_TITLE,
    _source_article,
    correction_notice,
    find_unsupported_citations,
)
from app.services.quality_review.deterministic import labour_code_sentences

L1232_6 = (
    "Article L1232-6\nLorsque l'employeur décide de licencier un salarié, il lui notifie sa "
    "décision par lettre recommandée avec avis de réception. Cette lettre ne peut être "
    "expédiée moins de deux jours ouvrables après la date prévue de l'entretien préalable."
    "\nArticle L1232-7\nLe salarié peut se faire assister."
)
REMA = "Envoyer la lettre au plus tard **un mois** après l'entretien (**art. L.1232-6**)."


class FakeLLM:
    """Answers each sentence from a table, and records what it was asked."""

    def __init__(self, verdicts):
        self.verdicts = verdicts
        self.calls = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        payload = json.loads(kwargs["messages"][1]["content"])
        self.calls.append(payload)
        verdict = self.verdicts(payload["phrase"])
        return SimpleNamespace(
            usage=None,
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(verdict)))],
        )


def _wrong(_):
    return {
        "verdict": "non_soutenue",
        "raison": "Le texte ne fixe aucun délai maximum.",
        "correction": "L1232-6 ne fixe pas de délai maximum ; la lettre ne peut partir "
        "moins de deux jours ouvrables après l'entretien.",
    }


def test_sentences_keep_every_citation_of_the_same_article():
    answer = "Voir l'art. L1232-6 pour la forme.\n" + REMA
    sentences = labour_code_sentences(answer)
    assert [refs for _, refs in sentences] == [["L1232-6"], ["L1232-6"]]


def test_article_text_is_cut_from_the_source_chunk():
    text = _source_article("L1232-6", [(L1232_6, ["L1232-6", "L1232-7"])])
    assert text.startswith("Article L1232-6")
    assert "assister" not in text


@pytest.mark.asyncio
async def test_rema_error_in_sources_is_reported():
    llm = FakeLLM(_wrong)
    items = await find_unsupported_citations(
        llm, REMA, [(L1232_6, ["L1232-6"])], index_lookup=None, cost_ctx={}
    )
    assert [i["articles"] for i in items] == [["L1232-6"]]
    assert "deux jours ouvrables" in llm.calls[0]["articles"]["L1232-6"]
    notice = correction_notice(items)
    assert NOTICE_TITLE in notice and "art. L1232-6" in notice


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["soutenue", "partielle"])
async def test_doubt_adds_nothing(verdict):
    llm = FakeLLM(lambda _: {"verdict": verdict, "raison": "", "correction": ""})
    items = await find_unsupported_citations(
        llm, REMA, [(L1232_6, ["L1232-6"])], index_lookup=None, cost_ctx={}
    )
    assert items == []


@pytest.mark.asyncio
async def test_unread_article_is_not_judged():
    llm = FakeLLM(_wrong)
    items = await find_unsupported_citations(
        llm, REMA, [], index_lookup=lambda ref: None, cost_ctx={}
    )
    assert items == [] and llm.calls == []


@pytest.mark.asyncio
async def test_off_source_article_is_read_from_the_index():
    llm = FakeLLM(_wrong)
    items = await find_unsupported_citations(
        llm, REMA, [], index_lookup=lambda ref: L1232_6, cost_ctx={}
    )
    assert len(items) == 1


@pytest.mark.asyncio
async def test_other_codes_are_not_checked():
    llm = FakeLLM(_wrong)
    answer = "Selon l'article L242-1 du code de la sécurité sociale, la cotisation est due."
    items = await find_unsupported_citations(
        llm, answer, [], index_lookup=lambda ref: "texte", cost_ctx={}
    )
    assert items == [] and llm.calls == []


@pytest.mark.asyncio
async def test_technical_error_or_slowness_adds_nothing():
    async def boom(**_):
        raise RuntimeError("down")

    llm = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=boom)))
    items = await find_unsupported_citations(
        llm, REMA, [(L1232_6, ["L1232-6"])], index_lookup=None, cost_ctx={}
    )
    assert items == []

    import asyncio

    async def slow(**_):
        await asyncio.sleep(5)

    llm = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=slow)))
    items = await find_unsupported_citations(
        llm, REMA, [(L1232_6, ["L1232-6"])], index_lookup=None, cost_ctx={}, timeout=0.05
    )
    assert items == []


def test_switch_follows_settings(monkeypatch):
    monkeypatch.setattr(citation_check.settings, "rag_citation_check_enabled", False)
    assert citation_check.enabled() is False
