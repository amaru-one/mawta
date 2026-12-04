"""The vectors of the voice-note search (voice_note_embeddings) and the jobs that compute them.

A vector is computed from `transcript_redacted` and is valid while its text_hash matches
md5(transcript_redacted): the chat's view joins on that, so a note that was swept again or moved
to another student is never searched with an old vector, even before its new one is ready.
"""

from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection

import domain
from agent.llm.embeddings import text_hash
from db import fetch_all, fetch_one
from mawta_schema.tables import VoiceNote, VoiceNoteEmbedding
from repo.jobs import enqueue_job

PRIORITY = 4  # the lowest: a vector can wait behind transcriptions and sweeps


async def queue_embedding(conn: AsyncConnection, voice_note_id: UUID, redacted: str) -> None:
    """Queue the vector of a swept note in the caller's transaction. The unique key carries the
    text's hash, so a note swept again while an older job is still live gets its own job."""
    await enqueue_job(
        conn,
        domain.JOB_KIND_VOICE_NOTE_EMBED,
        PRIORITY,
        {"voice_note_id": str(voice_note_id)},
        f"{domain.JOB_KIND_VOICE_NOTE_EMBED}:{voice_note_id}:{text_hash(redacted)}",
    )


async def note_to_embed(conn: AsyncConnection, voice_note_id: UUID) -> str | None:
    """The redacted transcript of a live note, or None when there is nothing to embed (deleted,
    not swept yet, or unreadable)."""
    row = await fetch_one(
        conn,
        select(VoiceNote.transcript_redacted).where(
            VoiceNote.id == voice_note_id, VoiceNote.deleted_at.is_(None)
        ),
    )
    if row is None or not (row["transcript_redacted"] or "").strip():
        return None
    return row["transcript_redacted"]


async def current_embedding(conn: AsyncConnection, voice_note_id: UUID) -> dict[str, Any] | None:
    """{model, text_hash} of the note's stored vector, or None."""
    E = VoiceNoteEmbedding
    row = await fetch_one(
        conn, select(E.model, E.text_hash).where(E.voice_note_id == voice_note_id)
    )
    return dict(row) if row is not None else None


async def save_embedding(
    conn: AsyncConnection, voice_note_id: UUID, model: str, hashed: str, vector: list[float]
) -> None:
    E = VoiceNoteEmbedding
    stmt = pg_insert(E).values(
        voice_note_id=voice_note_id, model=model, text_hash=hashed, embedding=vector
    )
    await conn.execute(
        stmt.on_conflict_do_update(
            index_elements=[E.voice_note_id],
            set_={
                "model": stmt.excluded.model,
                "text_hash": stmt.excluded.text_hash,
                "embedding": stmt.excluded.embedding,
                "created_at": func.now(),
            },
        )
    )


async def delete_embedding(conn: AsyncConnection, voice_note_id: UUID) -> None:
    await conn.execute(
        delete(VoiceNoteEmbedding).where(VoiceNoteEmbedding.voice_note_id == voice_note_id)
    )


async def notes_missing_embedding(
    conn: AsyncConnection, model: str, *, everything: bool = False, limit: int | None = 500
) -> list[dict[str, Any]]:
    """Live swept notes whose vector is missing, from another model or from an older text (all of
    them with everything=True), as {id, transcript_redacted}, oldest first."""
    V, E = VoiceNote, VoiceNoteEmbedding
    stmt = (
        select(V.id, V.transcript_redacted)
        .outerjoin(E, E.voice_note_id == V.id)
        .where(V.deleted_at.is_(None), V.transcript_redacted.is_not(None))
        .order_by(V.recorded_at, V.id)
    )
    if not everything:
        stmt = stmt.where(
            or_(
                E.voice_note_id.is_(None),
                E.model != model,
                E.text_hash != func.md5(V.transcript_redacted),
            )
        )
    if limit is not None:
        stmt = stmt.limit(limit)
    rows = await fetch_all(conn, stmt)
    return [dict(r) for r in rows if (r["transcript_redacted"] or "").strip()]
