"""cobertura_de_evaluaciones: published/closed assessments and recorded scores across classes,
áreas or sections in a period."""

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
    "Cuenta evidencias/evaluaciones publicadas o cerradas en el periodo (excluye borradores y "
    "canceladas) y las valoraciones vigentes registradas (scores). Las valoraciones de evidencias "
    "informan el juicio docente pero no son niveles de logro oficiales."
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

    A = v.assessments.c
    assessment_rows = await fetch_rows(
        conn,
        select(
            A.class_id,
            A.kind,
            A.graded_count,
            A.not_submitted_count,
            A.absent_count,
        ).where(
            A.term_id == term["id"],
            A.status.in_(("published", "closed")),
            *scope.where(v.assessments),
        ),
    )

    by_class: dict[Any, list[dict[str, Any]]] = {}
    for row in assessment_rows:
        by_class.setdefault(row["class_id"], []).append(row)

    buckets: dict[str, dict[str, Any]] = {}
    for cls in class_rows:
        key = _group_key(agrupar_por, cls)
        b = buckets.setdefault(
            key,
            {
                "grupo": key,
                "clases": 0,
                "clases_con_evidencias": 0,
                "clases_sin_evidencias": 0,
                "evidencias": 0,
                "producciones": 0,
                "actuaciones": 0,
                "valoraciones": 0,
                "sin_entregar": 0,
                "ausentes": 0,
            },
        )
        items = by_class.get(cls["id"], [])
        b["clases"] += 1
        if items:
            b["clases_con_evidencias"] += 1
        else:
            b["clases_sin_evidencias"] += 1
        b["evidencias"] += len(items)
        b["producciones"] += sum(1 for a in items if a["kind"] == "produccion")
        b["actuaciones"] += sum(1 for a in items if a["kind"] == "actuacion")
        b["valoraciones"] += sum(int(a["graded_count"] or 0) for a in items)
        b["sin_entregar"] += sum(int(a["not_submitted_count"] or 0) for a in items)
        b["ausentes"] += sum(int(a["absent_count"] or 0) for a in items)

    groups: list[dict[str, Any]] = []
    for b in buckets.values():
        b["porcentaje_clases_con_evidencias"] = levels.completion_percent(
            b["clases_con_evidencias"], b["clases"]
        )
        groups.append(b)

    total_classes = len(class_rows)
    total_with = sum(g["clases_con_evidencias"] for g in groups)
    total_without = sum(g["clases_sin_evidencias"] for g in groups)
    total_ev = sum(g["evidencias"] for g in groups)
    total_graded = sum(g["valoraciones"] for g in groups)
    total_not_sub = sum(g["sin_entregar"] for g in groups)

    result: dict[str, Any] = {
        "periodo": term["name"],
        "alcance": scope.describe(),
        "agrupado_por": agrupar_por,
        "regla": RULE,
        "totales": {
            "clases": total_classes,
            "clases_con_evidencias": total_with,
            "clases_sin_evidencias": total_without,
            "porcentaje_clases_con_evidencias": levels.completion_percent(
                total_with, total_classes
            ),
            "evidencias": total_ev,
            "producciones": sum(g["producciones"] for g in groups),
            "actuaciones": sum(g["actuaciones"] for g in groups),
            "valoraciones": total_graded,
            "sin_entregar": total_not_sub,
            "ausentes": sum(g["ausentes"] for g in groups),
        },
        "grupos": groups,
    }
    table = blocks.table(
        f"Cobertura de evaluaciones — {resolve.label(term)}",
        ["Grupo", "Clases", "Con evidencias", "Sin evidencias", "Evidencias", "Valoraciones"],
        [
            [
                g["grupo"],
                g["clases"],
                g["clases_con_evidencias"],
                g["clases_sin_evidencias"],
                g["evidencias"],
                g["valoraciones"],
            ]
            for g in groups
        ],
        f"{term['name']} · {scope.describe()}. {total_with} de {total_classes} clases con "
        f"evidencias publicadas o cerradas ({total_ev} evidencias, {total_graded} valoraciones).",
    )
    return ToolOutcome(result=result, blocks=shown(args, table if groups else None))


TOOL = Tool(
    name="cobertura_de_evaluaciones",
    description=(
        "Reports published and closed evidences/assessments and recorded scores in a period "
        "(defaults to the current period), grouped by área, section or class: how many classes "
        "have evidences, how many have none yet, productions vs performances, graded scores and "
        "non-submissions."
    ),
    status="Revisando la cobertura de evaluaciones…",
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
    topic="cobertura de evidencias y evaluaciones registradas por área, sección o clase",
)
