"""ficha_integral_alumno: single-call Student 360° dossier combining profile, inclusion_support,
UGEL exemptions, cross-period CNEB levels, live formative assessment scores, attendance &
consecutive absence streaks, descriptive conclusions, and recent unfiltered voice notes."""

from datetime import date
from decimal import Decimal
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
    shown,
)
from mawta_schema import api_views as v

RULE = (
    "Ficha integral de un estudiante en el año activo: combina niveles oficiales por periodo, "
    "valoraciones formativas vigentes en evidencias (que informan el juicio docente pero no son "
    "niveles oficiales), asistencia con racha máxima de faltas injustificadas consecutivas, "
    "conclusiones descriptivas, exoneraciones UGEL y notas de voz sin filtros."
)
MAX_SCORES = 30
MAX_VOICE_NOTES = 15


def _fmt_num(value: Decimal | float | int | None) -> str:
    if value is None:
        return "—"
    f = float(value)
    return str(int(f)) if f.is_integer() else f"{f:.1f}"


def max_consecutive_absences(records: list[dict[str, Any]]) -> tuple[int, list[str]]:
    """Longest streak of consecutive school days with unexcused absence ('absent') and no
    present/late mark on that day, plus the latest absent dates."""
    by_day: dict[date, set[str]] = {}
    for r in records:
        d: date | None = r["session_date"]
        if d is not None:
            by_day.setdefault(d, set()).add(str(r["status"]))
    max_streak = 0
    current = 0
    absent_days: list[date] = []
    for d in sorted(by_day):
        statuses = by_day[d]
        is_absent_day = "absent" in statuses and not (statuses & {"present", "late"})
        if is_absent_day:
            current += 1
            absent_days.append(d)
            if current > max_streak:
                max_streak = current
        else:
            current = 0
    return max_streak, [d.isoformat() for d in absent_days[-5:]]


async def run(conn: AsyncConnection, args: Args) -> ToolOutcome:
    try:
        if not args.get("alumno"):
            raise Clarify("¿De qué alumno? Escribe su nombre o sus apellidos.", [])
        student = await resolve.resolve_student(conn, args["alumno"])
        all_terms = await resolve.terms(conn)
        term = resolve.resolve_active_term(all_terms, args.get("periodo")) if all_terms else None
    except Clarify as c:
        return c.outcome()

    sid = student["student_id"]

    # 1. UGEL exemptions
    EX = v.exemptions.c
    exemption_rows = await fetch_rows(
        conn,
        select(EX.subject_name, EX.competency_code, EX.competency_name, EX.reason, EX.document_ref)
        .where(EX.student_id == sid, EX.academic_year_status == "active")
        .order_by(EX.subject_order, EX.competency_code),
    )

    # 2. Cross-period CNEB levels + consecutive C streaks
    L = v.levels.c
    level_rows = await fetch_rows(
        conn,
        select(
            L.term_sequence,
            L.term_name,
            L.term_short_name,
            L.subject_name,
            L.subject_order,
            L.competency_code,
            L.competency_name,
            L.level,
        )
        .where(L.student_id == sid, L.academic_year_status == "active")
        .order_by(L.subject_order, L.competency_order, L.term_sequence),
    )

    levels_by_term: dict[str, dict[str, int]] = {}
    comp_history: dict[tuple[str, str, str], list[tuple[int, str]]] = {}
    latest_level_by_area: dict[str, tuple[int, str]] = {}
    for r in level_rows:
        t_label = str(r["term_short_name"] or r["term_name"])
        counts = levels_by_term.setdefault(t_label, {"AD": 0, "A": 0, "B": 0, "C": 0})
        lv = str(r["level"])
        if lv in counts:
            counts[lv] += 1
        comp_key = (str(r["subject_name"]), str(r["competency_code"]), str(r["competency_name"]))
        comp_history.setdefault(comp_key, []).append((int(r["term_sequence"]), lv))
        prev = latest_level_by_area.get(str(r["subject_name"]))
        seq = int(r["term_sequence"])
        if prev is None or seq >= prev[0]:
            latest_level_by_area[str(r["subject_name"])] = (seq, lv)

    risk_competencies: list[dict[str, Any]] = []
    for (subj, code, name), seq_levels in comp_history.items():
        seq_levels.sort(key=lambda x: x[0])
        streak = 0
        max_c_streak = 0
        prev_seq: int | None = None
        for seq, lv in seq_levels:
            if lv == "C" and (prev_seq is None or seq == prev_seq + 1):
                streak += 1
            elif lv == "C":
                streak = 1
            else:
                streak = 0
            prev_seq = seq
            if streak > max_c_streak:
                max_c_streak = streak
        if max_c_streak >= 2:
            risk_competencies.append(
                {
                    "area": subj,
                    "competencia": f"{code} · {name}",
                    "periodos_consecutivos_en_C": max_c_streak,
                }
            )

    # 3. Live formative assessment scores (current/selected term, fallback to active year)
    SC = v.scores.c

    async def load_scores(term_filter: dict[str, Any] | None) -> list[dict[str, Any]]:
        conds: list[Any] = [SC.student_id == sid, SC.academic_year_status == "active"]
        if term_filter is not None:
            conds.append(SC.term_id == term_filter["id"])
        return await fetch_rows(
            conn,
            select(
                SC.term_name,
                SC.subject_name,
                SC.assessment_title,
                SC.assessment_kind,
                SC.value_scale,
                SC.status,
                SC.raw_value,
                SC.max_value,
                SC.scale_level,
                SC.feedback,
                SC.recorded_at,
            )
            .where(*conds)
            .order_by(SC.recorded_at.desc(), SC.subject_order),
        )

    score_rows = await load_scores(term)
    scores_scope = term["name"] if term else "año activo"
    if not score_rows and term is not None and not args.get("periodo"):
        score_rows = await load_scores(None)
        if score_rows:
            scores_scope = "año activo"

    scores_summary = {
        "alcance": scores_scope,
        "total": len(score_rows),
        "valoradas": sum(1 for s in score_rows if s["status"] == "graded"),
        "sin_entregar": sum(1 for s in score_rows if s["status"] == "not_submitted"),
        "ausentes": sum(1 for s in score_rows if s["status"] == "absent"),
        "detalle": [
            {
                "area": s["subject_name"],
                "evidencia": s["assessment_title"],
                "estado": s["status"],
                "valor": (
                    s["scale_level"]
                    if s["value_scale"] == "ordinal" and s["status"] == "graded"
                    else f"{_fmt_num(s['raw_value'])}/{_fmt_num(s['max_value'])}"
                    if s["status"] == "graded"
                    else s["status"]
                ),
                "comentario": s["feedback"],
                "fecha": s["recorded_at"].date().isoformat() if s["recorded_at"] else None,
            }
            for s in score_rows[:MAX_SCORES]
        ],
    }

    # 4. Attendance + consecutive unexcused absence streak
    AR = v.attendance.c

    async def load_attendance(term_filter: dict[str, Any] | None) -> list[dict[str, Any]]:
        conds: list[Any] = [AR.student_id == sid, AR.academic_year_status == "active"]
        if term_filter is not None:
            conds.append(AR.term_id == term_filter["id"])
        return await fetch_rows(
            conn,
            select(AR.session_date, AR.status, AR.minutes_late)
            .where(*conds)
            .order_by(AR.session_date),
        )

    att_rows = await load_attendance(term)
    att_scope = term["name"] if term else "año activo"
    if not att_rows and term is not None and not args.get("periodo"):
        att_rows = await load_attendance(None)
        if att_rows:
            att_scope = "año activo"

    pres = sum(1 for a in att_rows if a["status"] == "present")
    late = sum(1 for a in att_rows if a["status"] == "late")
    absent = sum(1 for a in att_rows if a["status"] == "absent")
    justified = sum(1 for a in att_rows if a["status"] in ("excused", "justified"))
    max_abs_streak, recent_absent_dates = max_consecutive_absences(att_rows)
    attendance_summary: dict[str, Any] = {
        "alcance": att_scope,
        "registros": len(att_rows),
        "porcentaje_asistencia": levels.percent(pres + late, len(att_rows)) if att_rows else None,
        "presentes": pres,
        "tardanzas": late,
        "faltas_injustificadas": absent,
        "justificadas": justified,
        "faltas_consecutivas_max": max_abs_streak,
        "fechas_faltas_recientes": recent_absent_dates,
    }

    # 5. Descriptive conclusions
    DC = v.conclusions.c
    conc_rows = await fetch_rows(
        conn,
        select(
            DC.term_name,
            DC.subject_name,
            DC.competency_code,
            DC.requirement,
            DC.status,
            DC.body,
        )
        .where(DC.student_id == sid, DC.academic_year_status == "active")
        .order_by(DC.term_sequence.desc(), DC.subject_order, DC.competency_order),
    )

    # 6. Recent unfiltered voice notes
    VN = v.voice_notes.c
    vn_rows = await fetch_rows(
        conn,
        select(VN.recorded_at, VN.teacher, VN.subject_name, VN.transcript, VN.attribution_status)
        .where(VN.student_id == sid, VN.academic_year_status == "active")
        .order_by(VN.recorded_at.desc()),
    )

    # Build per-area rollup table for the director block
    areas_seen = sorted(
        {
            *(str(r["subject_name"]) for r in level_rows),
            *(str(s["subject_name"]) for s in score_rows),
            *(str(c["subject_name"]) for c in conc_rows),
            *(str(vn["subject_name"]) for vn in vn_rows),
        }
    )
    area_table_rows: list[list[Any]] = []
    for area_name in areas_seen:
        last_lv = latest_level_by_area.get(area_name)
        area_scores = [s for s in score_rows if s["subject_name"] == area_name]
        graded_cnt = sum(1 for s in area_scores if s["status"] == "graded")
        not_sub_cnt = sum(1 for s in area_scores if s["status"] == "not_submitted")
        vn_cnt = sum(1 for vn in vn_rows if vn["subject_name"] == area_name)
        area_concs = [c for c in conc_rows if c["subject_name"] == area_name]
        conc_label = (
            f"{sum(1 for c in area_concs if c['status'] == 'final')} final"
            + (
                f", {sum(1 for c in area_concs if c['status'] != 'final')} borrador"
                if any(c["status"] != "final" for c in area_concs)
                else ""
            )
            if area_concs
            else "—"
        )
        area_table_rows.append(
            [
                area_name,
                last_lv[1] if last_lv else "Sin nivel",
                graded_cnt,
                not_sub_cnt,
                vn_cnt,
                conc_label,
            ]
        )

    period_label = term["name"] if term else "año activo"
    result: dict[str, Any] = {
        "periodo": period_label,
        "regla": RULE,
        "perfil": {
            "alumno": student["full_name"],
            "grado": student["grade_long"],
            "seccion": student["section_name"],
            "matriculado_desde": student["joined_on"].isoformat(),
            "apoyo_inclusion": bool(student["inclusion_support"]),
            "exoneraciones": [
                {
                    "area": ex["subject_name"],
                    "competencia": f"{ex['competency_code']} · {ex['competency_name']}",
                    "motivo": ex["reason"],
                    "documento": ex["document_ref"],
                }
                for ex in exemption_rows
            ],
        },
        "niveles_por_periodo": levels_by_term,
        "competencias_en_riesgo": risk_competencies,
        "valoraciones_formativas": scores_summary,
        "asistencia": attendance_summary,
        "conclusiones": {
            "finales": sum(1 for c in conc_rows if c["status"] == "final"),
            "borradores": sum(1 for c in conc_rows if c["status"] != "final"),
            "detalle": [
                {
                    "periodo": c["term_name"] or "Recuperación",
                    "area": c["subject_name"],
                    "competencia": c["competency_code"],
                    "estado": "final" if c["status"] == "final" else "borrador",
                    "requisito": c["requirement"],
                    "texto": c["body"],
                }
                for c in conc_rows[:20]
            ],
        },
        "notas_de_voz": {
            "total": len(vn_rows),
            "recientes": [
                {
                    "fecha": vn["recorded_at"].date().isoformat() if vn["recorded_at"] else None,
                    "docente": vn["teacher"],
                    "area": vn["subject_name"],
                    "transcripcion": vn["transcript"],
                }
                for vn in vn_rows[:MAX_VOICE_NOTES]
            ],
        },
    }

    att_txt = (
        f"Asistencia: {attendance_summary['porcentaje_asistencia']} % "
        f"(faltas: {absent}, racha máx.: {max_abs_streak})."
        if att_rows
        else "Sin registros de asistencia."
    )
    table = blocks.table(
        f"Ficha integral — {student['full_name']} ({student['section_name']})",
        ["Área", "Último nivel", "Evidencias val.", "Sin entregar", "Notas voz", "Conclusiones"],
        area_table_rows,
        f"{student['grade_long']} · {att_txt} "
        f"{'Con apoyo de inclusión.' if student['inclusion_support'] else ''}".strip(),
    )
    return ToolOutcome(result=result, blocks=shown(args, table if area_table_rows else None))


TOOL = Tool(
    name="ficha_integral_alumno",
    description=(
        "Returns a complete 360° dossier for one student in a single call: profile, "
        "inclusion_support flag, UGEL exemptions, cross-period CNEB levels and C streaks, live "
        "formative assessment scores (current period or active year), attendance rate and "
        "consecutive absence streaks, descriptive conclusions, and recent unfiltered voice notes. "
        "Only when the director explicitly asks for a full dossier or ficha 360°, prepares a "
        "meeting with the student's parents, or crosses attendance, voice notes and levels in one "
        "question. «¿Cómo va [alumno]?» is historial_del_alumno."
    ),
    status="Armando la ficha integral del alumno…",
    params={
        "alumno": Param('The student\'s name and/or surnames: "Brenda Quispe".'),
        "periodo": Param(
            'Optional period to scope live scores and attendance ("actual", "último cerrado" or '
            "its name). Empty = current period (falls back to active year if empty)."
        ),
        "mostrar_bloque": MOSTRAR_BLOQUE,
    },
    run=run,
    topic=(
        "ficha integral 360° de un alumno (niveles, valoraciones formativas en vivo, asistencia y "
        "faltas consecutivas, conclusiones, inclusión, exoneraciones y notas de voz)"
    ),
)
