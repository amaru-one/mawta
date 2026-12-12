"""avance_de_planificacion: learning experiences, confirmed vs draft plans, and planned evidences
across classes, áreas or sections in a period."""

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
    "Una clase cuenta como planificada si tiene al menos una experiencia de aprendizaje en estado "
    "'planificada' en el periodo; 'solo_borrador' si tiene experiencias solo en 'borrador'; "
    "'sin_plan' si no tiene ninguna. Las tutorías no se incluyen."
)
GROUPINGS = ("area", "seccion", "clase")


def _group_key(agrupar_por: str, cls: dict[str, Any]) -> str:
    if agrupar_por == "area":
        return str(cls["subject_name"])
    if agrupar_por == "seccion":
        return str(cls["section_name"])
    return f"{cls['section_name']} · {cls['subject_name']}"


async def run(conn: AsyncConnection, args: Args) -> ToolOutcome:
    try:
        all_terms = await resolve.terms(conn)
        term = resolve.resolve_active_term(all_terms, args.get("periodo"))
        scope = await resolve.resolve_scope(
            conn, args.get("grado"), args.get("seccion"), args.get("area")
        )
    except Clarify as c:
        return c.outcome()

    agrupar_por = args.get("agrupar_por") or ("seccion" if scope.area else "area")
    C = v.classes.c
    class_rows = await fetch_rows(
        conn,
        select(
            C.id,
            C.section_name,
            C.grade_ordinal,
            C.section,
            C.subject_code,
            C.subject_name,
            C.teacher,
        )
        .where(C.academic_year_status == "active", C.is_tutoria.is_(False), *scope.where(v.classes))
        .order_by(C.grade_ordinal, C.section, C.subject_name),
    )
    if not class_rows:
        return ToolOutcome(
            result={
                "periodo": term["name"],
                "alcance": scope.describe(),
                "sin_datos": f"No hay clases activas en {scope.describe()}.",
            }
        )

    P = v.planning.c
    exp_rows = await fetch_rows(
        conn,
        select(
            P.class_id,
            P.status,
            P.competencies_count,
            P.planned_evidences_count,
            P.pending_evidences_count,
        ).where(P.term_id == term["id"], *scope.where(v.planning)),
    )

    by_class: dict[Any, list[dict[str, Any]]] = {}
    for e in exp_rows:
        by_class.setdefault(e["class_id"], []).append(e)

    buckets: dict[str, dict[str, Any]] = {}
    for cls in class_rows:
        key = _group_key(agrupar_por, cls)
        b = buckets.setdefault(
            key,
            {
                "grupo": key,
                "clases": 0,
                "planificadas": 0,
                "solo_borrador": 0,
                "sin_plan": 0,
                "experiencias": 0,
                "evidencias_planificadas": 0,
                "evidencias_pendientes": 0,
            },
        )
        exps = by_class.get(cls["id"], [])
        b["clases"] += 1
        if any(e["status"] == "planificada" for e in exps):
            b["planificadas"] += 1
        elif exps:
            b["solo_borrador"] += 1
        else:
            b["sin_plan"] += 1
        b["experiencias"] += len(exps)
        b["evidencias_planificadas"] += sum(int(e["planned_evidences_count"] or 0) for e in exps)
        b["evidencias_pendientes"] += sum(int(e["pending_evidences_count"] or 0) for e in exps)

    groups: list[dict[str, Any]] = []
    for b in buckets.values():
        b["porcentaje_planificado"] = levels.completion_percent(b["planificadas"], b["clases"])
        groups.append(b)

    total_classes = len(class_rows)
    total_planned = sum(g["planificadas"] for g in groups)
    total_draft = sum(g["solo_borrador"] for g in groups)
    total_none = sum(g["sin_plan"] for g in groups)
    total_exps = sum(g["experiencias"] for g in groups)
    total_ev = sum(g["evidencias_planificadas"] for g in groups)
    total_pend = sum(g["evidencias_pendientes"] for g in groups)

    result: dict[str, Any] = {
        "periodo": term["name"],
        "alcance": scope.describe(),
        "agrupado_por": agrupar_por,
        "regla": RULE,
        "totales": {
            "clases": total_classes,
            "planificadas": total_planned,
            "solo_borrador": total_draft,
            "sin_plan": total_none,
            "porcentaje_planificado": levels.completion_percent(total_planned, total_classes),
            "experiencias": total_exps,
            "evidencias_planificadas": total_ev,
            "evidencias_pendientes": total_pend,
        },
        "grupos": groups,
    }
    table = blocks.table(
        f"Avance de planificación — {resolve.label(term)}",
        ["Grupo", "Clases", "Planificadas", "Borrador", "Sin plan", "% Plan", "Evidencias"],
        [
            [
                g["grupo"],
                g["clases"],
                g["planificadas"],
                g["solo_borrador"],
                g["sin_plan"],
                g["porcentaje_planificado"],
                g["evidencias_planificadas"],
            ]
            for g in groups
        ],
        f"{term['name']} · {scope.describe()}. {total_planned} de {total_classes} clases con "
        f"experiencia planificada ({total_pend} evidencias pendientes de aceptar).",
    )
    return ToolOutcome(result=result, blocks=shown(args, table if groups else None))


TOOL = Tool(
    name="avance_de_planificacion",
    description=(
        "Reports lesson-planning progress in a period (defaults to the current period): how many "
        "classes have confirmed learning experiences ('planificada'), drafts only ('borrador'), "
        "or no plan yet ('sin_plan'), plus planned and pending evidences, grouped by área, "
        "section or class."
    ),
    status="Revisando el avance de planificación…",
    params={
        "periodo": Param(
            'Period, only when the director named one ("actual", "último cerrado" or its name). '
            "Empty = current period."
        ),
        "grado": Param(resolve.GRADO_HINT),
        "seccion": Param(resolve.SECCION_HINT),
        "area": Param("Área, only when the director named one. Empty = every área."),
        "agrupar_por": Param(
            'Group by "area", "seccion" or "clase". Default: per área, or per section when an '
            "área is given.",
            enum=GROUPINGS,
        ),
        "mostrar_bloque": MOSTRAR_BLOQUE,
    },
    run=run,
    topic="avance de planificación docente (experiencias planificadas, borradores y evidencias)",
)
