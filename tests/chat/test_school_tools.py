"""Integration tests for the Phase 2B school-wide tools: avance_de_planificacion,
cobertura_de_evaluaciones, estado_de_conclusiones and asistencia."""

import datetime as dt
from typing import Any
from uuid import UUID as U

import pytest
from sqlalchemy import Connection, insert, text

from chat.tools import ToolOutcome, run_tool
from chat.tools.levels import completion_percent
from db import Database, RequestCtx
from mawta_schema.tables import (
    AttendanceRecord,
    DescriptiveConclusion,
    ExperienceCompetency,
    LearningExperience,
    PlannedEvidence,
)
from tests import fixtures, fixtures_levels
from tests.chat.conftest import ANA
from tests.conftest import FX, migrated_database

EXP_ID = U("b0000000-0000-4000-8000-000000000001")
PE_ACCEPTED_ID = U("b0000000-0000-4000-8000-000000000002")
PE_PENDING_ID = U("b0000000-0000-4000-8000-000000000003")


def _load_school_extras(conn: Connection) -> None:
    """Seed planning, descriptive conclusions and attendance on top of Cristo Rey."""
    # Find Bimestre II and III dates + class/competency/session/student ids from fixtures.
    b2 = (
        conn.execute(text("select id, starts_on, ends_on from terms where short_name = 'B-II'"))
        .mappings()
        .one()
    )
    b3 = conn.execute(text("select id from terms where short_name = 'B-III'")).mappings().one()
    # One learning experience in Quispe's 5to B Matemática class during Bimestre II.
    conn.execute(
        insert(LearningExperience),
        [
            {
                "id": EXP_ID,
                "class_id": FX.class_mat_5b,
                "academic_year_id": FX.year_a,
                "term_id": b2["id"],
                "title": "Feria de fracciones",
                "idea_text": "Calcular presupuestos para la feria escolar.",
                "starts_on": b2["starts_on"],
                "ends_on": b2["starts_on"] + dt.timedelta(days=14),
                "status": "planificada",
            }
        ],
    )
    conn.execute(
        insert(ExperienceCompetency),
        [{"experience_id": EXP_ID, "competency_id": FX.competency_c1}],
    )
    conn.execute(
        insert(PlannedEvidence),
        [
            {
                "id": PE_ACCEPTED_ID,
                "experience_id": EXP_ID,
                "name": "Presupuesto grupal",
                "kind": "produccion",
                "value_scale": "numeric",
                "max_score": 20,
                "proposed_by": "teacher",
                "accepted_at": dt.datetime(2026, 6, 1, tzinfo=dt.UTC),
            },
            {
                "id": PE_PENDING_ID,
                "experience_id": EXP_ID,
                "name": "Exposición de resultados",
                "kind": "actuacion",
                "value_scale": "ordinal",
                "max_score": None,
                "proposed_by": "mawta",
                "accepted_at": None,
            },
        ],
    )

    # Descriptive conclusions in Bimestre III: one final and one draft for students with C.
    c_levels = (
        conn.execute(
            text(
                "select l.student_id, l.competency_id, l.class_id "
                "from competency_term_levels l "
                "join grade_scale_levels sl on sl.id = l.scale_level_id "
                "where l.term_id = :t and sl.code = 'C' and l.superseded_at is null "
                "order by l.student_id, l.competency_id limit 2"
            ),
            {"t": b3["id"]},
        )
        .mappings()
        .all()
    )
    assert len(c_levels) == 2
    conn.execute(
        insert(DescriptiveConclusion),
        [
            {
                "student_id": c_levels[0]["student_id"],
                "competency_id": c_levels[0]["competency_id"],
                "academic_year_id": FX.year_a,
                "term_id": b3["id"],
                "class_id": c_levels[0]["class_id"],
                "body": "Muestra avance inicial en operaciones; practicar problemas cotidianos en casa.",
                "requirement": "level_c",
                "status": "final",
                "authored_by_id": FX.teacher_quispe,
            },
            {
                "student_id": c_levels[1]["student_id"],
                "competency_id": c_levels[1]["competency_id"],
                "academic_year_id": FX.year_a,
                "term_id": b3["id"],
                "class_id": c_levels[1]["class_id"],
                "body": "Requiere acompañamiento en lectura de consignas y resolución paso a paso.",
                "requirement": "level_c",
                "status": "draft",
                "authored_by_id": FX.teacher_quispe,
            },
        ],
    )

    # Attendance records on an existing session of Quispe's 5to B Matemática class.
    session = (
        conn.execute(
            text(
                "select id, class_id, session_date from class_sessions "
                "where class_id = :c and deleted_at is null order by session_date limit 1"
            ),
            {"c": FX.class_mat_5b},
        )
        .mappings()
        .one()
    )
    students = (
        conn.execute(
            text(
                "select student_id from section_memberships "
                "where section_id = :s and deleted_at is null order by student_id limit 4"
            ),
            {"s": FX.section_b},
        )
        .scalars()
        .all()
    )
    assert len(students) >= 4
    conn.execute(
        insert(AttendanceRecord),
        [
            {
                "session_id": session["id"],
                "student_id": students[0],
                "class_id": session["class_id"],
                "session_date": session["session_date"],
                "status": "present",
                "recorded_by_id": FX.teacher_quispe,
            },
            {
                "session_id": session["id"],
                "student_id": students[1],
                "class_id": session["class_id"],
                "session_date": session["session_date"],
                "status": "late",
                "minutes_late": 8,
                "recorded_by_id": FX.teacher_quispe,
            },
            {
                "session_id": session["id"],
                "student_id": students[2],
                "class_id": session["class_id"],
                "session_date": session["session_date"],
                "status": "absent",
                "recorded_by_id": FX.teacher_quispe,
            },
            {
                "session_id": session["id"],
                "student_id": students[3],
                "class_id": session["class_id"],
                "session_date": session["session_date"],
                "status": "justified",
                "recorded_by_id": FX.teacher_quispe,
            },
        ],
    )


@pytest.fixture(scope="module")
def school_chat_url():
    with migrated_database([fixtures.load, fixtures_levels.load, _load_school_extras]) as dbs:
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


async def test_planning_progress_counts_confirmed_drafts_and_pending_evidences(
    school_chat_url: str,
):
    silent = await call(school_chat_url, "avance_de_planificacion", {"periodo": "B-II"})
    shown = await call(school_chat_url, "avance_de_planificacion", {"periodo": "B-II"}, show=True)

    assert silent.blocks == [] and silent.result["bloque_mostrado"] is False
    assert len(shown.blocks) == 1 and shown.blocks[0]["tipo"] == "tabla"
    totals = silent.result["totales"]
    assert totals["planificadas"] == 1
    assert totals["sin_plan"] == totals["clases"] - 1
    assert totals["evidencias_planificadas"] == 2
    assert totals["evidencias_pendientes"] == 1


async def test_assessment_coverage_reports_published_evidences_and_scores(school_chat_url: str):
    out = await call(school_chat_url, "cobertura_de_evaluaciones", {"periodo": "B-II"}, show=True)

    assert out.result["periodo"] == "Bimestre II"
    assert out.result["totales"]["evidencias"] >= 1
    assert out.result["totales"]["clases_con_evidencias"] >= 1
    assert out.blocks[0]["tipo"] == "tabla"


async def test_conclusions_reports_mandatory_coverage_and_student_detail(school_chat_url: str):
    group_out = await call(
        school_chat_url, "estado_de_conclusiones", {"periodo": "B-III"}, show=True
    )
    totals = group_out.result["totales"]
    assert totals["obligatorias"] >= 2
    assert totals["completadas"] == 1
    assert totals["total_borradores"] == 1
    assert totals["pendientes"] == totals["obligatorias"] - 1
    # Progress toward closing the period: never 100 while one is still pending.
    assert totals["porcentaje_completado"] == completion_percent(1, totals["obligatorias"])
    assert 0.0 < totals["porcentaje_completado"] < 100.0
    for g in group_out.result["grupos"]:
        if g["pendientes"]:
            assert g["porcentaje_completado"] < 100.0, g["grupo"]
    assert group_out.blocks[0]["tipo"] == "tabla"

    # Single student lookup (pick Ana Alvarez or whoever got the first conclusion; verify schema)
    student_out = await call(
        school_chat_url,
        "estado_de_conclusiones",
        {"alumno": "Ana Alvarez", "periodo": "B-III"},
    )
    assert "alumno" in student_out.result


async def test_attendance_computes_rate_and_separates_justified_from_absent(school_chat_url: str):
    out = await call(
        school_chat_url,
        "asistencia",
        {"seccion": "5to B", "agrupar_por": "seccion"},
        show=True,
    )
    totals = out.result["totales"]
    assert totals["registros"] == 4
    assert totals["presentes"] == 1
    assert totals["tardanzas"] == 1
    assert totals["faltas_injustificadas"] == 1
    assert totals["justificadas"] == 1
    assert totals["porcentaje_asistencia"] == 50.0
    assert totals["alumnos_con_faltas"] == 1
    assert totals["alumnos_con_tardanzas"] == 1
    assert out.blocks[0]["tipo"] == "tabla"

    # Bad date triggers a friendly clarification
    bad_date = await call(school_chat_url, "asistencia", {"desde": "marzo"})
    assert "necesita_aclaracion" in bad_date.result
