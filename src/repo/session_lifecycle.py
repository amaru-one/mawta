"""A class session's lifecycle: starting it, ending it, marking what was done of its plan, and
the automatic close.

The rules, all measured against the database clock and the school's calendar day:

- A session starts only on its own date, and no later than 30 minutes after its scheduled end
  (its start deadline). A completed session can be resumed inside that same window.
- A scheduled session whose deadline passed is a forgotten class ("olvidada"). That is computed
  when read, never stored, and nothing can be recorded on it afterwards.
- Nothing is recorded on a session before it starts: attendance, voice notes and plan marks need
  it in progress or completed, and its term still open (corrections run until the term closes).
- The teacher ends a session only with every roster student marked. A session left in progress
  is closed automatically at its deadline, with or without attendance, and its missing
  attendance can be completed until the term closes.
"""

from datetime import date, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, Date, cast, func, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

import domain
from db import fetch_one, fetch_required, scalar
from mawta_schema.tables import (
    AttendanceRecord,
    Class,
    ClassSession,
    LearningExperience,
    PlannedEvidence,
    School,
    SectionMembership,
    SessionOutlineEntry,
    Term,
)

GRACE = timedelta(minutes=domain.SESSION_GRACE_MINUTES)

_CLOSED_TERM = ("closed", "archived")
_RECORDABLE = (domain.SESSION_IN_PROGRESS, domain.SESSION_COMPLETED)


def school_today() -> ColumnElement[date]:
    """The school's calendar day, as a scalar subquery usable inside another statement."""
    return select(cast(func.timezone(School.timezone, func.now()), Date)).scalar_subquery()


def deadline(cs: type[ClassSession] = ClassSession) -> ColumnElement[datetime]:
    """The start deadline: 30 minutes after the scheduled end."""
    return cs.scheduled_end_at + GRACE


def missed(cs: type[ClassSession] = ClassSession) -> ColumnElement[bool]:
    """A forgotten class: still scheduled when its start deadline has passed."""
    return (cs.status == domain.SESSION_SCHEDULED) & (func.now() > deadline(cs))


async def state(conn: AsyncConnection, session_id: UUID) -> dict[str, Any]:
    """Everything the lifecycle rules decide on, plus the derived flags."""
    cs = ClassSession
    row = await fetch_required(
        conn,
        select(
            cs.class_id,
            cs.status,
            cs.session_date,
            cs.scheduled_start_at,
            cs.scheduled_end_at,
            cs.actual_start_at,
            cs.actual_end_at,
            cs.end_source,
            cs.ended_by_id,
            cs.plan_done,
            cs.evidence_done,
            cs.end_note,
            cs.attendance_taken_at,
            deadline().label("start_deadline"),
            (func.now() <= deadline()).label("in_window"),
            (cs.session_date == school_today()).label("is_today"),
            Term.status.label("term_status"),
        )
        .outerjoin(Term, Term.id == cs.term_id)
        .where(cs.id == session_id, cs.deleted_at.is_(None)),
    )
    s = dict(row)
    term_closed = s.pop("term_status") in _CLOSED_TERM
    status = s["status"]
    s["term_closed"] = term_closed
    s["can_start"] = (
        status in (domain.SESSION_SCHEDULED, domain.SESSION_COMPLETED)
        and s["is_today"]
        and s["in_window"]
        and not term_closed
    )
    s["missed"] = status == domain.SESSION_SCHEDULED and not s["in_window"]
    s["recordable"] = status in _RECORDABLE and not term_closed
    return s


def start_refusal(s: dict[str, Any]) -> tuple[str, str] | None:
    """Why the session cannot start now, as (code, message); None when it can."""
    status = s["status"]
    if status == domain.SESSION_IN_PROGRESS:
        return None
    if status not in (domain.SESSION_SCHEDULED, domain.SESSION_COMPLETED):
        return "session_not_startable", f"una sesión {status} no se puede iniciar"
    if s["term_closed"]:
        return "term_closed", "el periodo de esta sesión ya está cerrado"
    if not s["is_today"]:
        return "session_not_today", "una sesión solo se inicia el día de la clase"
    if not s["in_window"]:
        return (
            "start_window_closed",
            "pasaron más de 30 minutos desde el fin programado: la clase quedó olvidada"
            if status == domain.SESSION_SCHEDULED
            else "pasaron más de 30 minutos desde el fin programado: ya no se puede reanudar",
        )
    return None


def record_refusal(s: dict[str, Any]) -> tuple[str, str] | None:
    """Why nothing can be recorded on the session (attendance, voice notes, plan marks)."""
    if s["term_closed"]:
        return "term_closed", "el periodo de esta sesión ya está cerrado"
    if s["status"] == domain.SESSION_SCHEDULED:
        if s["missed"]:
            return "session_missed", "la clase no se inició a tiempo: quedó olvidada"
        return "session_not_started", "inicia la clase antes de registrar en ella"
    if s["status"] not in _RECORDABLE:
        return "session_not_recordable", f"no se registra nada en una sesión {s['status']}"
    return None


async def start(conn: AsyncConnection, session_id: UUID, teacher_id: UUID) -> bool:
    """Start a scheduled session, or resume a completed one, inside its window. A resumed
    session keeps its first start and its marks; its end is cleared. False when a concurrent
    change moved it out of a startable state."""
    cs = ClassSession
    result = await conn.execute(
        update(cs)
        .where(
            cs.id == session_id,
            cs.deleted_at.is_(None),
            cs.status.in_((domain.SESSION_SCHEDULED, domain.SESSION_COMPLETED)),
            cs.session_date == school_today(),
            func.now() <= deadline(),
        )
        .values(
            status=domain.SESSION_IN_PROGRESS,
            actual_start_at=func.coalesce(cs.actual_start_at, func.now()),
            started_by_id=func.coalesce(cs.started_by_id, teacher_id),
            actual_end_at=None,
            end_source=None,
            ended_by_id=None,
        )
    )
    return result.rowcount > 0


async def attendance_counts(conn: AsyncConnection, session_id: UUID) -> tuple[int, int]:
    """(marked, expected): live attendance rows, and roster students as of the session date."""
    cs = ClassSession
    marked = await scalar(
        conn,
        select(func.count()).where(
            AttendanceRecord.session_id == session_id, AttendanceRecord.deleted_at.is_(None)
        ),
    )
    expected = await scalar(
        conn,
        select(func.count())
        .select_from(cs)
        .join(Class, Class.id == cs.class_id)
        .join(SectionMembership, SectionMembership.section_id == Class.section_id)
        .where(
            cs.id == session_id,
            SectionMembership.joined_on <= cs.session_date,
            (SectionMembership.left_on.is_(None)) | (SectionMembership.left_on > cs.session_date),
            SectionMembership.deleted_at.is_(None),
        ),
    )
    return int(marked), int(expected)


def _marks(plan_done: bool | None, evidence_done: bool | None, note: str | None) -> dict[str, Any]:
    """The plan marks and note to write: a None leaves the stored value as it is."""
    values: dict[str, Any] = {}
    if plan_done is not None:
        values["plan_done"] = plan_done
    if evidence_done is not None:
        values["evidence_done"] = evidence_done
    if note is not None:
        values["end_note"] = note.strip() or None
    return values


async def end(
    conn: AsyncConnection,
    session_id: UUID,
    teacher_id: UUID,
    plan_done: bool | None,
    evidence_done: bool | None,
    note: str | None,
    topic: str | None,
) -> bool:
    """End an in-progress session as its teacher. The caller checked the attendance. A topic,
    when given, becomes the session's topic (the class had no planned session)."""
    cs = ClassSession
    values = _marks(plan_done, evidence_done, note)
    if topic is not None and topic.strip():
        values["topic"] = topic.strip()
    result = await conn.execute(
        update(cs)
        .where(
            cs.id == session_id,
            cs.deleted_at.is_(None),
            cs.status == domain.SESSION_IN_PROGRESS,
        )
        .values(
            status=domain.SESSION_COMPLETED,
            actual_end_at=func.greatest(func.now(), cs.actual_start_at),
            end_source=domain.END_SOURCE_TEACHER,
            ended_by_id=teacher_id,
            **values,
        )
    )
    return result.rowcount > 0


async def set_plan_progress(
    conn: AsyncConnection,
    session_id: UUID,
    plan_done: bool | None,
    evidence_done: bool | None,
    note: str | None,
) -> None:
    values = _marks(plan_done, evidence_done, note)
    if values:
        await conn.execute(
            update(ClassSession).where(ClassSession.id == session_id).values(**values)
        )


async def close_overdue(conn: AsyncConnection) -> list[dict[str, Any]]:
    """Close every session still in progress past its deadline, ended at its scheduled end (or
    its start, when it started later). Any one autoclose job closes all of them, so a session
    whose own job is missing is still closed by the next one."""
    cs = ClassSession
    result = await conn.execute(
        update(cs)
        .where(
            cs.status == domain.SESSION_IN_PROGRESS,
            cs.deleted_at.is_(None),
            func.now() > deadline(),
        )
        .values(
            status=domain.SESSION_COMPLETED,
            actual_end_at=func.greatest(cs.actual_start_at, cs.scheduled_end_at),
            end_source=domain.END_SOURCE_AUTO,
        )
        .returning(cs.id, cs.class_id)
    )
    return [dict(r) for r in result.mappings()]


async def planned_session(
    conn: AsyncConnection, class_id: UUID, session_date: date
) -> dict[str, Any] | None:
    """The session planned for this class and date: the accepted outline entry of the class's
    planned experience covering it, with its evidence. None when the date has none."""
    e, le, pe = SessionOutlineEntry, LearningExperience, PlannedEvidence
    row = await fetch_one(
        conn,
        select(
            e.id.label("entry_id"),
            e.title,
            e.topics,
            le.id.label("experience_id"),
            le.title.label("experience_title"),
            pe.id.label("evidence_id"),
            pe.name.label("evidence_name"),
            pe.kind.label("evidence_kind"),
        )
        .join(le, (le.id == e.experience_id) & le.deleted_at.is_(None))
        .outerjoin(
            pe,
            (pe.id == e.planned_evidence_id)
            & pe.deleted_at.is_(None)
            & pe.accepted_at.is_not(None),
        )
        .where(
            le.class_id == class_id,
            le.status == "planificada",
            e.class_date == session_date,
            e.deleted_at.is_(None),
            e.accepted_at.is_not(None),
        )
        .limit(1),
    )
    if row is None:
        return None
    live = (
        e.experience_id == row["experience_id"],
        e.deleted_at.is_(None),
        e.accepted_at.is_not(None),
    )
    total = await scalar(conn, select(func.count()).where(*live))
    position = await scalar(conn, select(func.count()).where(*live, e.class_date <= session_date))
    evidence = (
        {"id": row["evidence_id"], "name": row["evidence_name"], "kind": row["evidence_kind"]}
        if row["evidence_id"] is not None
        else None
    )
    return {
        "entry_id": row["entry_id"],
        "title": row["title"],
        "topics": row["topics"],
        "experience_id": row["experience_id"],
        "experience_title": row["experience_title"],
        "position": int(position),
        "total": int(total),
        "evidence": evidence,
    }


async def experience_on(
    conn: AsyncConnection, class_id: UUID, session_date: date
) -> dict[str, Any] | None:
    """The class's experience whose range covers the date, planned or still a draft: where a
    session for that date is planned. None when no experience covers it."""
    le = LearningExperience
    row = await fetch_one(
        conn,
        select(le.id, le.title, le.status).where(
            le.class_id == class_id,
            le.starts_on <= session_date,
            le.ends_on >= session_date,
            le.deleted_at.is_(None),
        ),
    )
    return dict(row) if row is not None else None
