"""The search vectors of the voice notes: the worker job that computes them, the sweep that queues
it, the teacher's discard that removes it, the backfill, and the EMBEDDING_* settings."""

import uuid
from typing import Any

import pytest
from psycopg.rows import DictRow

import applog
from agent import Prepared
from agent.llm import LLMError
from agent.llm.embeddings import FakeEmbedder, text_hash
from agent.redaction import RedactionAgent, _State  # pyright: ignore[reportPrivateUsage]
from db import Database, RequestCtx
from repo import embeddings as erepo
from repo import sessions as srepo
from settings import Settings
from tests.conftest import FX, Admin
from tests.conftest import Client as AppClient
from worker.handlers.embed import backfill, voice_note_embed

REDACTED = "[ESTUDIANTE] se distrae durante la clase."


def _db(client: AppClient) -> Database:
    return client.app.state.api.db


async def insert_note(
    admin: Admin, redacted: str | None = REDACTED, status: str = "ok"
) -> uuid.UUID:
    note = uuid.uuid4()
    transcript = "Ana se distrae durante la clase."
    await admin.execute(
        "insert into voice_notes (id, session_id, student_id, class_id, teacher_id, duration_ms,"
        " transcription_status, transcript, transcript_redacted, attribution_status)"
        " values (%s,%s,%s,%s,%s,5000,'completed',%s,%s,%s)",
        (
            note,
            FX.session_one,
            FX.students[0],
            FX.class_mat_5b,
            FX.teacher_quispe,
            transcript,
            redacted,
            status,
        ),
    )
    return note


async def stored(admin: Admin, note: uuid.UUID) -> DictRow | None:
    cur = await admin.execute(
        "select model, text_hash, vector_dims(embedding) as dims from voice_note_embeddings"
        " where voice_note_id = %s",
        (note,),
    )
    return await cur.fetchone()


async def run_embed(client: AppClient, embedder: FakeEmbedder, note: uuid.UUID) -> str | None:
    report, token = applog.begin_outcome_report()
    try:
        await voice_note_embed(_db(client), embedder)({"voice_note_id": str(note)})
    finally:
        applog.end_outcome_report(token)
    return report.outcome


async def cleanup(admin: Admin, *notes: uuid.UUID) -> None:
    for note in notes:
        await admin.execute("delete from voice_notes where id = %s", (note,))


async def test_the_job_embeds_a_swept_note_once_and_again_when_its_text_changes(
    client: AppClient, admin: Admin
):
    fake = FakeEmbedder(dims=16)
    note = await insert_note(admin)
    try:
        assert not await run_embed(client, fake, note)  # nothing reported: a success
        row = await stored(admin, note)
        assert row is not None
        assert (row["model"], row["text_hash"], row["dims"]) == (fake.name, text_hash(REDACTED), 16)
        assert fake.calls == [([REDACTED], False)]  # a document, not a query

        assert await run_embed(client, fake, note) == applog.OUTCOME_SKIPPED
        assert len(fake.calls) == 1  # nothing changed: no model call

        await admin.execute(
            "update voice_notes set transcript_redacted = 'Otra frase' where id = %s", (note,)
        )
        await run_embed(client, fake, note)
        row = await stored(admin, note)
        assert row is not None and row["text_hash"] == text_hash("Otra frase")
    finally:
        await cleanup(admin, note)


async def test_the_job_skips_what_has_nothing_to_embed_and_sorts_model_errors(
    client: AppClient, admin: Admin
):
    pending = await insert_note(admin, redacted=None, status="pending")
    deleted = await insert_note(admin)
    await admin.execute("update voice_notes set deleted_at = now() where id = %s", (deleted,))
    note = await insert_note(admin)
    try:
        fake = FakeEmbedder()
        assert await run_embed(client, fake, pending) == applog.OUTCOME_SKIPPED
        assert await run_embed(client, fake, deleted) == applog.OUTCOME_SKIPPED
        assert fake.calls == []

        fake.fail = LLMError("llm: provider status 400", permanent=True)
        assert await run_embed(client, fake, note) == applog.OUTCOME_PERMANENT_FAILURE
        assert await stored(admin, note) is None

        fake.fail = LLMError("llm: request failed (transient)", permanent=False)
        with pytest.raises(LLMError):
            await run_embed(client, fake, note)
    finally:
        await cleanup(admin, pending, deleted, note)


async def test_queueing_dedupes_the_same_text_and_not_a_new_one(client: AppClient, admin: Admin):
    note = await insert_note(admin)
    try:
        async with _db(client).user_tx(RequestCtx(request_id="test")) as conn:
            await erepo.queue_embedding(conn, note, REDACTED)
            await erepo.queue_embedding(conn, note, REDACTED)
            await erepo.queue_embedding(conn, note, "Otra frase")
        cur = await admin.execute(
            "select priority, payload from jobs where kind = 'voice_note.embed'"
            " and payload->>'voice_note_id' = %s",
            (str(note),),
        )
        jobs = await cur.fetchall()
        assert len(jobs) == 2
        assert {j["priority"] for j in jobs} == {4}
    finally:
        await admin.execute("delete from jobs where payload->>'voice_note_id' = %s", (str(note),))
        await cleanup(admin, note)


async def test_a_discarded_note_loses_its_vector(client: AppClient, admin: Admin):
    note = await insert_note(admin)
    try:
        await run_embed(client, FakeEmbedder(), note)
        assert await stored(admin, note) is not None
        async with _db(client).user_tx(RequestCtx(request_id="test")) as conn:
            await srepo.delete_voice_note(conn, note)
        assert await stored(admin, note) is None
    finally:
        await cleanup(admin, note)


async def test_backfill_embeds_the_missing_and_everything_on_request(
    client: AppClient, admin: Admin
):
    await admin.execute("delete from voice_note_embeddings")
    first = await insert_note(admin)
    second = await insert_note(admin, redacted="[ESTUDIANTE] ayuda a sus compañeros.")
    unswept = await insert_note(admin, redacted=None, status="pending")
    try:
        fake = FakeEmbedder()
        assert await backfill(_db(client), fake, batch=1, log=lambda _l: None) >= 2
        assert await stored(admin, first) is not None
        assert await stored(admin, second) is not None
        assert await stored(admin, unswept) is None

        assert await backfill(_db(client), fake, log=lambda _l: None) == 0
        other = FakeEmbedder(name="local:otro-modelo")
        assert await backfill(_db(client), other, log=lambda _l: None) >= 2  # model changed
        assert await backfill(_db(client), other, everything=True, log=lambda _l: None) >= 2
    finally:
        await cleanup(admin, first, second, unswept)


async def test_the_sweep_queues_the_vector_only_when_it_leaves_a_redacted_text(
    client: AppClient, admin: Admin
):
    queued: list[tuple[uuid.UUID, str]] = []

    async def spy(_conn: Any, voice_note_id: uuid.UUID, redacted: str) -> None:
        queued.append((voice_note_id, redacted))

    agent = RedactionAgent(after=[spy])
    readable = await insert_note(admin, redacted=None, status="pending")
    noise = await insert_note(admin, redacted=None, status="pending")
    try:
        for note, unreadable in ((readable, False), (noise, True)):
            state = _State(
                voice_note_id=note,
                student_id=FX.students[0],
                transcript="Ana se distrae durante la clase.",
                reassigned=False,
            )
            gen = {"id": uuid.uuid4(), "class_id": FX.class_mat_5b}
            async with _db(client).user_tx(RequestCtx(request_id="test")) as conn:
                await agent.apply(
                    conn,
                    gen,
                    Prepared(state=state),
                    {"fragments": [], "unreadable": unreadable},
                )
        assert queued == [(readable, "Ana se distrae durante la clase.")]
    finally:
        await cleanup(admin, readable, noise)


def test_settings_validate_the_embeddings_model():
    base: dict[str, Any] = {"database_url": "postgres://x", "_env_file": None}
    cfg = Settings(**base)  # pyright: ignore[reportCallIssue]
    assert cfg.embedding_model_ref() is None and not cfg.embedding_ready()

    cfg = Settings(**base, embedding_model="local:qwen3-embedding-0.6b")  # pyright: ignore[reportCallIssue]
    assert str(cfg.embedding_model_ref()) == "local:qwen3-embedding-0.6b"
    assert cfg.embedding_ready()
    assert cfg.embedding_timeout == 5.0

    prefixed = Settings(**base, embedding_query_prefix="Instruct: buscar\\nQuery:")  # pyright: ignore[reportCallIssue]
    assert prefixed.embedding_query_prefix == "Instruct: buscar\nQuery:"

    with pytest.raises(ValueError, match="provider:model"):
        Settings(**base, embedding_model="qwen3-embedding")  # pyright: ignore[reportCallIssue]
