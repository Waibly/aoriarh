"""Report by default; --apply re-indexes common documents holding oversized table chunks.

Origin (17/12/2026): tables were kept whole whatever their size; décret
n° 2026-832 held a single ~97 000-token passage that Voyage refused, failing the
whole search. The chunkers now cut large tables between rows (header repeated).
Run this only after the worker runs that code.

`scan` lists common documents with a table chunk above --min-tokens (cl100k).
`--apply` re-queues them by bounded batches and waits for each batch: ingestion
writes the new chunks before removing the old ones, so search keeps serving the
document meanwhile. A document that fails keeps its previous chunks and is
reported; the run stops after a failed batch. `check` re-scans the whole
collection for chunks above the indexing limit.
"""

import argparse
import asyncio
import json
import time

import tiktoken
from sqlalchemy import select

from app.core.database import async_session_factory, engine
from app.models.document import Document
from app.rag.config import MAX_INDEXED_CHUNK_TOKENS
from app.rag.qdrant_store import COLLECTION_NAME, get_qdrant_client
from app.rag.tasks import enqueue_ingestion

_ENC = tiktoken.get_encoding("cl100k_base")
# Below this length a chunk cannot exceed the smallest threshold used here.
_MIN_CHARS = 4000


def scan(min_tokens: int, *, tables_only: bool = True) -> dict[str, int]:
    """Largest chunk (tokens) per common document above ``min_tokens``."""
    client = get_qdrant_client()
    found: dict[str, int] = {}
    offset = None
    while True:
        points, offset = client.scroll(
            COLLECTION_NAME,
            limit=2000,
            offset=offset,
            with_payload=["text", "document_id", "organisation_id", "has_table"],
            with_vectors=False,
        )
        for point in points:
            payload = point.payload or {}
            text = payload.get("text") or ""
            if len(text) < _MIN_CHARS or payload.get("organisation_id") not in (None, "common"):
                continue
            if tables_only and not payload.get("has_table"):
                continue
            tokens = len(_ENC.encode(text, disallowed_special=()))
            if tokens > min_tokens:
                doc_id = payload["document_id"]
                found[doc_id] = max(found.get(doc_id, 0), tokens)
        if offset is None:
            return found


async def _documents(ids: list[str]) -> list[Document]:
    async with async_session_factory() as db:
        rows = await db.execute(
            select(Document).where(
                Document.id.in_(ids),
                Document.organisation_id.is_(None),
                Document.storage_path.isnot(None),
            )
        )
        return list(rows.scalars().all())


async def _requeue(doc_ids: list[str]) -> None:
    async with async_session_factory() as db:
        rows = await db.execute(select(Document).where(Document.id.in_(doc_ids)))
        docs = list(rows.scalars().all())
        for doc in docs:
            doc.indexation_status = "pending"
            doc.indexation_error = None
            doc.indexation_progress = None
        await db.commit()
        for doc in docs:
            await enqueue_ingestion(str(doc.id), expected_source=doc.storage_path)


async def _wait(doc_ids: list[str], timeout_s: int) -> dict[str, tuple[str, str | None]]:
    started = time.monotonic()
    while True:
        async with async_session_factory() as db:
            rows = await db.execute(
                select(Document.id, Document.indexation_status, Document.indexation_error).where(
                    Document.id.in_(doc_ids)
                )
            )
            states = {str(i): (s, e) for i, s, e in rows.all()}
        if all(s in ("indexed", "error") for s, _ in states.values()):
            return states
        if time.monotonic() - started > timeout_s:
            return states
        await asyncio.sleep(15)


async def apply(ids: list[str], batch: int, timeout_s: int) -> int:
    docs = await _documents(ids)
    # Small documents first: a systematic failure shows up before the big codes.
    docs.sort(key=lambda d: d.chunk_count or 0)
    failures = 0
    for start in range(0, len(docs), batch):
        part = [str(d.id) for d in docs[start : start + batch]]
        await _requeue(part)
        states = await _wait(part, timeout_s)
        for doc in docs[start : start + batch]:
            status, error = states.get(str(doc.id), ("missing", None))
            print(
                json.dumps(
                    {"name": doc.name[:90], "status": status, "error": error}, ensure_ascii=False
                ),
                flush=True,
            )
            failures += status != "indexed"
        if failures:
            print(f"Stopped after a failed batch ({failures} document(s) not indexed).")
            break
    await engine.dispose()
    return failures


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=["scan", "check"])
    parser.add_argument("--min-tokens", type=int, default=2000)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--batch", type=int, default=5)
    parser.add_argument("--timeout", type=int, default=3600, help="seconds per batch")
    args = parser.parse_args()
    if args.phase == "check":
        over = scan(MAX_INDEXED_CHUNK_TOKENS, tables_only=False)
        print(json.dumps({"limit": MAX_INDEXED_CHUNK_TOKENS, "documents_over": over}))
        raise SystemExit(1 if over else 0)
    found = scan(args.min_tokens)
    print(
        json.dumps(
            {
                "documents": len(found),
                "over_limit": sum(v > MAX_INDEXED_CHUNK_TOKENS for v in found.values()),
            }
        )
    )
    if args.apply:
        raise SystemExit(1 if asyncio.run(apply(sorted(found), args.batch, args.timeout)) else 0)


if __name__ == "__main__":
    main()
