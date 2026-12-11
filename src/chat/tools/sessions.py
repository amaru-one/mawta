"""sesiones_de_clase: daily/weekly classroom execution, sessions with unmarked attendance
(attendance_taken_at IS NULL), cancellations, and bulk-only attendance quality indicator."""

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
    rows_for_model,
    shown,
)
from mawta_schema import api_views as v

RULE = (
    "Cuenta sesiones de clase programadas hasta hoy (o en el rango indicado). 'asistencia_pendiente' "
    "son sesiones no canceladas donde el docente no marcó asistencia (attendance_taken_at nulo). "
    "'sesiones_solo_masivo' cuenta sesiones donde el 100 % de los registros de asistencia se "
    "marcaron en bloque ('Todos presentes'). Los grupos se listan en orden alfabético, sin ranking."
)
GROUPINGS = ("docente", "seccion", "sesion")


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
        teacher = (
            await resolve.resolve_teacher(conn, args["docente"]) if args.get("docente") else None
        )
    except Clarify as c:
        return c.outcome()

    today = await resolve.school_today(conn)
    agrupar_por = args.get("agrupar_por") or ("sesion" if teacher and desde else "docente")
    solo_sin_asistencia = bool(args.get("solo_sin_asistencia"))

    SE = v.sessions.c

    async def load(term_filter: dict[str, Any] | None) -> list[dict[str, Any]]:
        conds: list[Any] = [SE.academic_year_status == "active", *scope.where(v.sessions)]
        if term_filter is not None:
            conds.append(SE.term_id == term_filter["id"])
        if teacher is not None:
            conds.append(SE.teacher_id == teacher["teacher_id"])
        if desde is not None:
            conds.append(SE.session_date >= desde)
        if hasta is not None:
            conds.append(SE.session_date <= hasta)
        elif desde is None:
            conds.append(SE.session_date <= today)
        return await fetch_rows(
            conn,
            select(
                SE.session_id,
                SE.session_date,
                SE.section_name,
                SE.subject_name,
                SE.teacher,
                SE.status,
                SE.topic,
                SE.attendance_taken_at,
                SE.records_count,
                SE.bulk_records_count,
                SE.absent_count,
                SE.late_count,
            )
            .where(*conds)
            .order_by(SE.session_date.desc(), SE.teacher, SE.section_name, SE.subject_order),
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
        rows = await load(None)
        if rows:
            period_note = (
                f"{term['name']} todavía no tiene sesiones registradas hasta hoy; estos datos "
                "cubren todo el año activo."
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
    alcance_parts: list[str] = []
    if teacher is not None:
        alcance_parts.append(str(teacher["teacher"]))
    if scope.describe() != "todo el colegio" or not alcance_parts:
        alcance_parts.append(scope.describe())
    alcance = " · ".join(alcance_parts)

    if not rows:
        return ToolOutcome(
            result={
                "periodo": period_label,
                "alcance": alcance,
                "sin_datos": f"No hay sesiones de clase registradas para {alcance} en {period_label}.",
            }
        )

    if agrupar_por == "sesion":
        session_items: list[dict[str, Any]] = []
        for r in rows:
            pending_att = r["status"] != "cancelled" and r["attendance_taken_at"] is None
            if solo_sin_asistencia and not pending_att:
                continue
            rec = int(r["records_count"] or 0)
            bulk = int(r["bulk_records_count"] or 0)
            session_items.append(
                {
                    "fecha": r["session_date"].isoformat(),
                    "docente": r["teacher"] or "Sin titular",
                    "seccion": r["section_name"],
                    "area": r["subject_name"],
                    "estado": r["status"],
                    "asistencia_marcada": r["attendance_taken_at"] is not None,
                    "solo_masivo": rec > 0 and bulk == rec,
                    "tema": r["topic"],
                }
            )
        total_non_cancelled = sum(1 for r in rows if r["status"] != "cancelled")
        total_marked = sum(
            1 for r in rows if r["status"] != "cancelled" and r["attendance_taken_at"] is not None
        )
        total_pending = total_non_cancelled - total_marked
        result: dict[str, Any] = {
            "periodo": period_label,
            "alcance": alcance,
            "agrupado_por": "sesion",
            "solo_sin_asistencia": solo_sin_asistencia,
            "regla": RULE,
            "totales": {
                "sesiones": len(rows),
                "canceladas": sum(1 for r in rows if r["status"] == "cancelled"),
                "asistencia_marcada": total_marked,
                "asistencia_pendiente": total_pending,
                "porcentaje_asistencia_marcada": levels.completion_percent(
                    total_marked, total_non_cancelled
                )
                if total_non_cancelled
                else 100.0,
            },
            **rows_for_model(session_items),
        }
        if period_note:
            result["aviso_periodo"] = period_note
        table = blocks.table(
            f"Sesiones de clase — {period_label}",
            ["Fecha", "Docente", "Sección", "Área", "Estado", "Asistencia"],
            [
                [
                    s["fecha"],
                    s["docente"],
                    s["seccion"],
                    s["area"],
                    s["estado"],
                    "Marcada" if s["asistencia_marcada"] else "Pendiente",
                ]
                for s in session_items
            ],
            f"{period_label} · {alcance}. {total_pending} sesiones sin asistencia marcada.",
        )
        return ToolOutcome(result=result, blocks=shown(args, table if session_items else None))

    buckets: dict[str, dict[str, Any]] = {}
    for r in rows:
        key = str(
            (r["teacher"] or "Sin titular") if agrupar_por == "docente" else r["section_name"]
        )
        b = buckets.setdefault(
            key,
            {
                "grupo": key,
                "programadas": 0,
                "iniciadas_o_completadas": 0,
                "canceladas": 0,
                "sin_iniciar_pasadas": 0,
                "asistencia_marcada": 0,
                "asistencia_pendiente": 0,
                "sesiones_solo_masivo": 0,
            },
        )
        b["programadas"] += 1
        st = r["status"]
        if st in ("in_progress", "completed"):
            b["iniciadas_o_completadas"] += 1
        elif st == "cancelled":
            b["canceladas"] += 1
        elif st == "scheduled" and r["session_date"] < today:
            b["sin_iniciar_pasadas"] += 1

        if st != "cancelled":
            if r["attendance_taken_at"] is not None:
                b["asistencia_marcada"] += 1
                rec = int(r["records_count"] or 0)
                bulk = int(r["bulk_records_count"] or 0)
                if rec > 0 and bulk == rec:
                    b["sesiones_solo_masivo"] += 1
            else:
                b["asistencia_pendiente"] += 1

    all_groups: list[dict[str, Any]] = []
    for b in sorted(buckets.values(), key=lambda x: x["grupo"]):
        denom = b["asistencia_marcada"] + b["asistencia_pendiente"]
        b["porcentaje_asistencia_marcada"] = (
            levels.completion_percent(b["asistencia_marcada"], denom) if denom else 100.0
        )
        all_groups.append(b)

    shown_groups = (
        [g for g in all_groups if g["asistencia_pendiente"] > 0]
        if solo_sin_asistencia
        else all_groups
    )

    total_prog = sum(g["programadas"] for g in all_groups)
    total_started = sum(g["iniciadas_o_completadas"] for g in all_groups)
    total_cancel = sum(g["canceladas"] for g in all_groups)
    total_unstarted = sum(g["sin_iniciar_pasadas"] for g in all_groups)
    total_marked = sum(g["asistencia_marcada"] for g in all_groups)
    total_pending = sum(g["asistencia_pendiente"] for g in all_groups)
    total_bulk = sum(g["sesiones_solo_masivo"] for g in all_groups)
    total_denom = total_marked + total_pending

    result = {
        "periodo": period_label,
        "alcance": alcance,
        "agrupado_por": agrupar_por,
        "solo_sin_asistencia": solo_sin_asistencia,
        "regla": RULE,
        "totales": {
            "programadas": total_prog,
            "iniciadas_o_completadas": total_started,
            "canceladas": total_cancel,
            "sin_iniciar_pasadas": total_unstarted,
            "asistencia_marcada": total_marked,
            "asistencia_pendiente": total_pending,
            "porcentaje_asistencia_marcada": levels.completion_percent(total_marked, total_denom)
            if total_denom
            else 100.0,
            "sesiones_solo_masivo": total_bulk,
        },
        **rows_for_model(shown_groups),
    }
    if period_note:
        result["aviso_periodo"] = period_note
    table = blocks.table(
        f"Sesiones y control de asistencia — {period_label}",
        ["Grupo", "Sesiones", "Asist. marcada", "Asist. pend.", "% Marcada", "Solo masivo"],
        [
            [
                g["grupo"],
                g["programadas"],
                g["asistencia_marcada"],
                g["asistencia_pendiente"],
                g["porcentaje_asistencia_marcada"],
                g["sesiones_solo_masivo"],
            ]
            for g in shown_groups
        ],
        f"{period_label} · {alcance}. {total_marked} de {total_denom} sesiones activas con "
        f"asistencia marcada ({total_pending} pendientes, {total_bulk} solo masivo).",
    )
    return ToolOutcome(result=result, blocks=shown(args, table if shown_groups else None))


TOOL = Tool(
    name="sesiones_de_clase",
    description=(
        "Reports classroom session execution and unmarked attendance (attendance_taken_at IS NULL), "
        "cancellations, past unstarted sessions, and bulk-only attendance taps ('Todos presentes') "
        "by teacher, section or individual session, for a period or date range (desde/hasta in "
        "YYYY-MM-DD). Use for 'who forgot to take attendance today/this week?'."
    ),
    status="Revisando sesiones de clase y asistencia pendiente…",
    params={
        "periodo": Param(
            'Period, only when the director named one ("actual", "último cerrado" or its name).'
        ),
        "desde": Param("Start date in YYYY-MM-DD, only when a date range was asked."),
        "hasta": Param("End date in YYYY-MM-DD, only when a date range was asked."),
        "docente": Param(resolve.DOCENTE_HINT),
        "grado": Param(resolve.GRADO_HINT),
        "seccion": Param(resolve.SECCION_HINT),
        "area": Param("Área, only when the director named one. Empty = every área."),
        "solo_sin_asistencia": Param(
            "true to return only groups or sessions with unmarked attendance.",
            kind="boolean",
        ),
        "agrupar_por": Param(
            'Group by "docente", "seccion" or "sesion". Default: per teacher.',
            enum=GROUPINGS,
        ),
        "mostrar_bloque": MOSTRAR_BLOQUE,
    },
    run=run,
    topic=(
        "sesiones de clase, cancelaciones, clases sin asistencia marcada y registro masivo por "
        "docente, sección o fecha"
    ),
)
