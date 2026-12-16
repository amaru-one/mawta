"""asistencia: attendance rate, absences, tardies and excused/justified records by section, área
or student, in a period or date range."""

from datetime import date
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

RULE = (
    "Tasa de asistencia = (presentes + tardanzas) / total de registros del alcance. Las ausencias "
    "justificadas y autorizadas (justified/excused) se reportan aparte y no cuentan en contra del "
    "estudiante. Al listar alumnos, se ordena por sección y apellido, nunca por ranking."
)
GROUPINGS = ("seccion", "area", "alumno")


def _parse_date(value: str | None, name: str) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        raise Clarify(f'{name} "{value}" debe tener formato AAAA-MM-DD.', []) from None


async def run(conn: AsyncConnection, args: Args) -> ToolOutcome:
    try:
        all_terms = await resolve.terms(conn)
        desde = _parse_date(args.get("desde"), "desde")
        hasta = _parse_date(args.get("hasta"), "hasta")
        term = (
            resolve.resolve_active_term(all_terms, args.get("periodo"))
            if (args.get("periodo") or (desde is None and hasta is None))
            else None
        )
        scope = await resolve.resolve_scope(
            conn, args.get("grado"), args.get("seccion"), args.get("area")
        )
        student = (
            await resolve.resolve_student(conn, args["alumno"]) if args.get("alumno") else None
        )
    except Clarify as c:
        return c.outcome()

    agrupar_por = args.get("agrupar_por") or ("alumno" if student else "seccion")
    AR = v.attendance.c

    async def load(term_filter: dict[str, Any] | None) -> list[dict[str, Any]]:
        conds: list[Any] = [AR.academic_year_status == "active", *scope.where(v.attendance)]
        if term_filter is not None:
            conds.append(AR.term_id == term_filter["id"])
        if desde is not None:
            conds.append(AR.session_date >= desde)
        if hasta is not None:
            conds.append(AR.session_date <= hasta)
        if student is not None:
            conds.append(AR.student_id == student["student_id"])
        return await fetch_rows(
            conn,
            select(
                AR.student_id,
                AR.full_name,
                AR.paternal_surname,
                AR.maternal_surname,
                AR.grade_ordinal,
                AR.section,
                AR.section_name,
                AR.subject_name,
                AR.subject_order,
                AR.status,
                AR.minutes_late,
            )
            .where(*conds)
            .order_by(
                AR.grade_ordinal,
                AR.section,
                AR.paternal_surname,
                AR.maternal_surname,
                AR.full_name,
                AR.subject_order,
            ),
        )

    rows = await load(term)
    period_note: str | None = None
    if (
        not rows
        and term is not None
        and not args.get("periodo")
        and desde is None
        and hasta is None
    ):
        # If the current period has no attendance yet, fall back to the active year.
        rows = await load(None)
        if rows:
            period_note = (
                f"{term['name']} todavía no tiene registros de asistencia; estos datos cubren "
                "todo el año activo."
            )
            term = None

    period_label = (
        f"{desde.isoformat()} a {hasta.isoformat()}"
        if desde and hasta
        else f"desde {desde.isoformat()}"
        if desde
        else f"hasta {hasta.isoformat()}"
        if hasta
        else term["name"]
        if term
        else "año activo"
    )
    alcance = student["full_name"] if student else scope.describe()
    if not rows:
        return ToolOutcome(
            result={
                "periodo": period_label,
                "alcance": alcance,
                "sin_datos": f"No hay registros de asistencia para {alcance} en {period_label}.",
            }
        )

    buckets: dict[Any, dict[str, Any]] = {}
    for r in rows:
        if agrupar_por == "alumno":
            key: Any = r["student_id"]
            label_str = f"{r['full_name']} ({r['section_name']})"
        elif agrupar_por == "area":
            key = r["subject_name"]
            label_str = str(r["subject_name"])
        else:
            key = r["section_name"]
            label_str = str(r["section_name"])
        b = buckets.setdefault(
            key,
            {
                "grupo": label_str,
                "registros": 0,
                "presentes": 0,
                "tardanzas": 0,
                "faltas_injustificadas": 0,
                "justificadas": 0,
            },
        )
        b["registros"] += 1
        st = r["status"]
        if st == "present":
            b["presentes"] += 1
        elif st == "late":
            b["tardanzas"] += 1
        elif st == "absent":
            b["faltas_injustificadas"] += 1
        elif st in ("excused", "justified"):
            b["justificadas"] += 1

    groups: list[dict[str, Any]] = []
    for b in buckets.values():
        attended = b["presentes"] + b["tardanzas"]
        b["porcentaje_asistencia"] = levels.percent(attended, b["registros"])
        groups.append(b)

    total_reg = len(rows)
    total_pres = sum(g["presentes"] for g in groups)
    total_late = sum(g["tardanzas"] for g in groups)
    total_abs = sum(g["faltas_injustificadas"] for g in groups)
    total_just = sum(g["justificadas"] for g in groups)
    students_with_abs = len({r["student_id"] for r in rows if r["status"] == "absent"})
    students_with_late = len({r["student_id"] for r in rows if r["status"] == "late"})

    result: dict[str, Any] = {
        "periodo": period_label,
        "alcance": alcance,
        "agrupado_por": agrupar_por,
        "regla": RULE,
        "totales": {
            "registros": total_reg,
            "presentes": total_pres,
            "tardanzas": total_late,
            "faltas_injustificadas": total_abs,
            "justificadas": total_just,
            "porcentaje_asistencia": levels.percent(total_pres + total_late, total_reg),
            "alumnos_con_faltas": students_with_abs,
            "alumnos_con_tardanzas": students_with_late,
        },
        **rows_for_model(groups),
    }
    if period_note:
        result["aviso_periodo"] = period_note
    table = blocks.table(
        f"Asistencia: {period_label}",
        ["Grupo", "% Asist.", "Presentes", "Tardanzas", "Faltas", "Justificadas"],
        [
            [
                g["grupo"],
                g["porcentaje_asistencia"],
                g["presentes"],
                g["tardanzas"],
                g["faltas_injustificadas"],
                g["justificadas"],
            ]
            for g in groups
        ],
        f"{period_label} · {alcance}. Tasa = (presentes + tardanzas) / total; justificadas "
        "incluye autorizadas y no cuentan en contra.",
    )
    return outcome_with_blocks(result, args, table if groups else None)


TOOL = Tool(
    name="asistencia",
    description=(
        "Reports attendance rates, absences ('absent'), tardies ('late') and justified/excused "
        "absences by section, área or student, for a period (defaults to the current period) or a "
        "date range (desde/hasta in YYYY-MM-DD). Students are listed by section and surname, never "
        "ranked."
    ),
    status="Consultando registros de asistencia…",
    params={
        "periodo": Param(
            'Period, only when the director named one ("actual", "último cerrado" or its name).'
        ),
        "desde": Param("Start date in YYYY-MM-DD, only when a date range was asked."),
        "hasta": Param("End date in YYYY-MM-DD, only when a date range was asked."),
        "grado": Param(resolve.GRADO_HINT),
        "seccion": Param(resolve.SECCION_HINT),
        "area": Param("Área, only when the director named one. Empty = every área."),
        "alumno": Param("Student name or surname, only when asking for one student."),
        "agrupar_por": Param(
            'Group by "seccion", "area" or "alumno". Default: per section (or per student when '
            "alumno is given).",
            enum=GROUPINGS,
        ),
        "mostrar_bloque": MOSTRAR_BLOQUE,
    },
    run=run,
    topic="asistencia, faltas y tardanzas por sección, área o alumno",
)
