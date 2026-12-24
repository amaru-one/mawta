"""The director chat's HTTP routes, under /api/v1/chat. Every route but /health needs a director's
session (the same cookie as the rest of the app); the chat's own work runs in Database.chat_tx,
as mawta_chat.

Asking streams Server-Sent Events in protocol v1 (chat/protocol.py). The answer is built and
saved by its own task, independently of the connection: if the director closes the browser
mid-stream, the task still finishes and saves, and reopening the chat shows the whole answer.
"""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

from sse_starlette import EventSourceResponse
from starlette.requests import Request
from starlette.responses import Response

from chat import repo
from chat.graph import question_config, question_input, thread_key
from chat.prompt import SchoolContext, build_system_prompt
from chat.protocol import event, to_sse
from chat.service import ChatService, daily_limit
from chat.status import question_status
from chat.tools.blocks import present_blocks
from db import Database, RequestCtx
from errors import AppError
from web import api_of, ctx_of, no_content, path_uuid, read_json, write_json

log = logging.getLogger("mawta.chat")

TITLE_MAX = 200
QUESTION_MAX = 4000


def chat_of(request: Request) -> ChatService:
    return request.app.state.chat


def _director(request: Request) -> tuple[Database, RequestCtx, UUID]:
    ctx = ctx_of(request)
    assert ctx.actor_id is not None
    return api_of(request).db, ctx, ctx.actor_id


def _not_found() -> AppError:
    return AppError(404, "thread_not_found", "no encontramos ese chat")


def _message_not_found() -> AppError:
    return AppError(404, "message_not_found", "no encontramos esa respuesta")


def _block_not_found() -> AppError:
    return AppError(404, "block_not_found", "no encontramos ese detalle")


def _feedback_payload(body: dict[str, Any]) -> tuple[int, str | None, str | None]:
    rating = body.get("rating")
    if isinstance(rating, bool) or rating not in (-1, 1):
        raise AppError(422, "validation_error", "rating debe ser 1 o -1")
    raw_reason = body.get("reason")
    reason: str | None = None
    if raw_reason is not None and raw_reason != "":
        if not isinstance(raw_reason, str) or raw_reason not in repo.FEEDBACK_REASONS:
            raise AppError(422, "validation_error", "reason no es válido")
        reason = raw_reason
    raw_comment = body.get("comment")
    comment: str | None = None
    if raw_comment is not None:
        if not isinstance(raw_comment, str):
            raise AppError(422, "validation_error", "comment debe ser texto")
        cleaned = raw_comment.strip()
        if len(cleaned) > repo.FEEDBACK_COMMENT_MAX:
            raise AppError(
                422,
                "validation_error",
                f"comment debe tener como máximo {repo.FEEDBACK_COMMENT_MAX} caracteres",
            )
        comment = cleaned or None
    return rating, reason, comment


def _score_comment(reason: str | None, comment: str | None) -> str | None:
    if reason and comment:
        return f"[{reason}] {comment}"
    return f"[{reason}]" if reason else comment


def _text(body: dict[str, Any], name: str, max_len: int) -> str:
    """A required text field between 1 and max_len characters."""
    value = body.get(name)
    if not isinstance(value, str) or not 1 <= len(value) <= max_len:
        raise AppError(
            422, "validation_error", f"{name} debe ser un texto de 1 a {max_len} caracteres"
        )
    return value


async def handle_health(_request: Request) -> Response:
    return write_json({"status": "ok"})


async def handle_list_threads(request: Request) -> Response:
    db, ctx, user = _director(request)
    async with db.chat_tx(ctx) as conn:
        threads = await repo.list_threads(conn, user)
    # Whether each chat has an answer in flight, so a reloaded page waits for it instead of
    # asking again.
    chat = chat_of(request)
    for thread in threads:
        thread["answering"] = chat.is_answering(thread_key(user, thread["id"]))
    return write_json(threads)


async def handle_create_thread(request: Request) -> Response:
    db, ctx, user = _director(request)
    async with db.chat_tx(ctx) as conn:
        return write_json(await repo.create_thread(conn, user), 201)


async def handle_rename_thread(request: Request) -> Response:
    db, ctx, user = _director(request)
    thread_id = path_uuid(request, "threadID")
    title = _text(await read_json(request), "title", TITLE_MAX).strip()
    async with db.chat_tx(ctx) as conn:
        thread = await repo.rename_thread(conn, user, thread_id, title)
    if thread is None:
        raise _not_found()
    return write_json(thread)


async def handle_delete_thread(request: Request) -> Response:
    db, ctx, user = _director(request)
    thread_id = path_uuid(request, "threadID")
    async with db.chat_tx(ctx) as conn:
        deleted = await repo.delete_thread(conn, user, thread_id)
    if not deleted:
        raise _not_found()
    chat = chat_of(request)
    if chat.saver is not None:
        await chat.saver.adelete_thread(thread_key(user, thread_id))
    return no_content()


async def handle_list_messages(request: Request) -> Response:
    db, ctx, user = _director(request)
    thread_id = path_uuid(request, "threadID")
    async with db.chat_tx(ctx) as conn:
        if await repo.get_thread(conn, user, thread_id) is None:
            raise _not_found()
        return write_json(await repo.list_messages(conn, user, thread_id))


async def handle_get_message_block(request: Request) -> Response:
    db, ctx, user = _director(request)
    thread_id = path_uuid(request, "threadID")
    message_id = path_uuid(request, "messageID")
    raw_index = request.path_params.get("blockIndex", "")
    try:
        block_index = int(raw_index)
    except ValueError:
        raise _block_not_found() from None
    async with db.chat_tx(ctx) as conn:
        item = await repo.get_message_block(conn, user, thread_id, message_id, block_index)
    if item is None:
        raise _block_not_found()
    return write_json(item)


async def handle_put_feedback(request: Request) -> Response:
    db, ctx, user = _director(request)
    message_id = path_uuid(request, "messageID")
    rating, reason, comment = _feedback_payload(await read_json(request))
    async with db.chat_tx(ctx) as conn:
        message = await repo.get_mawta_message(conn, user, message_id)
        if message is None:
            raise _message_not_found()
        saved = await repo.upsert_feedback(conn, user, message_id, rating, reason, comment)
    trace_id = message.get("trace_id")
    if isinstance(trace_id, str) and trace_id:
        chat_of(request).tracer.score(
            trace_id,
            name="director_feedback",
            value=1.0 if rating == 1 else 0.0,
            comment=_score_comment(reason, comment),
        )
    return write_json(saved)


async def handle_delete_feedback(request: Request) -> Response:
    db, ctx, user = _director(request)
    message_id = path_uuid(request, "messageID")
    async with db.chat_tx(ctx) as conn:
        if await repo.get_mawta_message(conn, user, message_id) is None:
            raise _message_not_found()
        await repo.delete_feedback(conn, user, message_id)
    return no_content()


async def handle_ask(request: Request) -> Response:
    db, ctx, user = _director(request)
    thread_id = path_uuid(request, "threadID")
    question = _text(await read_json(request), "texto", QUESTION_MAX).strip()
    if not question:
        raise AppError(422, "empty_question", "escribe una pregunta")
    chat = chat_of(request)
    # Before the question is saved: a 409 leaves no director message and no row in the bank.
    key = thread_key(user, thread_id)
    chat.take_slot(key)
    try:
        async with db.chat_tx(ctx) as conn:
            if await repo.get_thread(conn, user, thread_id) is None:
                raise _not_found()
            limit = chat.settings.chat_max_questions_per_day
            if limit and (asked := await repo.questions_today(conn, user)) >= limit:
                raise daily_limit(asked)
            question_id = await repo.add_director_message(conn, user, thread_id, question)
            school = await repo.school_context(conn)
    except BaseException:
        chat.release_slot(key)
        raise
    events = start_answer(chat, db, ctx, thread_id, question_id, question, school)
    return EventSourceResponse(_watch(events))


# The events of one answer, as they are produced; None closes the stream.
Events = asyncio.Queue[dict[str, str] | None]


def start_answer(
    chat: ChatService,
    db: Database,
    ctx: RequestCtx,
    thread_id: UUID,
    question_id: UUID,
    question: str,
    school: str | SchoolContext,
) -> Events:
    """Answer in a task of its own, holding the slot (and the chat) the caller took until the
    answer is saved. The task outlives the request: a cut stream loses nothing."""
    events: Events = asyncio.Queue()
    task = asyncio.create_task(
        _answer(chat, db, ctx, thread_id, question_id, question, school, events),
        name=f"chat-answer:{thread_id}",
    )
    chat.track(task)
    return events


async def _watch(events: Events) -> AsyncIterator[dict[str, str]]:
    """Relay the answer's events to the SSE stream. When the client disconnects, sse_starlette
    stops iterating here; the answering task does not notice and carries on."""
    while (evt := await events.get()) is not None:
        yield evt


async def _answer(
    chat: ChatService,
    db: Database,
    ctx: RequestCtx,
    thread_id: UUID,
    question_id: UUID,
    question: str,
    school: str | SchoolContext,
    events: Events,
) -> None:
    """Build one answer, save it with the question's row in the bank, and report each step to
    `events`. Releases the answering slot when it ends, however it ends. The whole answer is one
    trace; the graph's model calls and tools nest under it."""
    assert ctx.actor_id is not None
    try:
        started = time.monotonic()
        text_blocks: list[dict[str, Any]] = []
        pending_blocks: list[dict[str, Any]] = []
        suggestion: dict[str, Any] | None = None
        error_blocks: list[dict[str, Any]] = []
        text: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        usage_model: str | None = None
        input_tokens = output_tokens = 0
        stop_reason = "ok"

        def flush_text() -> None:
            if "".join(text).strip():
                text_blocks.append({"tipo": "texto", "md": "".join(text)})
            text.clear()

        await events.put(to_sse(event("estado", texto="Pensando…")))
        key = thread_key(ctx.actor_id, thread_id)
        trace_id: str | None = None
        # The trace records the base prompt; the graph builds the one each model call gets.
        with chat.tracer.question(
            thread_key=key,
            user_id=str(ctx.actor_id),
            question=question,
            system=build_system_prompt(school),
        ) as trace:
            trace_id = trace.trace_id
            config = question_config(
                key=key, school=school, db=db, ctx=ctx, trace=trace, deps=chat.tool_deps()
            )
            try:
                async for chunk in chat.graph.astream(
                    question_input(question), config, stream_mode="custom"
                ):
                    kind = chunk["kind"]
                    if kind == "text":
                        text.append(chunk["delta"])
                        await events.put(to_sse(event("texto", delta=chunk["delta"])))
                    elif kind == "status":
                        await events.put(to_sse(event("estado", texto=chunk["texto"])))
                    elif kind == "block":
                        # Hold data blocks until the answer text finishes so they always appear
                        # below the explanation (and oversized blocks can carry message_id).
                        # Deduplicate identical blocks when the model repeats the same tool call.
                        if chunk["block"] not in pending_blocks:
                            pending_blocks.append(chunk["block"])
                    elif kind == "visual_suggestions":
                        suggestion = chunk["block"]
                    elif kind == "tool_call":
                        tool_calls.append({k: v for k, v in chunk.items() if k != "kind"})
                    elif kind == "usage":
                        usage_model = chunk["model"]
                        input_tokens += chunk["input_tokens"]
                        output_tokens += chunk["output_tokens"]
                    elif kind == "error":
                        flush_text()
                        failure = {
                            "tipo": "error",
                            "codigo": chunk["codigo"],
                            "mensaje": chunk["mensaje"],
                        }
                        error_blocks.append(failure)
                        stop_reason = f"error:{chunk['codigo']}"
                        await events.put(
                            to_sse(event("error", codigo=chunk["codigo"], mensaje=chunk["mensaje"]))
                        )
                    # Any other kind (the router's "route", the verifier's "verification")
                    # is for the trace and the evaluation: protocol v1 does not carry it.
            except Exception:
                log.exception("answering thread %s failed", thread_id)
                flush_text()
                failure = {
                    "tipo": "error",
                    "codigo": "respuesta_fallida",
                    "mensaje": "No pudimos responder ahora. Inténtalo de nuevo en unos segundos.",
                }
                error_blocks.append(failure)
                stop_reason = "error:respuesta_fallida"
                await events.put(
                    to_sse(event("error", codigo=failure["codigo"], mensaje=failure["mensaje"]))
                )
            flush_text()
            # A failed answer offers nothing but «Reintentar».
            suggestions = [suggestion] if suggestion is not None and not error_blocks else []
            stored_blocks = [*text_blocks, *pending_blocks, *suggestions, *error_blocks]
            latency_ms = int((time.monotonic() - started) * 1000)
            trace.finish(
                answer="\n\n".join(b["md"] for b in text_blocks),
                blocks=stored_blocks,
                latency_ms=latency_ms,
                stop_reason=stop_reason,
            )

        async with db.chat_tx(ctx) as conn:
            earlier = await repo.earlier_tool_calls(conn, ctx.actor_id, thread_id)
            message_id = await repo.add_mawta_message(
                conn,
                ctx.actor_id,
                thread_id,
                stored_blocks,
                json.loads(json.dumps(tool_calls, default=str)),
                usage_model,
                input_tokens,
                output_tokens,
                latency_ms,
                trace_id=trace_id,
            )
            status, tool_name = question_status(
                tool_calls, failed=stop_reason != "ok", earlier=earlier
            )
            await repo.add_question(conn, question_id, question, status, tool_name)
        for shown in present_blocks(stored_blocks, message_id):
            if shown["tipo"] in ("texto", "error"):
                continue
            await events.put(
                to_sse(
                    event(
                        shown["tipo"],
                        **{k: v for k, v in shown.items() if k != "tipo"},
                    )
                )
            )
        await events.put(to_sse(event("fin", message_id=str(message_id))))
    except Exception:
        # Saving failed: the stream ends without `fin`; the question is kept, the UI offers retry.
        log.exception("saving the answer of thread %s failed", thread_id)
    finally:
        chat.release_slot(thread_key(ctx.actor_id, thread_id))
        await events.put(None)
