"""Integration tests for P1 tools: estado_cierre_periodo, ficha_integral_alumno,
sesiones_de_clase, seguimiento_inclusion, and SchoolContext.current_term_grades_due_on."""

import datetime as dt
from typing import Any
from uuid import UUID as U

import pytest
from sqlalchemy import Connection, insert, text

from chat import repo
from chat.prompt import build_system_prompt
from chat.tools import ToolOutcome, run_tool
from chat.tools.student_360 import max_consecutive_absences
from db import Database, RequestCtx
from mawta_schema.tables import (
    Assessment,
    AssessmentCriterion,
    AttendanceRecord,
    ClassSession,
    CompetencyExemption,
    Score,
    VoiceNote,
)
from tests import fixtures, fixtures_levels
from tests.chat.conftest import ANA
from tests.conftest import FX, migrated_database

SESS_UNMARKED_ID = U("d0000000-0000-4000-8000-000000000001")
SESS_BULK_1_ID = U("d0000000-0000-4000-8000-000000000002")
SESS_BULK_2_ID = U("d0000000-0000-4000-8000-000000000003")
EXEMPTION_ID = U("d0000000-0000-4000-8000-000000000004")
SCORE_GRADED_ID = U("d0000000-0000-4000-8000-000000000005")
SCORE_NOT_SUB_ID = U("d0000000-0000-4000-8000-000000000006")
VN_PENDING_ID = U("d0000000-0000-4000-8000-000000000007")
ASMT_OPEN_1_ID = U("d0000000-0000-4000-8000-000000000008")
ASMT_OPEN_2_ID = U("d0000000-0000-4000-8000-000000000009")
CRIT_EXISTING_ID = U("a0000000-0000-4000-8000-000000000063")


def _load_p1_extras(conn: Connection) -> None:
    """Seed grades_due_on, inclusion_support, exemptions, live scores, sessions and voice notes."""
    now = dt.datetime.now(dt.UTC)
    b3 = (
        conn.execute(text("select id, starts_on, ends_on from terms where short_name = 'B-III'"))
        .mappings()
        .one()
    )
    open_term = (
        conn.execute(
            text(
                "select id, starts_on, ends_on from terms "
                "where status = 'active' and deleted_at is null order by sequence desc limit 1"
            )
        )
        .mappings()
        .one()
    )
    conn.execute(
        text("update terms set grades_due_on = :d where id = :id"),
        {"d": dt.date(2026, 12, 10), "id": b3["id"]},
    )

    # Flag the first 5to B student (Ana Alvarez) with inclusion_support = true.
    student_id = FX.students[0]
    other_student_id = FX.students[1]
    conn.execute(
        text("update students set inclusion_support = true where id = :id"),
        {"id": student_id},
    )

    # UGEL competency exemption on another competency (or C1) for Student 360° test.
    other_comp = conn.execute(
        text(
            "select id from competencies where id <> :c and deleted_at is null "
            "order by sort_order limit 1"
        ),
        {"c": FX.competency_c1},
    ).scalar_one()
    conn.execute(
        insert(CompetencyExemption),
        [
            {
                "id": EXEMPTION_ID,
                "student_id": student_id,
                "competency_id": other_comp,
                "academic_year_id": FX.year_a,
                "reason": "Exoneración médica autorizada",
                "document_ref": "RD-UGEL-042-2026",
                "authorized_by_id": FX.teacher_quispe,
            }
        ],
    )

    # Live formative assessments & scores in the currently open term.
    conn.execute(
        insert(Assessment),
        [
            {
                "id": ASMT_OPEN_1_ID,
                "class_id": FX.class_mat_5b,
                "term_id": open_term["id"],
                "title": "Práctica de porcentajes",
                "kind": "produccion",
                "value_scale": "numeric",
                "max_score": 20,
                "status": "published",
                "published_at": now - dt.timedelta(days=5),
                "created_by_id": FX.teacher_quispe,
            },
            {
                "id": ASMT_OPEN_2_ID,
                "class_id": FX.class_mat_5b,
                "term_id": open_term["id"],
                "title": "Exposición de gráficos",
                "kind": "actuacion",
                "value_scale": "numeric",
                "max_score": 20,
                "status": "published",
                "published_at": now - dt.timedelta(days=3),
                "created_by_id": FX.teacher_quispe,
            },
        ],
    )
    conn.execute(
        insert(AssessmentCriterion),
        [
            {"assessment_id": ASMT_OPEN_1_ID, "criterion_id": CRIT_EXISTING_ID},
            {"assessment_id": ASMT_OPEN_2_ID, "criterion_id": CRIT_EXISTING_ID},
        ],
    )
    conn.execute(
        insert(Score),
        [
            {
                "id": SCORE_GRADED_ID,
                "assessment_id": ASMT_OPEN_1_ID,
                "student_id": student_id,
                "class_id": FX.class_mat_5b,
                "term_id": open_term["id"],
                "status": "graded",
                "raw_value": 15,
                "max_value": 20,
                "recorded_by_id": FX.teacher_quispe,
            },
            {
                "id": SCORE_NOT_SUB_ID,
                "assessment_id": ASMT_OPEN_2_ID,
                "student_id": student_id,
                "class_id": FX.class_mat_5b,
                "term_id": open_term["id"],
                "status": "not_submitted",
                "raw_value": None,
                "max_value": None,
                "recorded_by_id": FX.teacher_quispe,
            },
        ],
    )

    # Three sessions in B-III: 1 unmarked attendance, 1 bulk-only marked, 1 manual next day.
    d1: dt.date = b3["starts_on"] + dt.timedelta(days=5)
    d2: dt.date = b3["starts_on"] + dt.timedelta(days=6)
    d3: dt.date = b3["starts_on"] + dt.timedelta(days=7)

    def ts(day: dt.date, hour: int) -> dt.datetime:
        return dt.datetime(day.year, day.month, day.day, hour, 0, tzinfo=dt.UTC)

    conn.execute(
        insert(ClassSession),
        [
            {
                "id": SESS_UNMARKED_ID,
                "academic_year_id": FX.year_a,
                "class_id": FX.class_mat_5b,
                "term_id": b3["id"],
                "session_date": d1,
                "scheduled_start_at": ts(d1, 13),
                "scheduled_end_at": ts(d1, 14),
                "actual_end_at": ts(d1, 14),
                "actual_start_at": ts(d1, 13),
                "status": "completed",
                "topic": "Repaso de fracciones",
                "started_by_id": FX.teacher_quispe,
                "attendance_taken_at": None,
                "attendance_taken_by_id": None,
            },
            {
                "id": SESS_BULK_1_ID,
                "academic_year_id": FX.year_a,
                "class_id": FX.class_mat_5b,
                "term_id": b3["id"],
                "session_date": d2,
                "scheduled_start_at": ts(d2, 13),
                "scheduled_end_at": ts(d2, 14),
                "actual_end_at": ts(d2, 14),
                "actual_start_at": ts(d2, 13),
                "status": "completed",
                "topic": "Problemas con decimales",
                "started_by_id": FX.teacher_quispe,
                "attendance_taken_at": ts(d2, 13),
                "attendance_taken_by_id": FX.teacher_quispe,
            },
            {
                "id": SESS_BULK_2_ID,
                "academic_year_id": FX.year_a,
                "class_id": FX.class_mat_5b,
                "term_id": b3["id"],
                "session_date": d3,
                "scheduled_start_at": ts(d3, 13),
                "scheduled_end_at": ts(d3, 14),
                "actual_end_at": ts(d3, 14),
                "actual_start_at": ts(d3, 13),
                "status": "completed",
                "topic": "Evaluación formativa",
                "started_by_id": FX.teacher_quispe,
                "attendance_taken_at": ts(d3, 13),
                "attendance_taken_by_id": FX.teacher_quispe,
            },
        ],
    )
    conn.execute(
        insert(AttendanceRecord),
        [
            {
                "session_id": SESS_BULK_1_ID,
                "student_id": student_id,
                "class_id": FX.class_mat_5b,
                "session_date": d2,
                "status": "absent",
                "source": "bulk",
                "recorded_by_id": FX.teacher_quispe,
            },
            {
                "session_id": SESS_BULK_1_ID,
                "student_id": other_student_id,
                "class_id": FX.class_mat_5b,
                "session_date": d2,
                "status": "present",
                "source": "bulk",
                "recorded_by_id": FX.teacher_quispe,
            },
            {
                "session_id": SESS_BULK_2_ID,
                "student_id": student_id,
                "class_id": FX.class_mat_5b,
                "session_date": d3,
                "status": "absent",
                "source": "manual",
                "recorded_by_id": FX.teacher_quispe,
            },
            {
                "session_id": SESS_BULK_2_ID,
                "student_id": other_student_id,
                "class_id": FX.class_mat_5b,
                "session_date": d3,
                "status": "present",
                "source": "manual",
                "recorded_by_id": FX.teacher_quispe,
            },
        ],
    )
    conn.execute(
        insert(VoiceNote),
        [
            {
                "id": VN_PENDING_ID,
                "session_id": SESS_BULK_1_ID,
                "student_id": student_id,
                "class_id": FX.class_mat_5b,
                "teacher_id": FX.teacher_quispe,
                "recorded_at": now - dt.timedelta(days=1),
                "duration_ms": 30000,
                "transcription_status": "completed",
                "attribution_status": "pending",
                "transcript": "Ana Alvarez necesitó apoyo visual con la recta numérica hoy.",
                "transcript_redacted": None,
            }
        ],
    )


@pytest.fixture(scope="module")
def p1_chat_url():
    with migrated_database([fixtures.load, fixtures_levels.load, _load_p1_extras]) as dbs:
        yield dbs.app_url


async def call(
    url: str, name: str, args: dict[str, Any] | None = None, *, show: bool = False
) -> ToolOutcome:
    db = Database(url)
    payload = dict(args or {})
    if show:
        payload["mostrar_bloque"] = True
    try:
        async with db.chat_tx(RequestCtx(actor_id=ANA)) as conn:
            return await run_tool(name, payload, conn)
    finally:
        await db.close()


async def test_term_close_aggregates_deadline_and_all_five_blockers(p1_chat_url: str):
    out = await call(
        p1_chat_url,
        "estado_cierre_periodo",
        {"periodo": "B-III", "solo_con_pendientes": True},
        show=True,
    )
    assert out.result["periodo"] == "Bimestre III"
    assert out.result["fecha_limite_notas"] == "2026-12-10"
    assert isinstance(out.result["dias_restantes"], int)
    assert out.result["listo_para_cierre"] is False

    totals = out.result["totales"]
    assert totals["conclusiones_pendientes"] >= 1
    assert totals["sesiones_sin_asistencia"] >= 1
    assert totals["notas_voz_pendientes"] == 1
    assert len(out.blocks) == 1 and out.blocks[0]["tipo"] == "tabla"


async def test_student_360_combines_profile_scores_absences_exemptions_and_voice_notes(
    p1_chat_url: str,
):
    out = await call(
        p1_chat_url,
        "ficha_integral_alumno",
        {"alumno": "Ana Alvarez"},
        show=True,
    )
    perfil = out.result["perfil"]
    assert "Alvarez" in perfil["alumno"]
    assert perfil["apoyo_inclusion"] is True
    assert len(perfil["exoneraciones"]) == 1
    assert perfil["exoneraciones"][0]["documento"] == "RD-UGEL-042-2026"

    scores = out.result["valoraciones_formativas"]
    assert scores["total"] >= 2
    assert scores["valoradas"] >= 1
    assert scores["sin_entregar"] >= 1

    att = out.result["asistencia"]
    assert att["faltas_injustificadas"] == 2
    assert att["faltas_consecutivas_max"] == 2

    vn = out.result["notas_de_voz"]
    assert vn["total"] == 1
    assert "apoyo visual" in (vn["recientes"][0]["transcripcion"] or "")
    assert len(out.blocks) == 1 and out.blocks[0]["tipo"] == "tabla"


async def test_sessions_detects_unmarked_attendance_and_bulk_only_sessions(p1_chat_url: str):
    out = await call(
        p1_chat_url,
        "sesiones_de_clase",
        {"periodo": "B-III"},
        show=True,
    )
    totals = out.result["totales"]
    assert totals["programadas"] >= 3
    assert totals["asistencia_pendiente"] >= 1
    assert totals["asistencia_marcada"] >= 2
    assert totals["sesiones_solo_masivo"] >= 1
    assert out.blocks[0]["tipo"] == "tabla"

    only_pending = await call(
        p1_chat_url,
        "sesiones_de_clase",
        {"periodo": "B-III", "agrupar_por": "sesion", "solo_sin_asistencia": True},
    )
    assert len(only_pending.result["filas"]) >= 1
    assert all(r["asistencia_marcada"] is False for r in only_pending.result["filas"])


async def test_inclusion_tracks_mandatory_conclusions_and_voice_notes(p1_chat_url: str):
    out = await call(
        p1_chat_url,
        "seguimiento_inclusion",
        {"periodo": "B-III", "solo_con_pendientes": True},
        show=True,
    )
    totals = out.result["totales"]
    assert totals["estudiantes_inclusion"] == 1
    assert totals["con_conclusiones_pendientes"] == 1
    assert totals["con_niveles_C"] + totals["sin_niveles_C"] == totals["estudiantes_inclusion"]
    row = out.result["filas"][0]
    assert "Alvarez" in row["alumno"]
    assert row["conclusiones_pendientes"] >= 1
    assert row["notas_de_voz"] == 1
    assert out.blocks[0]["tipo"] == "tabla"


async def test_school_context_includes_grades_due_on_when_current_term_has_deadline(
    p1_chat_url: str,
):
    db = Database(p1_chat_url, pool_size=1)
    try:
        async with db.chat_tx(RequestCtx(actor_id=ANA, role="director")) as conn:
            ctx = await repo.school_context(conn)
    finally:
        await db.close()
    prompt = build_system_prompt(ctx)
    assert "Calendar reference" in prompt
    if ctx.current_term_grades_due_on is not None:
        assert f"Grades due on: {ctx.current_term_grades_due_on.isoformat()}." in prompt


def test_max_consecutive_absences_helper():
    recs = [
        {"session_date": dt.date(2026, 9, 1), "status": "present"},
        {"session_date": dt.date(2026, 9, 2), "status": "absent"},
        {"session_date": dt.date(2026, 9, 3), "status": "absent"},
        {"session_date": dt.date(2026, 9, 4), "status": "late"},
        {"session_date": dt.date(2026, 9, 5), "status": "absent"},
        {"session_date": dt.date(2026, 9, 5), "status": "present"},
    ]
    streak, dates = max_consecutive_absences(recs)
    assert streak == 2
    assert dates == ["2026-09-02", "2026-09-03"]
