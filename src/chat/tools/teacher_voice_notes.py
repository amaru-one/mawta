"""notas_de_voz_docentes: teacher voice-note usage (who records voice notes and who has zero)
plus full unfiltered detail and transcripts when requested for a teacher or student."""

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from chat.tools import blocks, levels, resolve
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


def unconfirmed(attribution_status: str | None) -> dict[str, str]:
    """A note the name sweep has not attributed yet says so in words, with no flag to copy."""
    return {"confirmacion_alumno": UNCONFIRMED} if attribution_status == "pending" else {}


UNCONFIRMED = "pendiente de confirmar"
# Attribution statuses of a note the name sweep tied to its student.
ATTRIBUTED = ("ok", "confirmed", "reassigned")

RULE = (
    "Se consideran docentes activos y sus notas de voz registradas en el alcance indicado "
    "(año activo, periodo o últimos N días). Los docentes se listan en orden alfabético, nunca "
    "por ranking. Cuando se solicitan transcripciones o un alumno específico, se devuelven todas "
    "las notas con su transcripción completa y su periodo, en orden cronológico, salvo las que el "
    "barrido de nombres descartó por ser de otro alumno o ilegibles. Una nota marcada «pendiente "
    "de confirmar» aún no tiene confirmado a qué alumno pertenece: si la usas, avisa que no está confirmada."
)


def _fmt_dt(value: datetime | None) -> str | None:
    return value.date().isoformat() if value is not None else None


async def run(conn: AsyncConnection, args: Args) -> ToolOutcome:
    try:
        all_terms = await resolve.terms(conn)
        named = resolve.resolve_periods(all_terms, args["periodo"]) if args.get("periodo") else []
        area = (
            resolve.resolve_area(await resolve.areas(conn), args["area"])
            if args.get("area")
            else None
        )
        teacher = (
            await resolve.resolve_teacher(conn, args["docente"]) if args.get("docente") else None
        )
        student = (
            await resolve.resolve_student(conn, args["alumno"]) if args.get("alumno") else None
        )
    except Clarify as c:
        return c.outcome()

    dias: int | None = args.get("dias")
    if dias is not None and dias <= 0:
        return Clarify("El parámetro dias debe ser un número entero mayor que cero.", []).outcome()

    solo_sin_notas = bool(args.get("solo_sin_notas"))
    incluir_transcripciones = bool(args.get("incluir_transcripciones"))
    detail_mode = student is not None or incluir_transcripciones

    VN = v.voice_notes.c
    conds: list[Any] = [VN.academic_year_status == "active"]
    since = datetime.now(UTC) - timedelta(days=dias) if dias is not None else None
    if named:
        conds.append(VN.term_id.in_([t["id"] for t in named]))
    if since is not None:
        conds.append(VN.recorded_at >= since)
    if area is not None:
        conds.append(VN.subject_code == area["subject_code"])
    if teacher is not None:
        conds.append(VN.teacher_id == teacher["teacher_id"])
    if student is not None:
        conds.append(VN.student_id == student["student_id"])
    if detail_mode:
        # A note the name sweep discarded is about another student (or unreadable): never
        # attribute it to the one it was recorded on.
        conds.append(VN.attribution_status != "discarded")

    notes = await fetch_rows(
        conn,
        select(
            VN.voice_note_id,
            VN.teacher_id,
            VN.teacher,
            VN.student_id,
            VN.full_name,
            VN.section_name,
            VN.subject_name,
            VN.term_sequence,
            VN.term_name,
            VN.term_short_name,
            VN.recorded_at,
            VN.duration_ms,
            VN.transcription_status,
            VN.attribution_status,
            VN.transcript,
        )
        .where(*conds)
        .order_by(VN.recorded_at.desc(), VN.teacher, VN.full_name),
    )

    # The periods the answer covers, so the model says exactly what it read: the ones named, or
    # the periods of the active year that have started (those the last N days reach, with dias).
    if named:
        covered = named
    else:
        today = await resolve.school_today(conn)
        start = since.date() if since is not None else None
        covered = [
            t
            for t in all_terms
            if (t["starts_on"] is None or t["starts_on"] <= today)
            and (start is None or t["ends_on"] is None or t["ends_on"] >= start)
        ]
    periodos = [resolve.label(t) for t in covered]

    window_parts: list[str] = []
    if named:
        window_parts.append(" y ".join(str(t["name"]) for t in named))
    if dias is not None:
        window_parts.append(f"últimos {dias} días")
    period_label = " · ".join(window_parts) if window_parts else "año activo"

    alcance_parts: list[str] = []
    if teacher is not None:
        alcance_parts.append(str(teacher["teacher"]))
    if student is not None:
        alcance_parts.append(str(student["full_name"]))
    if area is not None:
        alcance_parts.append(str(area["subject_name"]))
    alcance = " · ".join(alcance_parts) if alcance_parts else "todo el colegio"

    total_duration_min = round(sum(int(n["duration_ms"] or 0) for n in notes) / 60000.0, 1)

    if detail_mode:
        if not notes:
            return ToolOutcome(
                result={
                    "periodo": period_label,
                    "periodos": periodos,
                    "alcance": alcance,
                    "sin_datos": f"No hay notas de voz registradas para {alcance} en {period_label}.",
                }
            )
        notes = sorted(notes, key=lambda n: (n["term_sequence"] or 0, n["recorded_at"]))
        detail_rows = [
            {
                "periodo": n["term_short_name"] or n["term_name"] or "sin periodo",
                "fecha": _fmt_dt(n["recorded_at"]),
                "docente": n["teacher"],
                "alumno": n["full_name"],
                "seccion": n["section_name"],
                "area": n["subject_name"],
                "duracion_seg": round(int(n["duration_ms"] or 0) / 1000.0, 1),
                "estado_transcripcion": n["transcription_status"],
                **unconfirmed(n["attribution_status"]),
                "transcripcion": n["transcript"],
            }
            for n in notes
        ]
        # Every period named counts, with 0 when it has no notes: the model must not read a
        # missing period as one it did not look at.
        by_period: dict[str, int] = {resolve.label(t): 0 for t in named}
        for r in detail_rows:
            by_period[r["periodo"]] = by_period.get(r["periodo"], 0) + 1
        result: dict[str, Any] = {
            "periodo": period_label,
            "periodos": periodos,
            "alcance": alcance,
            "modo": "detalle",
            "regla": RULE,
            "totales": {
                "total_notas": len(notes),
                "duracion_total_min": total_duration_min,
                "notas_por_periodo": by_period,
            },
            **rows_for_model(detail_rows),
        }
        table = blocks.table(
            f"Notas de voz: {alcance}",
            [
                "Periodo",
                "Fecha",
                "Docente",
                "Alumno",
                "Sección",
                "Área",
                "Duración (s)",
                "Transcripción",
            ],
            [
                [
                    r["periodo"],
                    r["fecha"] or "—",
                    r["docente"],
                    r["alumno"],
                    r["seccion"],
                    r["area"],
                    r["duracion_seg"],
                    r["transcripcion"] or "—",
                ]
                for r in detail_rows
            ],
            f"{period_label} · {alcance}. {len(notes)} notas de voz ({total_duration_min} min).",
        )
        return outcome_with_blocks(result, args, table)

    # Summary mode: cross active teachers with their voice notes in the window.
    TA = v.teacher_activity.c
    teacher_rows = await fetch_rows(
        conn,
        select(TA.teacher_id, TA.teacher, TA.status, TA.classes_count, TA.subjects)
        .where(TA.status == "active")
        .order_by(TA.teacher),
    )
    if teacher is not None:
        pool = [teacher]
    elif area is not None:
        area_name = area["subject_name"]
        note_teacher_ids = {n["teacher_id"] for n in notes}
        pool = [
            t
            for t in teacher_rows
            if area_name in (t["subjects"] or []) or t["teacher_id"] in note_teacher_ids
        ]
    else:
        pool = teacher_rows

    if not pool:
        return ToolOutcome(
            result={
                "periodo": period_label,
                "periodos": periodos,
                "alcance": alcance,
                "sin_datos": f"No hay docentes activos en {alcance}.",
            }
        )

    notes_by_teacher: dict[Any, list[dict[str, Any]]] = {}
    for n in notes:
        notes_by_teacher.setdefault(n["teacher_id"], []).append(n)

    all_attributed = sum(1 for n in notes if n["attribution_status"] in ATTRIBUTED)
    all_pending = sum(1 for n in notes if n["attribution_status"] == "pending")
    summary_rows: list[dict[str, Any]] = []
    without_notes: list[str] = []
    with_notes_count = 0
    for t in pool:
        t_notes = notes_by_teacher.get(t["teacher_id"], [])
        count = len(t_notes)
        if count > 0:
            with_notes_count += 1
        else:
            without_notes.append(str(t["teacher"]))
        if solo_sin_notas and count > 0:
            continue
        last_at = max(
            (n["recorded_at"] for n in t_notes if n["recorded_at"] is not None), default=None
        )
        dur_min = round(sum(int(n["duration_ms"] or 0) for n in t_notes) / 60000.0, 1)
        attributed = sum(1 for n in t_notes if n["attribution_status"] in ATTRIBUTED)
        pending_attr = sum(1 for n in t_notes if n["attribution_status"] == "pending")
        summary_rows.append(
            {
                "docente": t["teacher"],
                "clases": int(t["classes_count"] or 0),
                "areas": list(t["subjects"] or []),
                "notas_de_voz": count,
                "duracion_min": dur_min,
                "atribuidas": attributed,
                "pendientes_atribucion": pending_attr,
                "ultima_nota": _fmt_dt(last_at),
            }
        )

    result = {
        "periodo": period_label,
        "periodos": periodos,
        "alcance": alcance,
        "modo": "resumen",
        "solo_sin_notas": solo_sin_notas,
        "regla": RULE,
        "totales": {
            "docentes": len(pool),
            "docentes_con_notas": with_notes_count,
            "docentes_sin_notas": len(without_notes),
            "total_notas": len(notes),
            "duracion_total_min": total_duration_min,
            # Summed here so the model never adds up the teachers' rows.
            "notas_atribuidas": all_attributed,
            "porcentaje_atribuidas": levels.percent(all_attributed, len(notes)),
            "notas_pendientes_atribucion": all_pending,
            "porcentaje_pendientes_atribucion": levels.percent(all_pending, len(notes)),
        },
        "lista_sin_notas": without_notes,
        **rows_for_model(summary_rows),
    }
    table = blocks.table(
        f"Notas de voz por docente: {period_label}",
        ["Docente", "Clases", "Notas", "Duración (min)", "Última nota"],
        [
            [
                r["docente"],
                r["clases"],
                r["notas_de_voz"],
                r["duracion_min"],
                r["ultima_nota"] or "Sin notas",
            ]
            for r in summary_rows
        ],
        f"{period_label} · {alcance}. {with_notes_count} de {len(pool)} docentes con notas de voz "
        f"({len(without_notes)} sin notas; {len(notes)} notas en total).",
    )
    return outcome_with_blocks(result, args, table if summary_rows else None)


TOOL = Tool(
    name="notas_de_voz_docentes",
    description=(
        "Reports which teachers record voice notes and which teachers have zero voice notes "
        "(solo_sin_notas=true), in the active year, one or several periods, or the last N days "
        "(dias). With incluir_transcripciones=true or alumno=<name>, returns the individual voice "
        "notes with their full transcripts and student names."
    ),
    status="Consultando notas de voz de docentes…",
    params={
        "docente": Param(resolve.DOCENTE_HINT),
        "alumno": Param(
            "Student name or surname, only when asking for voice notes about one student."
        ),
        "periodo": Param(
            'One or several periods, only when the director named them ("actual", "último '
            'cerrado", a name, or several joined with "y"): every note carries its period and the '
            "result lists the periods it read. Empty = active year (or last N days if dias is "
            "set)."
        ),
        "dias": Param(
            "Last N days to inspect (e.g. 7, 14, 30), only when the director asked for a recent "
            "window.",
            kind="integer",
        ),
        "area": Param(resolve.AREA_HINT),
        "solo_sin_notas": Param(
            "true to return only active teachers with zero voice notes in the window.",
            kind="boolean",
        ),
        "incluir_transcripciones": Param(
            "true to return individual voice notes with full transcripts instead of per-teacher "
            "counts.",
            kind="boolean",
        ),
        "mostrar_bloque": MOSTRAR_BLOQUE,
    },
    run=run,
    topic=(
        "notas de voz de los docentes (quién registra y quién no deja notas de voz, volumen y "
        "transcripciones completas por docente o alumno)"
    ),
)
