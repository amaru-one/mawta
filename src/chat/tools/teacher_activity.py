"""participacion_docentes: objective overview of each teacher's operational participation in
Mawta (planning, criteria, assessments, scores, voice notes, sessions, conclusions, assistant use,
and last login/activity)."""

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from chat.tools import blocks, resolve
from chat.tools.base import (
    MOSTRAR_BLOQUE,
    Args,
    Clarify,
    Param,
    Tool,
    ToolOutcome,
    fetch_rows,
    outcome_with_blocks,
    rows_for_model,
)
from mawta_schema import api_views as v

DEFAULT_INACTIVITY_DAYS = 30


def _rule_text(days: int) -> str:
    return (
        f"Clasificación operativa objetiva (ventana de {days} días para última actividad): "
        "'sin_actividad' si el docente no registra acciones en el año activo o su última actividad "
        f"fue hace más de {days} días; 'baja' si tiene clases asignadas y actividad reciente pero "
        "sin registro en al menos 2 de los 3 frentes clave (planificación confirmada, evaluaciones/"
        "calificaciones, aula/notas de voz); 'activa' en los demás casos. Los docentes se listan "
        "en orden alfabético, sin ranking."
    )


def _fmt_date(value: datetime | None) -> str | None:
    return value.date().isoformat() if value is not None else None


def classify_activity(row: dict[str, Any], *, cutoff: datetime) -> str:
    total_actions = (
        int(row["experiences_total"] or 0)
        + int(row["assessments_count"] or 0)
        + int(row["scores_recorded"] or 0)
        + int(row["voice_notes_count"] or 0)
        + int(row["sessions_started"] or 0)
        + int(row["attendance_sessions"] or 0)
        + int(row["conclusions_final"] or 0)
        + int(row["conclusions_draft"] or 0)
        + int(row["agent_generations_count"] or 0)
    )
    last_at: datetime | None = row["last_activity_at"]
    if total_actions == 0 or last_at is None or last_at < cutoff:
        return "sin_actividad"
    classes_count = int(row["classes_count"] or 0)
    if classes_count > 0:
        has_planning = int(row["experiences_confirmed"] or 0) > 0
        has_eval = int(row["assessments_count"] or 0) > 0 or int(row["scores_recorded"] or 0) > 0
        has_classroom = (
            int(row["voice_notes_count"] or 0) > 0
            or int(row["sessions_started"] or 0) > 0
            or int(row["attendance_sessions"] or 0) > 0
        )
        missing_pillars = sum(1 for ok in (has_planning, has_eval, has_classroom) if not ok)
        if missing_pillars >= 2:
            return "baja"
    return "activa"


async def run(conn: AsyncConnection, args: Args) -> ToolOutcome:
    try:
        area = (
            resolve.resolve_area(await resolve.areas(conn), args["area"])
            if args.get("area")
            else None
        )
        teacher = (
            await resolve.resolve_teacher(conn, args["docente"]) if args.get("docente") else None
        )
    except Clarify as c:
        return c.outcome()

    dias = args.get("dias_inactividad")
    if dias is None:
        dias = DEFAULT_INACTIVITY_DAYS
    elif dias <= 0:
        return Clarify(
            "El parámetro dias_inactividad debe ser un número entero mayor que cero.", []
        ).outcome()

    solo_baja = bool(args.get("solo_baja_actividad"))

    TA = v.teacher_activity.c
    conds: list[Any] = [TA.status == "active"]
    if teacher is not None:
        conds = [TA.teacher_id == teacher["teacher_id"]]

    rows = await fetch_rows(
        conn,
        select(
            TA.teacher_id,
            TA.teacher,
            TA.title,
            TA.status,
            TA.last_login_at,
            TA.classes_count,
            TA.subjects,
            TA.experiences_total,
            TA.experiences_confirmed,
            TA.experiences_draft,
            TA.criteria_accepted,
            TA.criteria_pending,
            TA.criteria_from_mawta,
            TA.assessments_count,
            TA.scores_recorded,
            TA.last_score_at,
            TA.voice_notes_count,
            TA.voice_notes_last_30d,
            TA.last_voice_note_at,
            TA.sessions_started,
            TA.attendance_sessions,
            TA.conclusions_final,
            TA.conclusions_draft,
            TA.agent_generations_count,
            TA.last_generation_at,
            TA.last_activity_at,
        )
        .where(*conds)
        .order_by(TA.teacher),
    )

    if area is not None:
        area_name = area["subject_name"]
        rows = [r for r in rows if area_name in (r["subjects"] or [])]

    alcance_parts: list[str] = []
    if teacher is not None:
        alcance_parts.append(str(teacher["teacher"]))
    if area is not None:
        alcance_parts.append(str(area["subject_name"]))
    alcance = " · ".join(alcance_parts) if alcance_parts else "todo el colegio"

    if not rows:
        return ToolOutcome(
            result={
                "alcance": alcance,
                "sin_datos": f"No hay docentes activos registrados en {alcance}.",
            }
        )

    cutoff = datetime.now(UTC) - timedelta(days=dias)
    classified: list[dict[str, Any]] = []
    counts = {"activa": 0, "baja": 0, "sin_actividad": 0}
    sin_notas = 0
    sin_experiencias = 0

    for r in rows:
        nivel = classify_activity(r, cutoff=cutoff)
        counts[nivel] += 1
        if int(r["voice_notes_count"] or 0) == 0:
            sin_notas += 1
        if int(r["experiences_total"] or 0) == 0:
            sin_experiencias += 1
        if solo_baja and nivel == "activa":
            continue
        classified.append(
            {
                "docente": r["teacher"],
                "nivel_actividad": nivel,
                "clases": int(r["classes_count"] or 0),
                "areas": list(r["subjects"] or []),
                "experiencias_planificadas": int(r["experiences_confirmed"] or 0),
                "experiencias_borrador": int(r["experiences_draft"] or 0),
                "criterios_aceptados": int(r["criteria_accepted"] or 0),
                "criterios_pendientes": int(r["criteria_pending"] or 0),
                "evidencias": int(r["assessments_count"] or 0),
                "calificaciones": int(r["scores_recorded"] or 0),
                "notas_de_voz": int(r["voice_notes_count"] or 0),
                "notas_de_voz_30d": int(r["voice_notes_last_30d"] or 0),
                "sesiones_iniciadas": int(r["sessions_started"] or 0),
                "sesiones_asistencia": int(r["attendance_sessions"] or 0),
                "conclusiones_finales": int(r["conclusions_final"] or 0),
                "conclusiones_borrador": int(r["conclusions_draft"] or 0),
                "usos_asistente": int(r["agent_generations_count"] or 0),
                "ultimo_ingreso": _fmt_date(r["last_login_at"]),
                "ultima_actividad": _fmt_date(r["last_activity_at"]),
            }
        )

    result: dict[str, Any] = {
        "periodo": "año activo",
        "alcance": alcance,
        "dias_inactividad": dias,
        "solo_baja_actividad": solo_baja,
        "regla": _rule_text(dias),
        "totales": {
            "docentes": len(rows),
            "activos": counts["activa"],
            "baja_actividad": counts["baja"],
            "sin_actividad": counts["sin_actividad"],
            "sin_notas_de_voz": sin_notas,
            "sin_experiencias": sin_experiencias,
        },
        **rows_for_model(classified),
    }
    level_labels = {
        "activa": "Activa",
        "baja": "Baja",
        "sin_actividad": "Sin actividad",
    }
    table = blocks.table(
        f"Participación docente en Mawta: {alcance}",
        [
            "Docente",
            "Nivel",
            "Clases",
            "Exp.",
            "Criterios",
            "Evid.",
            "Calif.",
            "Notas voz",
            "Última actividad",
        ],
        [
            [
                r["docente"],
                level_labels[r["nivel_actividad"]],
                r["clases"],
                r["experiencias_planificadas"] + r["experiencias_borrador"],
                r["criterios_aceptados"] + r["criterios_pendientes"],
                r["evidencias"],
                r["calificaciones"],
                r["notas_de_voz"],
                r["ultima_actividad"] or "Sin registro",
            ]
            for r in classified
        ],
        f"Año activo · {alcance}. Activos: {counts['activa']}, baja actividad: {counts['baja']}, "
        f"sin actividad (ventana {dias} días): {counts['sin_actividad']}.",
    )
    return outcome_with_blocks(result, args, table if classified else None)


TOOL = Tool(
    name="participacion_docentes",
    description=(
        "Reports each active teacher's operational participation in Mawta during the active year: "
        "classes, experiences, criteria, assessments, scores, voice notes, sessions, conclusions, "
        "assistant generations, last login and last activity date, with an objective activity "
        "level ('activa', 'baja', 'sin_actividad'). Use solo_baja_actividad=true to focus on "
        "teachers with low or no activity."
    ),
    status="Consultando participación docente en Mawta…",
    params={
        "docente": Param(resolve.DOCENTE_HINT),
        "area": Param("Área, only when the director named one. Empty = every área."),
        "dias_inactividad": Param(
            f"Inactivity window in days (default {DEFAULT_INACTIVITY_DAYS}) to flag "
            "'sin_actividad'.",
            kind="integer",
        ),
        "solo_baja_actividad": Param(
            "true to return only teachers classified as 'baja' or 'sin_actividad'.",
            kind="boolean",
        ),
        "mostrar_bloque": MOSTRAR_BLOQUE,
    },
    run=run,
    topic=(
        "participación y uso de Mawta por docente (experiencias, criterios, evaluaciones, notas "
        "de voz, asistencia, conclusiones y última actividad)"
    ),
)
