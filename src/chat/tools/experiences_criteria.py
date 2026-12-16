"""experiencias_y_criterios: learning experiences and their evaluation criteria (accepted, pending,
proposed by Mawta vs teacher) per teacher, section, área or period."""

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from chat.tools import blocks, resolve
from chat.tools.base import (
    MAX_MODEL_ROWS,
    MOSTRAR_BLOQUE,
    Args,
    Clarify,
    Param,
    Tool,
    ToolOutcome,
    fetch_rows,
    outcome_with_blocks,
)
from mawta_schema import api_views as v

RULE = (
    "Cada experiencia puede estar en estado 'planificada' o 'borrador'. Un criterio cuenta como "
    "aceptado si tiene fecha de aceptación (accepted_at) y pendiente si aún no fue aceptado por "
    "el docente. Se indica además cuántos criterios fueron propuestos por Mawta y cuántos por el "
    "docente."
)


def _fmt_date(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


async def run(conn: AsyncConnection, args: Args) -> ToolOutcome:
    try:
        all_terms = await resolve.terms(conn)
        term = resolve.resolve_active_term(all_terms, args.get("periodo"))
        scope = await resolve.resolve_scope(
            conn, args.get("grado"), args.get("seccion"), args.get("area")
        )
        teacher = (
            await resolve.resolve_teacher(conn, args["docente"]) if args.get("docente") else None
        )
    except Clarify as c:
        return c.outcome()

    solo_pendientes = bool(args.get("solo_pendientes"))
    P = v.planning.c
    C = v.criteria.c

    async def load(
        term_filter: dict[str, Any] | None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        p_conds: list[Any] = [P.academic_year_status == "active", *scope.where(v.planning)]
        c_conds: list[Any] = [C.academic_year_status == "active", *scope.where(v.criteria)]
        if term_filter is not None:
            p_conds.append(P.term_id == term_filter["id"])
            c_conds.append(C.term_id == term_filter["id"])
        if teacher is not None:
            p_conds.append(P.teacher == teacher["teacher"])
            c_conds.append(C.teacher_id == teacher["teacher_id"])

        exps = await fetch_rows(
            conn,
            select(
                P.experience_id,
                P.term_name,
                P.section_name,
                P.subject_name,
                P.teacher,
                P.title,
                P.status,
                P.starts_on,
                P.ends_on,
                P.competencies_count,
                P.planned_evidences_count,
                P.pending_evidences_count,
            )
            .where(*p_conds)
            .order_by(P.teacher, P.grade_ordinal, P.section, P.subject_order, P.starts_on, P.title),
        )
        crits = await fetch_rows(
            conn,
            select(
                C.criterion_id,
                C.experience_id,
                C.experience_title,
                C.experience_status,
                C.term_name,
                C.section_name,
                C.subject_name,
                C.competency_code,
                C.competency_name,
                C.teacher,
                C.description,
                C.proposed_by,
                C.accepted_at,
            )
            .where(*c_conds)
            .order_by(
                C.teacher,
                C.grade_ordinal,
                C.section,
                C.subject_order,
                C.experience_title,
                C.competency_code,
                C.description,
            ),
        )
        return exps, crits

    exp_rows, crit_rows = await load(term)
    period_note: str | None = None
    if not exp_rows and not args.get("periodo"):
        exp_rows, crit_rows = await load(None)
        if exp_rows:
            period_note = (
                f"{term['name']} todavía no tiene experiencias registradas; estos datos cubren "
                "todo el año activo."
            )
            term = None

    alcance_parts: list[str] = []
    if teacher is not None:
        alcance_parts.append(str(teacher["teacher"]))
    if scope.describe() != "todo el colegio" or not alcance_parts:
        alcance_parts.append(scope.describe())
    alcance = " · ".join(alcance_parts)
    period_label = term["name"] if term else "año activo"

    if not exp_rows:
        return ToolOutcome(
            result={
                "periodo": period_label,
                "alcance": alcance,
                "sin_datos": (
                    f"No hay experiencias de aprendizaje registradas para {alcance} "
                    f"en {period_label}."
                ),
            }
        )

    crit_by_exp: dict[Any, list[dict[str, Any]]] = {}
    for cr in crit_rows:
        crit_by_exp.setdefault(cr["experience_id"], []).append(cr)

    experiences: list[dict[str, Any]] = []
    for e in exp_rows:
        ec = crit_by_exp.get(e["experience_id"], [])
        accepted = sum(1 for x in ec if x["accepted_at"] is not None)
        pending = sum(1 for x in ec if x["accepted_at"] is None)
        from_mawta = sum(1 for x in ec if x["proposed_by"] == "mawta")
        ev_pending = int(e["pending_evidences_count"] or 0)
        if solo_pendientes and e["status"] != "borrador" and pending == 0 and ev_pending == 0:
            continue
        experiences.append(
            {
                "experiencia": e["title"],
                "estado": e["status"],
                "periodo": e["term_name"],
                "docente": e["teacher"] or "Sin titular",
                "seccion": e["section_name"],
                "area": e["subject_name"],
                "inicio": _fmt_date(e["starts_on"]),
                "fin": _fmt_date(e["ends_on"]),
                "competencias": int(e["competencies_count"] or 0),
                "evidencias_planificadas": int(e["planned_evidences_count"] or 0),
                "evidencias_pendientes": ev_pending,
                "criterios_total": len(ec),
                "criterios_aceptados": accepted,
                "criterios_pendientes": pending,
                "criterios_de_mawta": from_mawta,
            }
        )

    filtered_crits = [
        {
            "experiencia": cr["experience_title"],
            "docente": cr["teacher"] or "Sin titular",
            "seccion": cr["section_name"],
            "area": cr["subject_name"],
            "competencia": f"{cr['competency_code']} — {cr['competency_name']}",
            "descripcion": cr["description"],
            "propuesto_por": cr["proposed_by"],
            "aceptado": cr["accepted_at"] is not None,
        }
        for cr in crit_rows
        if not solo_pendientes or cr["accepted_at"] is None
    ]

    if solo_pendientes and not experiences and not filtered_crits:
        return ToolOutcome(
            result={
                "periodo": period_label,
                "alcance": alcance,
                "solo_pendientes": True,
                "sin_datos": (
                    f"No hay experiencias en borrador ni criterios o evidencias pendientes para "
                    f"{alcance} en {period_label}."
                ),
            }
        )

    total_exp = len(experiences)
    total_plan = sum(1 for x in experiences if x["estado"] == "planificada")
    total_borr = sum(1 for x in experiences if x["estado"] == "borrador")
    total_crit = len(filtered_crits)
    total_crit_ok = sum(1 for x in filtered_crits if x["aceptado"])
    total_crit_pend = sum(1 for x in filtered_crits if not x["aceptado"])
    total_crit_mawta = sum(1 for x in filtered_crits if x["propuesto_por"] == "mawta")
    total_crit_teacher = sum(1 for x in filtered_crits if x["propuesto_por"] == "teacher")

    result: dict[str, Any] = {
        "periodo": period_label,
        "alcance": alcance,
        "solo_pendientes": solo_pendientes,
        "regla": RULE,
        "totales": {
            "experiencias": total_exp,
            "planificadas": total_plan,
            "borradores": total_borr,
            "criterios_total": total_crit,
            "criterios_aceptados": total_crit_ok,
            "criterios_pendientes": total_crit_pend,
            "criterios_de_mawta": total_crit_mawta,
            "criterios_del_docente": total_crit_teacher,
        },
        "total_experiencias": total_exp,
        "experiencias": experiences[:MAX_MODEL_ROWS],
        "total_criterios": total_crit,
        "criterios": filtered_crits[:MAX_MODEL_ROWS],
    }
    if total_exp > MAX_MODEL_ROWS or total_crit > MAX_MODEL_ROWS:
        result["aviso"] = (
            f"Solo se muestran hasta {MAX_MODEL_ROWS} experiencias y criterios al modelo; "
            "la tabla completa se muestra al director si mostrar_bloque=true."
        )
    if period_note:
        result["aviso_periodo"] = period_note

    table = blocks.table(
        f"Experiencias y criterios: {period_label}",
        ["Docente", "Sección", "Área", "Experiencia", "Estado", "Criterios", "Pendientes"],
        [
            [
                e["docente"],
                e["seccion"],
                e["area"],
                e["experiencia"],
                e["estado"],
                e["criterios_total"],
                e["criterios_pendientes"],
            ]
            for e in experiences
        ],
        f"{period_label} · {alcance}. {total_exp} experiencias ({total_plan} planificadas, "
        f"{total_borr} borradores); {total_crit} criterios ({total_crit_ok} aceptados, "
        f"{total_crit_pend} pendientes, {total_crit_mawta} propuestos por Mawta).",
    )
    return outcome_with_blocks(result, args, table if experiences else None)


TOOL = Tool(
    name="experiencias_y_criterios",
    description=(
        "Lists learning experiences and their evaluation criteria (descriptions, competency, "
        "accepted vs pending, proposed by Mawta vs teacher), optionally filtered by teacher "
        "(docente), period, grade, section, área, or solo_pendientes=true."
    ),
    status="Revisando experiencias y criterios de evaluación…",
    params={
        "docente": Param(resolve.DOCENTE_HINT),
        "periodo": Param(
            'Period, only when the director named one ("actual", "último cerrado" or its name). '
            "Empty = current period (falls back to active year if current has none)."
        ),
        "grado": Param(resolve.GRADO_HINT),
        "seccion": Param(resolve.SECCION_HINT),
        "area": Param(resolve.AREA_HINT),
        "solo_pendientes": Param(
            "true to show only draft experiences or criteria/evidences pending teacher review.",
            kind="boolean",
        ),
        "mostrar_bloque": MOSTRAR_BLOQUE,
    },
    run=run,
    topic=(
        "experiencias de aprendizaje y criterios de evaluación por docente, sección o área "
        "(aceptados, pendientes y propuestos por Mawta)"
    ),
)
