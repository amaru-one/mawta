"""Class sessions, attendance, voice notes and their attribution."""

import os
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.requests import Request
from starlette.responses import Response

import authz
import domain
import media
from errors import AppError, bad_request, conflict, unprocessable
from repo import events as events_repo
from repo import jobs as jobs_repo
from repo import redaction as redaction_repo
from repo import session_lifecycle as lifecycle
from repo import sessions as repo
from web import (
    api_of,
    ctx_of,
    no_content,
    parse_date,
    parse_uuid,
    path_uuid,
    read_body,
    write_json,
)

MAX_AUDIO_BYTES = 2 << 20  # 1 min at ~128 kbps is ~1 MB; 2x headroom
MIN_AUDIO_BYTES = 1000  # rejects near-empty/mis-tap blobs
MAX_DURATION_MS = 60_000  # voice notes are capped at 1 minute
INT32_MAX = 2**31 - 1


def lifecycle_view(s: dict[str, Any]) -> dict[str, Any]:
    """The lifecycle fields of a session as the API returns them."""
    return {
        "status": s["status"],
        "scheduled_start_at": s["scheduled_start_at"],
        "scheduled_end_at": s["scheduled_end_at"],
        "start_deadline": s["start_deadline"],
        "actual_start_at": s["actual_start_at"],
        "actual_end_at": s["actual_end_at"],
        "end_source": s["end_source"],
        "can_start": s["can_start"],
        "missed": s["missed"],
        "term_closed": s["term_closed"],
        "attendance_pending": s["status"] == domain.SESSION_COMPLETED
        and s["attendance_taken_at"] is None,
        "plan_done": s["plan_done"],
        "evidence_done": s["evidence_done"],
        "end_note": s["end_note"],
    }


def _refused(refusal: tuple[str, str] | None) -> None:
    if refusal is not None:
        raise AppError(409, *refusal)


async def _require_recordable(conn: AsyncConnection, session_id: UUID) -> dict[str, Any]:
    """Nothing is recorded on a session that has not started, a forgotten one, or one whose
    term is closed."""
    s = await lifecycle.state(conn, session_id)
    _refused(lifecycle.record_refusal(s))
    return s


async def _check_plan_marks(
    conn: AsyncConnection, s: dict[str, Any], plan_done: bool | None, evidence_done: bool | None
) -> None:
    """A plan mark needs a planned session on the date, and an evidence mark its evidence."""
    if plan_done is None and evidence_done is None:
        return
    plan = await lifecycle.planned_session(conn, s["class_id"], s["session_date"])
    if plan is None:
        raise AppError(422, "no_planned_session", "no hay sesión planificada para esta fecha")
    if evidence_done is not None and plan["evidence"] is None:
        raise AppError(422, "no_planned_evidence", "la sesión planificada no tiene evidencia")


async def handle_session_start(request: Request) -> Response:
    """Start the class, or resume it the same day, until 30 minutes after its scheduled end.
    Starting a session already in progress changes nothing. Queues the automatic close."""
    api, ctx = api_of(request), ctx_of(request)
    session_id = path_uuid(request, "sessionID")
    async with api.db.user_tx(ctx) as conn:
        await authz.require_session_access(conn, ctx, session_id)
        assert ctx.teacher_id is not None
        s = await lifecycle.state(conn, session_id)
        _refused(lifecycle.start_refusal(s))
        if s["status"] != domain.SESSION_IN_PROGRESS:
            if not await lifecycle.start(conn, session_id, ctx.teacher_id):
                raise conflict("session cannot be started from its current state")
            await jobs_repo.enqueue_job(
                conn,
                domain.JOB_KIND_SESSION_AUTOCLOSE,
                2,
                {"session_id": str(session_id)},
                f"{domain.JOB_KIND_SESSION_AUTOCLOSE}:{session_id}",
                run_after=s["start_deadline"],
            )
            resumed = s["status"] == domain.SESSION_COMPLETED
            await events_repo.log_event(
                conn,
                "session.resumed" if resumed else "session.started",
                "class_session",
                session_id,
                class_id=s["class_id"],
                session_id=session_id,
            )
            s = await lifecycle.state(conn, session_id)
    return write_json(lifecycle_view(s))


async def handle_session_end(request: Request) -> Response:
    """The teacher ends the class: only in progress, and with every roster student marked.
    Optionally marks the plan, leaves a note and, with no planned session, names the topic."""
    api, ctx = api_of(request), ctx_of(request)
    session_id = path_uuid(request, "sessionID")
    req = await read_body(
        request,
        {
            "plan_done": bool | None,
            "evidence_done": bool | None,
            "note": str | None,
            "topic": str | None,
        },
    )
    async with api.db.user_tx(ctx) as conn:
        await authz.require_session_access(conn, ctx, session_id)
        assert ctx.teacher_id is not None
        s = await lifecycle.state(conn, session_id)
        if s["status"] != domain.SESSION_IN_PROGRESS:
            raise AppError(409, "session_not_in_progress", "solo se termina una clase en curso")
        marked, expected = await lifecycle.attendance_counts(conn, session_id)
        if marked < expected:
            raise AppError(
                409,
                "attendance_incomplete",
                f"faltan {expected - marked} de {expected} alumnos por marcar asistencia",
            )
        await _check_plan_marks(conn, s, req["plan_done"], req["evidence_done"])
        if not await lifecycle.end(
            conn,
            session_id,
            ctx.teacher_id,
            req["plan_done"],
            req["evidence_done"],
            req["note"],
            req["topic"],
        ):
            raise conflict("session cannot be ended from its current state")
        await repo.maybe_stamp_attendance_taken(conn, session_id, ctx.teacher_id)
        await events_repo.log_event(
            conn,
            "session.ended",
            "class_session",
            session_id,
            {"plan_done": req["plan_done"], "evidence_done": req["evidence_done"]},
            class_id=s["class_id"],
            session_id=session_id,
        )
        s = await lifecycle.state(conn, session_id)
    return write_json(lifecycle_view(s))


async def handle_plan_progress(request: Request) -> Response:
    """Mark what was done of the planned session, or correct it: while the class is in
    progress, and after it ends until its term closes. A null field is left as it is."""
    api, ctx = api_of(request), ctx_of(request)
    session_id = path_uuid(request, "sessionID")
    req = await read_body(
        request, {"plan_done": bool | None, "evidence_done": bool | None, "note": str | None}
    )
    async with api.db.user_tx(ctx) as conn:
        await authz.require_session_access(conn, ctx, session_id)
        s = await _require_recordable(conn, session_id)
        await _check_plan_marks(conn, s, req["plan_done"], req["evidence_done"])
        await lifecycle.set_plan_progress(
            conn, session_id, req["plan_done"], req["evidence_done"], req["note"]
        )
        await events_repo.log_event(
            conn,
            "session.plan_marked",
            "class_session",
            session_id,
            {"plan_done": req["plan_done"], "evidence_done": req["evidence_done"]},
            class_id=s["class_id"],
            session_id=session_id,
        )
        s = await lifecycle.state(conn, session_id)
    return write_json(
        {
            "plan_done": s["plan_done"],
            "evidence_done": s["evidence_done"],
            "end_note": s["end_note"],
        }
    )


async def handle_session_roster(request: Request) -> Response:
    api, ctx = api_of(request), ctx_of(request)
    session_id = path_uuid(request, "sessionID")
    q = request.query_params.get("q", "")
    async with api.db.user_tx(ctx) as conn:
        await authz.require_session_access(conn, ctx, session_id)
        header = await repo.get_session_header(conn, session_id)
        s = await lifecycle.state(conn, session_id)
        header.update(lifecycle_view(s))
        header["plan"] = await lifecycle.planned_session(conn, s["class_id"], s["session_date"])
        header["experience"] = await lifecycle.experience_on(conn, s["class_id"], s["session_date"])
        session_date = parse_date(header["session_date"])
        roster, student_ids = await repo.get_session_roster(
            conn, session_id, header["class_id"], session_date, q
        )
        assert ctx.teacher_id is not None
        await events_repo.log_student_reads(
            conn, student_ids, ctx.teacher_id, header["class_id"], session_id
        )
    return write_json({"header": header, "roster": roster})


async def handle_attendance_upsert(request: Request) -> Response:
    api, ctx = api_of(request), ctx_of(request)
    session_id = path_uuid(request, "sessionID")
    student_id = path_uuid(request, "studentID")
    req = await read_body(request, {"status": str, "minutes_late": int | None, "note": str | None})
    if req["minutes_late"] is not None and not -(2**15) <= req["minutes_late"] < 2**15:
        raise bad_request("invalid JSON body")
    async with api.db.user_tx(ctx) as conn:
        guard_class_id = await authz.require_session_access(conn, ctx, session_id)
        await authz.require_student_on_roster(conn, ctx, guard_class_id, student_id)
        await _require_recordable(conn, session_id)
        assert ctx.teacher_id is not None
        await repo.upsert_attendance(
            conn,
            session_id,
            student_id,
            ctx.teacher_id,
            req["status"],
            req["minutes_late"],
            req["note"],
        )
        await repo.maybe_stamp_attendance_taken(conn, session_id, ctx.teacher_id)
        class_id, _ = await repo.get_session_meta(conn, session_id)
        await events_repo.log_event(
            conn,
            "attendance.marked",
            "attendance_record",
            None,
            {"status": req["status"]},
            student_id,
            class_id,
            session_id,
        )
    return write_json({"status": req["status"]})


async def handle_mark_all_present(request: Request) -> Response:
    api, ctx = api_of(request), ctx_of(request)
    session_id = path_uuid(request, "sessionID")
    async with api.db.user_tx(ctx) as conn:
        await authz.require_session_access(conn, ctx, session_id)
        await _require_recordable(conn, session_id)
        class_id, session_date = await repo.get_session_meta(conn, session_id)
        assert ctx.teacher_id is not None
        marked = await repo.mark_all_present(
            conn, session_id, class_id, ctx.teacher_id, session_date
        )
        await repo.maybe_stamp_attendance_taken(conn, session_id, ctx.teacher_id)
        await events_repo.log_event(
            conn,
            "attendance.marked_bulk",
            "class_session",
            session_id,
            class_id=class_id,
            session_id=session_id,
        )
    return write_json({"marked": marked})


async def handle_create_voice_note(request: Request) -> Response:
    api, ctx = api_of(request), ctx_of(request)
    session_id = path_uuid(request, "sessionID")
    student_id = path_uuid(request, "studentID")
    # Refused before the audio is read and transcoded: nothing is recorded on a class that has
    # not started (the check runs again with the insert).
    async with api.db.user_tx(ctx) as conn:
        await authz.require_session_access(conn, ctx, session_id)
        await _require_recordable(conn, session_id)

    duration_ms = 0
    audio = b""

    if request.headers.get("content-type", "").startswith("multipart/form-data"):
        try:
            form = await request.form()
        except Exception:
            raise bad_request("invalid multipart form") from None
        raw_duration = form.get("duration_ms")
        if isinstance(raw_duration, str) and raw_duration:
            try:
                duration_ms = int(raw_duration)
            except ValueError:
                raise bad_request("invalid duration_ms") from None
            if not -INT32_MAX - 1 <= duration_ms <= INT32_MAX:
                raise bad_request("invalid duration_ms")
        upload = form.get("audio")
        if upload is not None and not isinstance(upload, str):
            audio = await upload.read(MAX_AUDIO_BYTES + 1)
            if len(audio) > MAX_AUDIO_BYTES:
                raise unprocessable("audio exceeds the 1-minute size limit")
    else:
        body = await read_body(request, {"duration_ms": int, "mime_type": str | None})
        duration_ms = body["duration_ms"]
        if not -INT32_MAX - 1 <= duration_ms <= INT32_MAX:
            raise bad_request("invalid JSON body")

    if duration_ms > MAX_DURATION_MS:
        raise unprocessable("voice notes cannot be longer than 1 minute")
    if len(audio) < MIN_AUDIO_BYTES:
        raise unprocessable("audio is missing or too short to be a valid recording")

    # Recording browsers disagree on codec/container (Chrome: WebM/Opus, Safari: MP4/AAC) and
    # neither can play the other's output, so every upload is normalized to one canonical
    # format before it's stored.
    try:
        audio = await media.transcode_to_mp3(audio)
    except media.TranscodeError:
        raise unprocessable("could not process audio") from None

    async with api.db.user_tx(ctx) as conn:
        guard_class_id = await authz.require_session_access(conn, ctx, session_id)
        await authz.require_student_on_roster(conn, ctx, guard_class_id, student_id)
        await _require_recordable(conn, session_id)
        class_id, _ = await repo.get_session_meta(conn, session_id)
        assert ctx.teacher_id is not None
        voice_note_id = await repo.create_voice_note(
            conn,
            session_id,
            student_id,
            class_id,
            ctx.teacher_id,
            duration_ms,
            audio,
            media.CANONICAL_MIME_TYPE,
            len(audio),
        )
        await jobs_repo.enqueue_job(
            conn,
            domain.JOB_KIND_VOICE_NOTE_TRANSCRIBE,
            3,
            {"voice_note_id": str(voice_note_id)},
            f"voice_note.transcribe:{voice_note_id}",
        )
        await events_repo.log_event(
            conn,
            "voice_note.recorded",
            "voice_note",
            voice_note_id,
            student_id=student_id,
            class_id=class_id,
            session_id=session_id,
        )
    return write_json({"id": voice_note_id}, 201)


async def handle_voice_note_audio(request: Request) -> Response:
    api, ctx = api_of(request), ctx_of(request)
    voice_note_id = path_uuid(request, "voiceNoteID")
    async with api.db.user_tx(ctx) as conn:
        await authz.require_voice_note_access(conn, ctx, voice_note_id)
        file = await repo.get_voice_note_file(conn, voice_note_id)

    media_type = file["mime_type"] or "application/octet-stream"
    if file["audio"] is not None:
        return Response(bytes(file["audio"]), media_type=media_type)

    # Legacy fallback: pre-migration recordings still on disk.
    if file["storage_key"] is None:
        raise AppError(404, "not_found", "audio not found")
    full_path = Path(api.settings.storage_dir) / file["storage_key"]
    try:
        data = full_path.read_bytes()
    except OSError:
        raise AppError(404, "not_found", "audio file not found") from None
    return Response(data, media_type=media_type)


async def handle_voice_note_save(request: Request) -> Response:
    api, ctx = api_of(request), ctx_of(request)
    voice_note_id = path_uuid(request, "voiceNoteID")
    async with api.db.user_tx(ctx) as conn:
        await authz.require_voice_note_access(conn, ctx, voice_note_id)
        await repo.voice_note_exists(conn, voice_note_id)
        await events_repo.log_event(conn, "voice_note.saved", "voice_note", voice_note_id)
    return write_json({"status": "saved"})


async def handle_voice_note_discard(request: Request) -> Response:
    api, ctx = api_of(request), ctx_of(request)
    voice_note_id = path_uuid(request, "voiceNoteID")
    async with api.db.user_tx(ctx) as conn:
        await authz.require_voice_note_access(conn, ctx, voice_note_id)
        await repo.delete_voice_note(conn, voice_note_id)
        await events_repo.log_event(conn, "voice_note.discarded", "voice_note", voice_note_id)
    return no_content()


# A voice note the name sweep discarded (it named only classmates, never its student) stays out
# of the descriptive conclusions without asking anyone. The teacher only sees it when it matters
# (when discarding it leaves too little evidence to propose a conclusion) and then decides: the
# note was recorded on the wrong student (reassign) or it does belong here (confirm).


async def handle_voice_note_reassign(request: Request) -> Response:
    """Move the note to another student of the same class and sweep it again around that
    student. Until the new sweep finishes the note is pending."""
    api, ctx = api_of(request), ctx_of(request)
    voice_note_id = path_uuid(request, "voiceNoteID")
    req = await read_body(request, {"student_id": str}, "invalid body")
    student_id = parse_uuid(req["student_id"], "invalid student_id")

    async with api.db.user_tx(ctx) as conn:
        await authz.require_voice_note_access(conn, ctx, voice_note_id)
        note = await redaction_repo.get_voice_note_for_redaction(conn, voice_note_id)
        await authz.require_student_on_roster(conn, ctx, note["class_id"], student_id)
        if note["student_id"] == student_id:
            raise AppError(
                422,
                "same_student",
                "La nota ya está guardada en este estudiante. Usa «Sí es de este estudiante».",
            )
        await redaction_repo.reassign_voice_note(conn, voice_note_id, student_id)
        await events_repo.log_event(
            conn,
            "voice_note.reassigned",
            "voice_note",
            voice_note_id,
            {"from_student_id": str(note["student_id"])},
            student_id,
            note["class_id"],
        )
        out = {
            "id": voice_note_id,
            "student_id": student_id,
            "attribution_status": redaction_repo.ATTRIBUTION_PENDING,
        }
        if not api.settings.agent_ready("redaction"):
            return write_json(out)  # stays pending until the sweep has a model
        from agent import redaction as redaction_agent

        note["student_id"] = student_id
        assert ctx.teacher_id is not None
        await redaction_agent.queue(conn, note, ctx.teacher_id, True)
    return write_json(out)


async def handle_voice_note_confirm(request: Request) -> Response:
    """The teacher says a discarded note does belong to its student. Only a note discarded for
    naming other students can be confirmed: an unreadable one has nothing to use."""
    api, ctx = api_of(request), ctx_of(request)
    voice_note_id = path_uuid(request, "voiceNoteID")
    async with api.db.user_tx(ctx) as conn:
        await authz.require_voice_note_access(conn, ctx, voice_note_id)
        note = await redaction_repo.get_voice_note_for_redaction(conn, voice_note_id)
        await redaction_repo.confirm_voice_note(conn, voice_note_id)
        await events_repo.log_event(
            conn,
            "voice_note.confirmed",
            "voice_note",
            voice_note_id,
            student_id=note["student_id"],
            class_id=note["class_id"],
        )
        out = {
            "id": voice_note_id,
            "student_id": note["student_id"],
            "attribution_status": redaction_repo.ATTRIBUTION_CONFIRMED,
        }
    return write_json(out)


_ = os
