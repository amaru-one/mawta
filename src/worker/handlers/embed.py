"""voice_note.embed: the search vector of a swept voice note.

It manages its own transactions (OwnTx): the model call runs with no transaction open, so a slow
embeddings server (castle loading the model) never holds a connection or row locks. The text is
read again before writing, and the vector is stored with the hash of the text it was computed
from, so a note swept again meanwhile is simply left for its own job.
"""

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

import applog
from agent.llm import LLMError
from agent.llm.embeddings import Embedder, text_hash
from db import Database, RequestCtx
from repo import embeddings as repo


def voice_note_embed(
    db: Database, embedder: Embedder
) -> Callable[[dict[str, Any]], Awaitable[None]]:
    """A handler bound to one Embedder, built once when the registry is assembled. A transient
    model error is raised so the queue retries it; a permanent one ends the job."""

    async def handle(payload: dict[str, Any]) -> None:
        try:
            voice_note_id = UUID(str(payload["voice_note_id"]))
        except (KeyError, ValueError) as exc:
            raise ValueError("invalid voice_note.embed payload") from exc
        ctx = RequestCtx(request_id="job:voice_note.embed")

        async with db.user_tx(ctx) as conn:
            redacted = await repo.note_to_embed(conn, voice_note_id)
            stored = await repo.current_embedding(conn, voice_note_id)
        if redacted is None:
            applog.report_outcome(applog.OUTCOME_SKIPPED, "voice_note_not_embeddable")
            return
        hashed = text_hash(redacted)
        if stored is not None and stored == {"model": embedder.name, "text_hash": hashed}:
            applog.report_outcome(applog.OUTCOME_SKIPPED, "voice_note_already_embedded")
            return

        try:
            [vector] = await embedder.embed([redacted])
        except LLMError as exc:
            if exc.permanent:
                applog.report_outcome(applog.OUTCOME_PERMANENT_FAILURE, "embedding_failed")
                return
            raise

        async with db.user_tx(ctx) as conn:
            if await repo.note_to_embed(conn, voice_note_id) != redacted:
                # Deleted or swept again while the model answered: the new text has its own job.
                applog.report_outcome(applog.OUTCOME_SKIPPED, "voice_note_changed")
                return
            await repo.save_embedding(conn, voice_note_id, embedder.name, hashed, vector)

    return handle


async def backfill(
    db: Database,
    embedder: Embedder,
    *,
    everything: bool = False,
    batch: int = 64,
    log: Callable[[str], None] = print,
) -> int:
    """Embed the notes that have no current vector of this model (every swept note with
    everything=True), `batch` texts per model call. For the notes recorded before the search
    existed, a change of EMBEDDING_MODEL, and the evaluation database. Returns how many it
    embedded."""
    ctx = RequestCtx(request_id="cli:embed-notes")
    async with db.user_tx(ctx) as conn:
        pending = await repo.notes_missing_embedding(
            conn, embedder.name, everything=everything, limit=None
        )
    done = 0
    for start in range(0, len(pending), batch):
        chunk = pending[start : start + batch]
        texts = [n["transcript_redacted"] for n in chunk]
        vectors = await embedder.embed(texts)
        async with db.user_tx(ctx) as conn:
            for note, text, vector in zip(chunk, texts, vectors, strict=True):
                await repo.save_embedding(conn, note["id"], embedder.name, text_hash(text), vector)
        done += len(chunk)
        log(f"embed-notes: {done}/{len(pending)}")
    return done
