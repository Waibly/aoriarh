"""Oversized Markdown tables are cut between rows, header repeated, nothing lost.

Origin: décret n° 2026-832 (17/12/2026), whose RNCP table was a single passage
of ~97 000 tokens; Voyage refused it and the whole search failed.
"""

from __future__ import annotations

import collections
import re

import tiktoken

from app.rag.article_chunker import ArticleChunker
from app.rag.chunker import (
    TABLE_ROW_MAX_TOKENS,
    LegalChunker,
    split_markdown_table_block,
)
from app.rag.config import MAX_INDEXED_CHUNK_TOKENS

_ENC = tiktoken.get_encoding("cl100k_base")
_ROW = re.compile(r"^\s*\|")
_SEP = re.compile(r"^\s*\|(?:\s*:?-+:?\s*\|)+\s*$")
HEADER = "| Code RNCP | Libellé de la formation | Valeur de carence 2026 |\n| --- | --- | --- |"


def _tokens(text: str) -> int:
    return len(_ENC.encode(text, disallowed_special=()))


def _rows(text: str) -> collections.Counter:
    """Table rows that are not a header (a header is followed by a separator)."""
    lines = [line.strip() for line in text.split("\n")]
    found: collections.Counter = collections.Counter()
    for i, line in enumerate(lines):
        if not _ROW.match(line) or _SEP.match(line):
            continue
        if i + 1 < len(lines) and _SEP.match(lines[i + 1]):
            continue
        found[line] += 1
    return found


def _table(n_rows: int) -> str:
    rows = [
        f"| RNCP{34000 + i} | Responsable de productions légumières et florales n° {i} | {i} € |"
        for i in range(n_rows)
    ]
    return HEADER + "\n" + "\n".join(rows)


class TestSplitMarkdownTableBlock:
    def test_small_table_is_unchanged(self):
        table = _table(5)
        assert split_markdown_table_block(table, _ENC, 450) == [table]

    def test_large_table_cut_between_rows_with_header_everywhere(self):
        table = _table(2000)
        pieces = split_markdown_table_block(table, _ENC, 450)
        assert len(pieces) > 10
        for piece in pieces:
            assert piece.startswith(HEADER + "\n")
            assert _tokens(piece) <= 450
        merged: collections.Counter = collections.Counter()
        for piece in pieces:
            merged += _rows(piece)
        assert merged == _rows(table)
        # Rows keep their order.
        ordered = [line for piece in pieces for line in piece.split("\n")[2:]]
        assert ordered == table.split("\n")[2:]

    def test_text_around_table_is_kept_in_order(self):
        block = "Le tableau suivant fixe les valeurs :\n" + _table(800) + "\nFin de l'annexe."
        pieces = split_markdown_table_block(block, _ENC, 450)
        assert pieces[0].startswith("Le tableau suivant fixe les valeurs :")
        assert pieces[-1].endswith("Fin de l'annexe.")
        assert all(_tokens(p) <= 450 for p in pieces)
        merged: collections.Counter = collections.Counter()
        for piece in pieces:
            merged += _rows(piece)
        assert merged == _rows(block)

    def test_long_row_stays_whole_with_header(self):
        long_cell = " ".join(f"commune{i:04d}" for i in range(400))
        long_row = f"| CPTN de la Somme | {long_cell} |"
        table = HEADER + "\n| A | B | C |\n" + long_row + "\n| D | E | F |"
        pieces = split_markdown_table_block(table, _ENC, 450, TABLE_ROW_MAX_TOKENS)
        assert HEADER + "\n" + long_row in pieces
        assert all(p.startswith(HEADER) for p in pieces)

    def test_row_beyond_row_max_is_cut_with_header_on_each_part(self):
        huge_cell = " ".join(f"comité{i:05d}" for i in range(6000))
        table = HEADER + f"\n| Bureau 3 | {huge_cell} | 1 |"
        pieces = split_markdown_table_block(table, _ENC, 450, 1000)
        assert len(pieces) > 1
        assert all(p.startswith(HEADER + "\n") for p in pieces)
        assert all(_tokens(p) <= 1000 for p in pieces)
        words = [w for p in pieces for w in re.findall(r"comité\d{5}", p)]
        assert words == [f"comité{i:05d}" for i in range(6000)]

    def test_headerless_pipe_rows_never_cut_inside_a_row(self):
        rows = [f"| Département {i} | " + "Commune, " * 30 + "|" for i in range(300)]
        block = "La liste est arrêtée ainsi :\n" + "\n".join(rows) + "\n" + _table(50)
        pieces = split_markdown_table_block(block, _ENC, 450)
        out_lines = [line for p in pieces for line in p.split("\n")]
        for row in rows:
            assert out_lines.count(row) == 1

    def test_blank_pipe_rows_are_not_separators(self):
        table = _table(3) + "\n| | | |\n| X | Y | Z |"
        pieces = split_markdown_table_block(table, _ENC, 30)
        assert any("| X | Y | Z |" in p for p in pieces)
        assert sum(p.count("| X | Y | Z |") for p in pieces) == 1


class TestChunkersSplitOversizedTables:
    def test_article_chunker_keeps_article_context_and_header(self):
        text = (
            "## Annexe\n\n### Article 4\n\nLes niveaux de prise en charge sont fixés ainsi :\n\n"
            + _table(3000)
            + "\n"
        )
        chunks = ArticleChunker().chunk_with_meta(text)
        assert len(chunks) > 10
        assert max(_tokens(c.text) for c in chunks) <= MAX_INDEXED_CHUNK_TOKENS
        for chunk in chunks[1:]:
            assert "### Article 4 (suite)" in chunk.text
            assert HEADER in chunk.text
            assert chunk.article_nums == ["4"]
        merged: collections.Counter = collections.Counter()
        for chunk in chunks:
            merged += _rows(chunk.text)
        assert merged == _rows(text)

    def test_legal_chunker_splits_oversized_table(self):
        text = "Préambule du texte.\n\n" + _table(3000)
        chunks = LegalChunker().chunk(text)
        assert max(_tokens(c) for c in chunks) <= 1024
        merged: collections.Counter = collections.Counter()
        for chunk in chunks:
            merged += _rows(chunk)
        assert merged == _rows(text)


class TestIngestionRefusesOversizedPassages:
    async def test_oversized_passage_puts_document_in_error_without_embedding(self):
        import uuid
        from types import SimpleNamespace
        from unittest.mock import Mock

        from app.models.document import Document
        from app.rag.article_chunker import ChunkWithMeta
        from app.rag.ingestion import IngestionPipeline
        from tests.conftest import test_session_factory

        text = "### Article 1\n\nTexte du décret."
        doc = Document(
            organisation_id=None,
            name="Décret de test",
            source_type="decret",
            norme_niveau=4,
            norme_poids=0.9,
            storage_path=f"common/{uuid.uuid4()}_decret.txt",
            file_format="txt",
            file_hash=uuid.uuid4().hex,
        )
        storage = Mock()
        storage.get_file_bytes.return_value = text.encode()
        qdrant = Mock()
        qdrant.scroll.return_value = ([], None)

        async def embeddings(*args, **kwargs):
            raise AssertionError("An oversized passage must not be embedded")

        oversized = " ".join(f"mot{i}" for i in range(MAX_INDEXED_CHUNK_TOKENS + 10))
        async with test_session_factory() as session:
            session.add(doc)
            await session.commit()
            pipeline = IngestionPipeline(
                storage=storage, qdrant_client=qdrant, embedding_provider=embeddings
            )
            pipeline.article_chunker = SimpleNamespace(
                chunk_with_meta=lambda _text: [ChunkWithMeta(text=oversized)]
            )
            await pipeline.ingest(doc.id, session, expected_source=doc.storage_path)
            await session.refresh(doc)
            assert doc.indexation_status == "error"
            assert "trop long" in doc.indexation_error
            qdrant.upsert.assert_not_called()
            qdrant.delete.assert_not_called()
