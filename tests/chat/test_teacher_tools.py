"""Integration tests for the teacher-focused director chat tools: experiencias_y_criterios,
notas_de_voz_docentes, participacion_docentes and resolve_teacher."""

import datetime as dt
from typing import Any
from uuid import UUID as U

import pytest
from sqlalchemy import Connection, insert, text

from chat.tools import ToolOutcome, run_tool
from chat.tools.resolve import MAX_TEACHER_OPTIONS, closest_teachers, tokens
from chat.tools.teacher_activity import classify_activity
from db import Database, RequestCtx
from mawta_schema.tables import (
    AgentGeneration,
    Capability,
    EvaluationCriterion,
    EvaluationCriterionCapability,
    ExperienceCompetency,
    LearningExperience,
    VoiceNote,
)
from tests import fixtures, fixtures_levels
from tests.chat.conftest import ANA
from tests.conftest import FX, migrated_database

EXP_PLAN_ID = U("c0000000-0000-4000-8000-000000000001")
EXP_DRAFT_ID = U("c0000000-0000-4000-8000-000000000002")
CRIT_ACCEPTED_ID = U("c0000000-0000-4000-8000-000000000003")
CRIT_PENDING_ID = U("c0000000-0000-4000-8000-000000000004")
VN_RECENT_ID = U("c0000000-0000-4000-8000-000000000005")
VN_OLD_ID = U("c0000000-0000-4000-8000-000000000006")
GEN_ID = U("c0000000-0000-4000-8000-000000000007")
CAP_ID = U("c0000000-0000-4000-8000-000000000008")


def _load_teacher_extras(conn: Connection) -> None:
    """Seed experiences, criteria, voice notes and assistant generation for teacher tools."""
    now = dt.datetime.now(dt.UTC)
    b2 = (
        conn.execute(text("select id, starts_on, ends_on from terms where short_name = 'B-II'"))
        .mappings()
        .one()
    )

    conn.execute(
        insert(LearningExperience),
        [
            {
                "id": EXP_PLAN_ID,
                "class_id": FX.class_mat_5b,
                "academic_year_id": FX.year_a,
                "term_id": b2["id"],
                "title": "Presupuesto del mercado",
                "idea_text": "Resolver problemas con fracciones en compras reales.",
                "starts_on": b2["starts_on"],
                "ends_on": b2["starts_on"] + dt.timedelta(days=10),
                "status": "planificada",
                "updated_at": now - dt.timedelta(days=2),
            },
            {
                "id": EXP_DRAFT_ID,
                "class_id": FX.class_mat_5b,
                "academic_year_id": FX.year_a,
                "term_id": b2["id"],
                "title": "Taller de medidas",
                "idea_text": "Medir espacios del patio escolar.",
                "starts_on": b2["starts_on"] + dt.timedelta(days=15),
                "ends_on": b2["starts_on"] + dt.timedelta(days=25),
                "status": "borrador",
                "updated_at": now - dt.timedelta(days=1),
            },
        ],
    )
    conn.execute(
        insert(ExperienceCompetency),
        [
            {"experience_id": EXP_PLAN_ID, "competency_id": FX.competency_c1},
            {"experience_id": EXP_DRAFT_ID, "competency_id": FX.competency_c1},
        ],
    )
    conn.execute(
        insert(EvaluationCriterion),
        [
            {
                "id": CRIT_ACCEPTED_ID,
                "experience_id": EXP_PLAN_ID,
                "competency_id": FX.competency_c1,
                "description": "Explica el procedimiento usado al comparar fracciones equivalentes.",
                "proposed_by": "teacher",
                "accepted_at": now - dt.timedelta(days=2),
                "is_active": True,
            },
            {
                "id": CRIT_PENDING_ID,
                "experience_id": EXP_PLAN_ID,
                "competency_id": FX.competency_c1,
                "description": "Representa cantidades fraccionarias con material concreto.",
                "proposed_by": "mawta",
                "accepted_at": None,
                "is_active": True,
            },
        ],
    )
    conn.execute(
        insert(Capability),
        [
            {
                "id": CAP_ID,
                "competency_id": FX.competency_c1,
                "code": "CAP-T1",
                "name": "Usa estrategias y procedimientos de estimación y cálculo",
            }
        ],
    )
    conn.execute(
        insert(EvaluationCriterionCapability),
        [
            {
                "criterion_id": CRIT_ACCEPTED_ID,
                "competency_id": FX.competency_c1,
                "capability_id": CAP_ID,
            },
            {
                "criterion_id": CRIT_PENDING_ID,
                "competency_id": FX.competency_c1,
                "capability_id": CAP_ID,
            },
        ],
    )

    session = (
        conn.execute(
            text(
                "select id, class_id from class_sessions "
                "where class_id = :c and deleted_at is null order by session_date limit 1"
            ),
            {"c": FX.class_mat_5b},
        )
        .mappings()
        .one()
    )
    student = (
        conn.execute(
            text(
                "select st.id, concat_ws(' ', coalesce(st.preferred_name, st.given_name), "
                "st.paternal_surname, st.maternal_surname) as full_name "
                "from section_memberships sm join students st on st.id = sm.student_id "
                "where sm.section_id = :s and sm.deleted_at is null "
                "order by st.paternal_surname, st.given_name limit 1"
            ),
            {"s": FX.section_b},
        )
        .mappings()
        .one()
    )
    conn.execute(
        insert(VoiceNote),
        [
            {
                "id": VN_RECENT_ID,
                "session_id": session["id"],
                "student_id": student["id"],
                "class_id": session["class_id"],
                "teacher_id": FX.teacher_quispe,
                "recorded_at": now - dt.timedelta(days=2),
                "duration_ms": 45000,
                "transcription_status": "completed",
                "attribution_status": "ok",
                "transcript": f"{student['full_name']} explicó con claridad el reparto de fracciones.",
                "transcript_redacted": "[ESTUDIANTE] explicó con claridad el reparto de fracciones.",
            },
            {
                "id": VN_OLD_ID,
                "session_id": session["id"],
                "student_id": student["id"],
                "class_id": session["class_id"],
                "teacher_id": FX.teacher_quispe,
                "recorded_at": now - dt.timedelta(days=20),
                "duration_ms": 15000,
                "transcription_status": "completed",
                "attribution_status": "pending",
                "transcript": f"{student['full_name']} pidió apoyo en la segunda guía.",
                "transcript_redacted": None,
            },
        ],
    )
    conn.execute(
        insert(AgentGeneration),
        [
            {
                "id": GEN_ID,
                "agent": "planning",
                "kind": "criteria",
                "class_id": FX.class_mat_5b,
                "experience_id": EXP_PLAN_ID,
                "requested_by": FX.teacher_quispe,
                "target_key": f"exp:{EXP_PLAN_ID}:criteria:{FX.competency_c1}",
                "status": "completed",
                "result": {"criteria_ids": [str(CRIT_PENDING_ID)]},
                "finished_at": now - dt.timedelta(days=2),
                "created_at": now - dt.timedelta(days=2),
            }
        ],
    )


@pytest.fixture(scope="module")
def teacher_chat_url():
    with migrated_database([fixtures.load, fixtures_levels.load, _load_teacher_extras]) as dbs:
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


async def test_experiences_and_criteria_reports_counts_and_pending_filter(teacher_chat_url: str):
    out = await call(
        teacher_chat_url,
        "experiencias_y_criterios",
        {"docente": "profesor Quispe", "periodo": "B-II"},
        show=True,
    )
    totals = out.result["totales"]
    assert totals["experiencias"] == 2
    assert totals["planificadas"] == 1
    assert totals["borradores"] == 1
    assert totals["criterios_total"] == 2
    assert totals["criterios_aceptados"] == 1
    assert totals["criterios_pendientes"] == 1
    assert totals["criterios_de_mawta"] == 1
    assert totals["criterios_del_docente"] == 1
    assert any("fracciones equivalentes" in c["descripcion"] for c in out.result["criterios"])
    assert len(out.blocks) == 1 and out.blocks[0]["tipo"] == "tabla"

    pending = await call(
        teacher_chat_url,
        "experiencias_y_criterios",
        {"docente": "Quispe", "periodo": "B-II", "solo_pendientes": True},
    )
    assert pending.result["totales"]["criterios_total"] == 1
    assert pending.result["criterios"][0]["aceptado"] is False
    assert pending.result["criterios"][0]["propuesto_por"] == "mawta"


async def test_teacher_voice_notes_finds_zero_note_teachers_and_unfiltered_transcripts(
    teacher_chat_url: str,
):
    summary = await call(teacher_chat_url, "notas_de_voz_docentes", {}, show=True)
    totals = summary.result["totales"]
    assert totals["docentes_con_notas"] == 1
    assert totals["docentes_sin_notas"] >= 1
    assert totals["total_notas"] == 2
    assert totals["duracion_total_min"] == 1.0
    assert any("Rojas" in name for name in summary.result["lista_sin_notas"])
    assert summary.blocks[0]["tipo"] == "tabla"

    only_zero = await call(teacher_chat_url, "notas_de_voz_docentes", {"solo_sin_notas": True})
    assert all(r["notas_de_voz"] == 0 for r in only_zero.result["filas"])
    assert any("Rojas" in r["docente"] for r in only_zero.result["filas"])
    assert not any("Quispe" in r["docente"] for r in only_zero.result["filas"])

    recent = await call(teacher_chat_url, "notas_de_voz_docentes", {"dias": 7})
    assert recent.result["totales"]["total_notas"] == 1

    # Detail mode exposes raw unfiltered transcript (including student full name).
    detail = await call(
        teacher_chat_url,
        "notas_de_voz_docentes",
        {"docente": "Quispe", "incluir_transcripciones": True},
        show=True,
    )
    assert detail.result["modo"] == "detalle"
    assert detail.result["totales"]["total_notas"] == 2
    transcripts = [r["transcripcion"] for r in detail.result["filas"]]
    assert any("explicó con claridad el reparto de fracciones" in (t or "") for t in transcripts)
    assert all("[ESTUDIANTE]" not in (t or "") for t in transcripts)
    assert detail.blocks[0]["tipo"] == "tabla"


async def test_teacher_activity_classifies_active_and_inactive_teachers(teacher_chat_url: str):
    out = await call(teacher_chat_url, "participacion_docentes", {}, show=True)
    rows = {r["docente"]: r for r in out.result["filas"]}
    quispe = next(v for k, v in rows.items() if "Quispe" in k)
    rojas = next(v for k, v in rows.items() if "Rojas" in k)

    assert quispe["nivel_actividad"] == "activa"
    assert quispe["experiencias_planificadas"] == 1
    assert quispe["experiencias_borrador"] == 1
    assert quispe["criterios_aceptados"] == 1
    assert quispe["criterios_pendientes"] == 1
    assert quispe["notas_de_voz"] == 2
    assert quispe["usos_asistente"] == 1
    assert rojas["nivel_actividad"] == "sin_actividad"
    assert rojas["notas_de_voz"] == 0
    assert out.blocks[0]["tipo"] == "tabla"

    low_only = await call(teacher_chat_url, "participacion_docentes", {"solo_baja_actividad": True})
    low_names = [r["docente"] for r in low_only.result["filas"]]
    assert any("Rojas" in n for n in low_names)
    assert not any("Quispe" in n for n in low_names)


async def test_unknown_teacher_returns_clarification_with_options(teacher_chat_url: str):
    # Nothing close: a bounded alphabetical list, and the message says it is not the closest.
    for name in ("Zeta Inexistente", "profesor Zúñiga"):
        out = await call(teacher_chat_url, "participacion_docentes", {"docente": name})
        assert "ni un nombre parecido" in out.result["necesita_aclaracion"], name
        assert out.result["opciones"] == ["Janice Quispe", "Marco Rojas"], name


def test_the_unknown_teacher_message_gives_the_count_left_out():
    # The model copies «quedan 35 más» instead of working out 43 − 8 (acl-docente-inexistente).
    from chat.tools.resolve import no_close_teacher_message

    many = no_close_teacher_message("Zúñiga", 8, 43)
    assert "primeros 8 de 43" in many and "(quedan 35 más)" in many
    assert "quedan" not in no_close_teacher_message("Zúñiga", 2, 2)


async def test_misspelled_teacher_offers_the_closest_names(teacher_chat_url: str):
    for typo, expected in (("Qispe", "Janice Quispe"), ("profesor Rojaz", "Marco Rojas")):
        out = await call(teacher_chat_url, "experiencias_y_criterios", {"docente": typo})
        assert "más parecidos" in out.result["necesita_aclaracion"], typo
        assert out.result["opciones"] == [expected], typo


async def test_teacher_without_a_name_asks_which_without_listing_the_staff(teacher_chat_url: str):
    out = await call(teacher_chat_url, "notas_de_voz_docentes", {"docente": "x"})
    assert out.result["necesita_aclaracion"].startswith("¿De qué docente?")
    assert out.result["opciones"] == []


def test_closest_teachers_caps_the_options_and_orders_them_by_closeness():
    staff = [f"Docente{chr(97 + i)} Zuñigo" for i in range(12)] + [
        "Carla Zúñiga Pérez",
        "Ana Suniaga",
        "Marco Rojas",
    ]
    close = closest_teachers(staff, tokens("Zúñiga"))
    assert len(close) == MAX_TEACHER_OPTIONS
    assert close[0] == "Carla Zúñiga Pérez"  # the exact surname first, accents ignored
    assert "Marco Rojas" not in close
    assert close == closest_teachers(list(reversed(staff)), tokens("zuniga"))  # stable order
    assert closest_teachers(staff, tokens("Fernández")) == []


def test_classify_activity_branches():
    now = dt.datetime.now(dt.UTC)
    cutoff = now - dt.timedelta(days=30)
    base: dict[str, Any] = {
        "classes_count": 2,
        "experiences_total": 0,
        "experiences_confirmed": 0,
        "assessments_count": 0,
        "scores_recorded": 0,
        "voice_notes_count": 0,
        "sessions_started": 0,
        "attendance_sessions": 0,
        "conclusions_final": 0,
        "conclusions_draft": 0,
        "agent_generations_count": 0,
        "last_activity_at": now - dt.timedelta(days=1),
    }
    assert classify_activity(base, cutoff=cutoff) == "sin_actividad"
    assert (
        classify_activity(
            {
                **base,
                "experiences_total": 1,
                "experiences_confirmed": 1,
                "last_activity_at": now - dt.timedelta(days=45),
            },
            cutoff=cutoff,
        )
        == "sin_actividad"
    )
    assert classify_activity({**base, "assessments_count": 1}, cutoff=cutoff) == "baja"
    assert (
        classify_activity(
            {**base, "experiences_total": 1, "experiences_confirmed": 1, "voice_notes_count": 1},
            cutoff=cutoff,
        )
        == "activa"
    )
