"""Observe protocol outcomes without reading or modifying generated text."""

import asyncio
import json
import logging

import anyio

from app.observability.store import capture

logger = logging.getLogger(__name__)

_STREAM_END = object()


async def observe_stream(stream, request):
    terminal = False
    try:
        async for frame in stream:
            if frame.startswith("event: chat_error\n"):
                terminal = True
                # Read only the protocol error code, never generated content or messages.
                reason = None
                try:
                    data = json.loads(
                        "\n".join(
                            line[6:] for line in frame.splitlines() if line.startswith("data: ")
                        )
                    )
                    if isinstance(data, dict) and data.get("error") in (
                        "provider_quota_exhausted",
                        "provider_rate_limited",
                        "server_error",
                    ):
                        reason = data["error"]
                except (ValueError, TypeError):
                    pass
                capture("stream_error", reason=reason)
            elif frame.startswith("event: chat_warning\n"):
                capture("stream_warning")
            elif frame.startswith("event: chat_done\n"):
                terminal = True
            yield frame
        if not terminal and not await request.is_disconnected():
            capture("stream_incomplete")
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        capture("stream_exception", exception_type=type(exc).__name__)
        raise
    finally:
        await stream.aclose()


def run_detached(stream):
    """Run a chat stream in its own task, independent of the client connection.

    Leaving the page (navigation, closed tab, lost network) used to cancel the
    answer: research and generation were paid for, nothing was saved and the
    question was not counted. Now the stream always runs to its end, the answer
    is saved and counted, and the user finds it in the conversation on return.
    The request waits for that end (shielded from the disconnect cancellation)
    so the database session of the request stays open until the save.
    """
    queue: asyncio.Queue = asyncio.Queue()

    async def produce():
        try:
            async for frame in stream:
                queue.put_nowait(frame)
        finally:
            queue.put_nowait(_STREAM_END)

    task = asyncio.create_task(produce())

    async def relay():
        try:
            while True:
                frame = await queue.get()
                if frame is _STREAM_END:
                    break
                yield frame
        finally:
            if not task.done():
                logger.info("chat_stream_client_left_answer_continues")
            with anyio.CancelScope(shield=True):
                try:
                    await task
                except Exception:
                    logger.exception("chat_stream_detached_failed")

    return relay()
