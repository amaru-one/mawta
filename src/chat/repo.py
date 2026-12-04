"""Queries on the chat schema. Every function takes a connection opened by Database.chat_tx and
the director acting.

Each director's chats are private twice over: every query filters by the director's user_id, and
row-level security (owner_only, on app.actor_id) refuses any other row even if a query forgot to.
"""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import Date, case, cast, delete, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from chat.prompt import SchoolContext
from chat.suggestions import suggest_follow_ups
from chat.tools.blocks import present_blocks
from db import fetch_one, scalar
from mawta_schema import api_views as v
from mawta_schema.tables import ChatMessage, ChatMessageFeedback, ChatQuestionBank, ChatThread

DEFAULT_TIMEZONE = "America/Lima"

DEFAULT_TITLE = "Nuevo chat"
TITLE_MAX = 60
FEEDBACK_REASONS = (
    "dato_incorrecto",
    "falto_contexto",
    "grafico_innecesario",
    "sin_sugerencia",
    "otro",
)
FEEDBACK_COMMENT_MAX = 500

T, M, F = ChatThread, ChatMessage, ChatMessageFeedback
_THREAD = (T.id, T.title, T.created_at, T.updated_at)


def _mine(user_id: UUID, thread_id: UUID | None = None) -> list[Any]:
    where = [T.user_id == user_id, T.deleted_at.is_(None)]
    if thread_id is not None:
        where.append(T.id == thread_id)
    return where


async def list_threads(conn: AsyncConnection, user_id: UUID) -> list[dict[str, Any]]:
    rows = await conn.execute(select(*_THREAD).where(*_mine(user_id)).order_by(T.updated_at.desc()))
    return [dict(r) for r in rows.mappings()]


async def create_thread(conn: AsyncConnection, user_id: UUID) -> dict[str, Any]:
    row = await fetch_one(conn, insert(T).values(user_id=user_id).returning(*_THREAD))
    assert row is not None
    return dict(row)


async def get_thread(
    conn: AsyncConnection, user_id: UUID, thread_id: UUID
) -> dict[str, Any] | None:
    row = await fetch_one(conn, select(*_THREAD).where(*_mine(user_id, thread_id)))
    return dict(row) if row else None


async def rename_thread(
    conn: AsyncConnection, user_id: UUID, thread_id: UUID, title: str
) -> dict[str, Any] | None:
    row = await fetch_one(
        conn,
        update(T).where(*_mine(user_id, thread_id)).values(title=title).returning(*_THREAD),
    )
    return dict(row) if row else None


async def delete_thread(conn: AsyncConnection, user_id: UUID, thread_id: UUID) -> bool:
    result = await conn.execute(
        update(T).where(*_mine(user_id, thread_id)).values(deleted_at=func.now())
    )
    return result.rowcount == 1


async def list_messages(
    conn: AsyncConnection, user_id: UUID, thread_id: UUID
) -> list[dict[str, Any]]:
    rows = await conn.execute(
        select(
            M.id,
            M.author,
            M.protocol_version,
            M.blocks,
            M.tool_calls,
            M.created_at,
            F.rating.label("fb_rating"),
            F.reason.label("fb_reason"),
            F.comment.label("fb_comment"),
        )
        .outerjoin(F, F.message_id == M.id)
        .where(M.thread_id == thread_id, M.user_id == user_id)
        .order_by(M.created_at, M.id)
    )
    out: list[dict[str, Any]] = []
    for r in rows.mappings():
        raw_blocks = r["blocks"] if isinstance(r["blocks"], list) else []
        shown_blocks = present_blocks(raw_blocks, r["id"]) if r["author"] == "mawta" else raw_blocks
        msg: dict[str, Any] = {
            "id": r["id"],
            "author": r["author"],
            "protocol_version": r["protocol_version"],
            "blocks": shown_blocks,
            "created_at": r["created_at"],
        }
        if r["author"] == "mawta":
            msg["feedback"] = (
                {
                    "rating": r["fb_rating"],
                    "reason": r["fb_reason"],
                    "comment": r["fb_comment"],
                }
                if r["fb_rating"] is not None
                else None
            )
            msg["sugerencias"] = suggest_follow_ups(
                r["tool_calls"] if isinstance(r["tool_calls"], list) else [],
                r["blocks"] if isinstance(r["blocks"], list) else [],
            )
        out.append(msg)
    return out


async def get_message_block(
    conn: AsyncConnection,
    user_id: UUID,
    thread_id: UUID,
    message_id: UUID,
    block_index: int,
) -> dict[str, Any] | None:
    """One stored data block from a Mawta answer owned by the director, for the dedicated view."""
    if block_index < 0:
        return None
    row = await fetch_one(
        conn,
        select(M.id, M.thread_id, M.blocks, M.created_at, T.title.label("thread_title"))
        .join(T, T.id == M.thread_id)
        .where(
            M.id == message_id,
            M.thread_id == thread_id,
            M.user_id == user_id,
            M.author == "mawta",
            T.user_id == user_id,
            T.deleted_at.is_(None),
        ),
    )
    if row is None:
        return None
    stored = row["blocks"]
    if not isinstance(stored, list) or block_index >= len(stored):
        return None
    block = stored[block_index]
    if not isinstance(block, dict) or block.get("tipo") in ("texto", "error", "enlace_bloque"):
        return None
    return {
        "thread_id": row["thread_id"],
        "thread_title": row["thread_title"],
        "message_id": row["id"],
        "block_index": block_index,
        "created_at": row["created_at"],
        "block": block,
    }


async def get_mawta_message(
    conn: AsyncConnection, user_id: UUID, message_id: UUID
) -> dict[str, Any] | None:
    """One non-deleted Mawta answer owned by the director, with its trace_id."""
    row = await fetch_one(
        conn,
        select(M.id, M.thread_id, M.trace_id)
        .join(T, T.id == M.thread_id)
        .where(
            M.id == message_id,
            M.user_id == user_id,
            M.author == "mawta",
            T.user_id == user_id,
            T.deleted_at.is_(None),
        ),
    )
    return dict(row) if row else None


async def upsert_feedback(
    conn: AsyncConnection,
    user_id: UUID,
    message_id: UUID,
    rating: int,
    reason: str | None,
    comment: str | None,
) -> dict[str, Any]:
    stmt = (
        pg_insert(F)
        .values(
            message_id=message_id,
            user_id=user_id,
            rating=rating,
            reason=reason,
            comment=comment,
        )
        .on_conflict_do_update(
            index_elements=[F.message_id],
            set_={"rating": rating, "reason": reason, "comment": comment},
        )
        .returning(F.message_id, F.rating, F.reason, F.comment, F.updated_at)
    )
    row = await fetch_one(conn, stmt)
    assert row is not None
    return dict(row)


async def delete_feedback(conn: AsyncConnection, user_id: UUID, message_id: UUID) -> bool:
    result = await conn.execute(delete(F).where(F.message_id == message_id, F.user_id == user_id))
    return result.rowcount == 1


async def earlier_tool_calls(
    conn: AsyncConnection, user_id: UUID, thread_id: UUID
) -> list[dict[str, Any]]:
    """The tool calls of the thread's saved answers, oldest first: what a follow-up question can
    rest on (chat.status)."""
    rows = await conn.execute(
        select(M.tool_calls)
        .where(M.thread_id == thread_id, M.user_id == user_id, M.author == "mawta")
        .order_by(M.created_at, M.id)
    )
    return [call for (calls,) in rows if isinstance(calls, list) for call in calls]


async def questions_today(conn: AsyncConnection, user_id: UUID) -> int:
    """How many questions the director asked today, by the school's calendar day (its IANA
    timezone, as repo.home.school_today defines it)."""
    tz = select(v.school.c.timezone).scalar_subquery()
    today = cast(func.timezone(tz, func.now()), Date)
    count = await scalar(
        conn,
        select(func.count()).where(
            M.user_id == user_id,
            M.author == "director",
            cast(func.timezone(tz, M.created_at), Date) == today,
        ),
    )
    return int(count or 0)


async def add_director_message(
    conn: AsyncConnection, user_id: UUID, thread_id: UUID, text: str
) -> UUID:
    message_id = await scalar(
        conn,
        insert(M)
        .values(
            thread_id=thread_id,
            user_id=user_id,
            author="director",
            blocks=[{"tipo": "texto", "md": text}],
        )
        .returning(M.id),
    )
    # The first question names the chat, unless the director already did.
    title = text if len(text) <= TITLE_MAX else text[: TITLE_MAX - 1].rstrip() + "…"
    await conn.execute(
        update(T)
        .where(*_mine(user_id, thread_id))
        .values(
            title=case((T.title == DEFAULT_TITLE, title), else_=T.title),
            updated_at=func.now(),
        )
    )
    return message_id


async def add_mawta_message(
    conn: AsyncConnection,
    user_id: UUID,
    thread_id: UUID,
    blocks: list[dict[str, Any]],
    tool_calls: list[dict[str, Any]],
    model: str | None,
    input_tokens: int,
    output_tokens: int,
    latency_ms: int,
    trace_id: str | None = None,
) -> UUID:
    message_id = await scalar(
        conn,
        insert(M)
        .values(
            thread_id=thread_id,
            user_id=user_id,
            author="mawta",
            blocks=blocks,
            tool_calls=tool_calls,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
            trace_id=trace_id,
        )
        .returning(M.id),
    )
    await conn.execute(update(T).where(*_mine(user_id, thread_id)).values(updated_at=func.now()))
    return message_id


async def add_question(
    conn: AsyncConnection, message_id: UUID, question: str, status: str, tool_name: str | None
) -> None:
    """One row of the question bank per question: how it ended, and which tool answered or was
    missing. message_id is the director's message."""
    await conn.execute(
        insert(ChatQuestionBank).values(
            message_id=message_id, question=question, status=status, tool_name=tool_name
        )
    )


async def school_name(conn: AsyncConnection) -> str:
    row = await fetch_one(conn, select(v.school.c.name))
    return row["name"] if row else "el colegio"


async def school_context(conn: AsyncConnection) -> SchoolContext:
    """School name, local date in its timezone, active academic year and current term."""
    school_row = await fetch_one(conn, select(v.school.c.name, v.school.c.timezone))
    name = school_row["name"] if school_row and school_row["name"] else "el colegio"
    tz_name = school_row["timezone"] if school_row and school_row["timezone"] else DEFAULT_TIMEZONE
    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        tz_name = DEFAULT_TIMEZONE
        tz = ZoneInfo(DEFAULT_TIMEZONE)
    today = datetime.now(UTC).astimezone(tz).date()

    t = v.terms.c
    term_rows = (
        (
            await conn.execute(
                select(
                    t.academic_year,
                    t.name,
                    t.starts_on,
                    t.ends_on,
                    t.is_current,
                    t.grades_due_on,
                )
                .where(t.academic_year_status == "active")
                .order_by(t.sequence)
            )
        )
        .mappings()
        .all()
    )
    academic_year = int(term_rows[0]["academic_year"]) if term_rows else None
    current = next((r for r in term_rows if r["is_current"]), None)
    return SchoolContext(
        school=name,
        today=today,
        timezone=tz_name,
        academic_year=academic_year,
        current_term_name=current["name"] if current else None,
        current_term_starts_on=current["starts_on"] if current else None,
        current_term_ends_on=current["ends_on"] if current else None,
        current_term_grades_due_on=current["grades_due_on"] if current else None,
    )
