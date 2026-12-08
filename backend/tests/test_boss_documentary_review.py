import json
import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.services.boss_service import BossService, BossSyncResult

NOTE_HTML = (
    "<nav><ul><li>Aller au contenu</li><li>Bulletin de paie</li></ul></nav>"
    '<main id="contenu"><article class="bloc_actu">'
    "<h1>Montant net social : nouvelles règles</h1>"
    "<p>Applicable à compter du 1er janvier 2027.</p></article></main>"
    "<footer>Plan du site</footer>"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [True, False])
async def test_changed_or_new_page_is_indexed_with_its_version_notes(existing, monkeypatch):
    from app.services import boss_service as boss_module

    enqueue = AsyncMock()
    monkeypatch.setattr(boss_module, "enqueue_ingestion", enqueue)
    doc = SimpleNamespace(
        id=uuid.uuid4(),
        file_hash="old",
        source_url="old",
        source_updated_date=None,
        storage_path="common/boss/bulletin-de-paie/montant-net-social.md",
    )
    added = []
    db = SimpleNamespace(
        execute=AsyncMock(
            return_value=Mock(scalar_one_or_none=Mock(return_value=doc if existing else None))
        ),
        commit=AsyncMock(),
        refresh=AsyncMock(),
        add=Mock(side_effect=added.append),
    )
    storage = Mock()
    result = BossSyncResult()
    notes = [{"url": "https://boss.gouv.fr/notice", "source_html": NOTE_HTML}]
    await BossService()._upsert_document(
        db,
        storage,
        uuid.uuid4(),
        "/portail/accueil/bulletin-de-paie/montant-net-social.html",
        "Paie",
        "<h1>MNS</h1>Mis à jour le 02/10/2026",
        "New source body",
        result,
        version_notes=notes,
    )
    indexed = doc if existing else added[0]
    assert indexed.indexation_status == "pending"
    assert indexed.source_updated_date == date(2026, 10, 2)
    assert indexed.source_url.endswith("montant-net-social.html")
    assert (result.docs_updated, result.docs_created) == ((1, 0) if existing else (0, 1))
    enqueue.assert_awaited_once_with(str(indexed.id), expected_source=indexed.storage_path)

    writes = {call.args[0]: call.args[1] for call in storage.put_file_bytes.call_args_list}
    text = writes[indexed.storage_path].decode()
    # The page body and the BOSS note stating when the change applies.
    assert "New source body" in text
    assert "Notes de version publiées par le BOSS" in text
    assert "Applicable à compter du 1er janvier 2027" in text
    # Only the note block, not the BOSS menus around it.
    assert "Aller au contenu" not in text and "Plan du site" not in text
    archives = [key for key in writes if key.startswith("common/boss_review/")]
    assert len(archives) == 2
    for key in archives:
        payload = json.loads(writes[key])
        assert payload["version_notes"] == notes
        assert payload["automatic_ingestion"] is True


@pytest.mark.asyncio
async def test_unchanged_body_only_refreshes_metadata():
    import hashlib

    service = BossService()
    path = "/portail/accueil/controle.html"
    sha = hashlib.sha256(
        service._format_markdown("Test", "Contrôle", path, "body").encode()
    ).hexdigest()
    doc = SimpleNamespace(file_hash=sha)
    db = SimpleNamespace(
        execute=AsyncMock(return_value=Mock(scalar_one_or_none=Mock(return_value=doc))),
        commit=AsyncMock(),
    )
    storage = Mock()
    result = BossSyncResult()
    await service._upsert_document(
        db,
        storage,
        uuid.uuid4(),
        path,
        "Contrôle",
        "<h1>Test</h1>Mis à jour au 02/10/2026",
        "body",
        result,
    )
    assert result.docs_unchanged == 1
    assert doc.file_hash == sha
    storage.put_file_bytes.assert_not_called()
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_version_notes_keep_official_linked_source():
    service = BossService()
    service._fetch = AsyncMock(return_value="Original future publication")
    html = (
        '<div class="bloc_notes_version"><a href="/portail/accueil/actuali'
        'tes-boss-et-rescrits/test.html">Note</a><a href="https://evil.exa'
        'mple/portail/accueil/actualites-boss-et-rescrits/test.html">Exter'
        "nal</a></div>"
    )
    notes = await service._fetch_version_notes(Mock(), html)
    assert len(notes) == 1
    assert notes[0]["source_html"] == "Original future publication"
    service._fetch.assert_awaited_once()


@pytest.mark.asyncio
async def test_broken_version_note_link_does_not_block_page():
    """Doubled segment (BOSS, Dec. 2026) is retried; a dead note is left out."""
    base = "/portail/accueil/actualites-boss-et-rescrits"
    good = f"{base}/actualites-boss/2026/decembre/maj.html"

    async def fake_fetch(_client, path):
        if path == good:
            return "Note du 1er décembre"
        raise httpx.HTTPStatusError("404", request=Mock(), response=Mock())

    service = BossService()
    service._fetch = AsyncMock(side_effect=fake_fetch)
    html = (
        f'<div class="bloc_notes_version"><a href="{base}/actualites-boss/'
        f'actualites-boss/2026/decembre/maj.html">Doublé</a>'
        f'<a href="{base}/disparue.html">Morte</a></div>'
    )
    notes = await service._fetch_version_notes(Mock(), html)
    assert notes == [{"url": "https://boss.gouv.fr" + good, "source_html": "Note du 1er décembre"}]


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Mis à jour le 02/10/2026", date(2026, 10, 2)),
        ("À jour au 01/10/2026", date(2026, 10, 1)),
        ("Mis à jour le 32/10/2026", None),
    ],
)
def test_source_dates(text, expected):
    assert BossService._parse_a_jour_date(text) == expected
