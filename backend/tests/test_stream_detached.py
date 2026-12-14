"""A client leaving the page must not cancel the answer (incident 13/12/2026)."""

import asyncio

import pytest
from starlette.responses import StreamingResponse

from app.observability.streams import run_detached


@pytest.mark.asyncio
async def test_answer_runs_to_the_end_when_the_client_leaves():
    finished = asyncio.Event()
    produced = []

    async def chat_stream():
        for i in range(5):
            await asyncio.sleep(0.05)
            produced.append(i)
            yield f"data: {i}\n\n"
        # Stands for: save the answer, count the question.
        await asyncio.sleep(0.05)
        finished.set()

    sent = []
    first_chunk = asyncio.Event()

    async def send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            sent.append(message["body"])
            first_chunk.set()

    async def receive():
        # The client leaves right after the first chunk (ASGI 2.3 path of Starlette).
        await first_chunk.wait()
        return {"type": "http.disconnect"}

    response = StreamingResponse(run_detached(chat_stream()), media_type="text/event-stream")
    scope = {"type": "http", "asgi": {"spec_version": "2.3"}}
    await asyncio.wait_for(response(scope, receive, send), timeout=5)

    assert finished.is_set(), "the answer must be completed and saved"
    assert produced == [0, 1, 2, 3, 4]
    assert len(sent) < 5, "frames after the disconnect are not sent"


@pytest.mark.asyncio
async def test_normal_stream_is_relayed_unchanged():
    async def chat_stream():
        for i in range(3):
            yield f"data: {i}\n\n"

    frames = [frame async for frame in run_detached(chat_stream())]
    assert frames == ["data: 0\n\n", "data: 1\n\n", "data: 2\n\n"]


@pytest.mark.asyncio
async def test_stream_error_does_not_escape_the_relay():
    async def chat_stream():
        yield "data: 0\n\n"
        raise RuntimeError("boom")

    frames = [frame async for frame in run_detached(chat_stream())]
    assert frames == ["data: 0\n\n"]
