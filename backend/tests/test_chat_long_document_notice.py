"""Message « document long » : seulement pour une pièce longue jointe à cette question."""

import uuid

from app.api.conversations import _long_document_attached
from app.schemas.conversation import ChatDocumentReference

DOC = uuid.uuid4()


def _ref(doc_id):
    return ChatDocumentReference(document_id=doc_id, extraction_id=uuid.uuid4())


def test_long_document_just_attached():
    docs = [{"document_id": str(DOC), "text_bytes": 20_000, "text": "x"}]
    assert _long_document_attached(docs, [_ref(DOC)])


def test_short_document_no_notice():
    docs = [{"document_id": str(DOC), "text_bytes": 3_000, "text": "x"}]
    assert not _long_document_attached(docs, [_ref(DOC)])


def test_document_from_earlier_question_no_notice():
    docs = [{"document_id": str(DOC), "text_bytes": 20_000, "text": "x"}]
    assert not _long_document_attached(docs, None)
    assert not _long_document_attached(docs, [])


def test_size_falls_back_to_text():
    docs = [{"document_id": str(DOC), "text": "é" * 5_000}]
    assert _long_document_attached(docs, [{"document_id": DOC}])
