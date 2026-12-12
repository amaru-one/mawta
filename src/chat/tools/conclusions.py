"""estado_de_conclusiones: coverage of descriptive conclusions for a period (final vs draft vs
missing mandatory ones) or the descriptive conclusions of one student."""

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
    "Solo una conclusión en estado 'final' satisface el requisito obligatorio para cerrar el "
    "periodo; un 'borrador' no desbloquea el cierre. Es obligatoria cuando la competencia tiene "
    "nivel C (y también B en primaria e inicial)."
)
GROUPINGS = ("area", "seccion")


def _is_mandatory_level(stage: str | None, level: str) -> bool:
    if level == "C":
        return True
    return level == "B" and (stage or "").lower() in ("primaria", "inicial")


async def _for_student(
    conn: AsyncConnection, args: Args, all_terms: list[dict[str, Any]], student_text: str
) -> ToolOutcome:
    student = await resolve.resolve_student(conn, student_text)
    term = resolve.resolve_term(all_terms, args.get("periodo")) if args.get("periodo") else None
    DC = v.conclusions.c
    conds: list[Any] = [DC.student_id == student["student_id"], DC.academic_year_status == "active"]
    if term is not None:
        conds.append(DC.term_id == term["id"])
    rows = await fetch_rows(
        conn,
        select(
            DC.term_name,
            DC.term_short_name,
            DC.term_sequence,
            DC.subject_name,
            DC.competency_code,
            DC.competency_name,
            DC.requirement,
            DC.status,
            DC.body,
        )
        .where(*conds)
        .order_by(DC.term_sequence, DC.subject_order, DC.competency_order),
    )
    if not rows:
        scope_label = term["name"] if term else "el año activo"
        return ToolOutcome(
            result={
                "alumno": student["full_name"],
                "seccion": student["section_name"],
                "periodo": scope_label,
                "sin_datos": f"{student['full_name']} no tiene conclusiones descriptivas registradas en {scope_label}.",
            }
        )
    model_rows = [
        {
            "periodo": r["term_name"] or "Recuperación",
            "area": r["subject_name"],
            "competencia": f"{r['competency_code']} · {r['competency_name']}",
            "estado": "final" if r["status"] == "final" else "borrador",
            "requisito": r["requirement"],
            "conclusion": r["body"],
        }
        for r in rows
    ]
    result: dict[str, Any] = {
        "alumno": student["full_name"],
        "seccion": student["section_name"],
        "periodo": term["name"] if term else "año activo",
        "regla": RULE,
        "finales": sum(1 for r in rows if r["status"] == "final"),
        "borradores": sum(1 for r in rows if r["status"] == "draft"),
        **rows_for_model(model_rows),
    }
    table = blocks.table(
        f"Conclusiones descriptivas — {student['full_name']}",
        ["Periodo", "Área", "Competencia", "Estado", "Conclusión"],
        [
            [
                r["term_short_name"] or r["term_name"] or "Recup.",
                r["subject_name"],
                r["competency_code"],
                "Final" if r["status"] == "final" else "Borrador",
                r["body"],
            ]
            for r in rows
        ],
        f"{student['full_name']} ({student['section_name']}).",
    )
    return ToolOutcome(result=result, blocks=shown(args, table))


async def run(conn: AsyncConnection, args: Args) -> ToolOutcome:
    try:
        all_terms = await resolve.terms(conn)
        if args.get("alumno"):
            return await _for_student(conn, args, all_terms, args["alumno"])
        term = resolve.resolve_term(all_terms, args.get("periodo"))
        scope = await resolve.resolve_scope(
            conn, args.get("grado"), args.get("seccion"), args.get("area")
        )
    except Clarify as c:
        return c.outcome()

    reported, period_note = resolve.with_levels(all_terms, term)
    if reported is None:
        return ToolOutcome(
            result={
                "periodo": term["name"],
                "alcance": scope.describe(),
                "sin_datos": f"{term['name']} todavía no tiene niveles ni conclusiones descriptivas registradas.",
            }
        )
    term = reported
    agrupar_por = args.get("agrupar_por") or ("seccion" if scope.area else "area")

    L = v.levels.c
    level_rows = await fetch_rows(
        conn,
        select(
            L.student_id,
            L.competency_code,
            L.stage,
            L.level,
            L.subject_name,
            L.section_name,
            L.grade_ordinal,
            L.section,
            L.subject_order,
        )
        .where(L.term_id == term["id"], *scope.where(v.levels))
        .order_by(L.subject_order, L.grade_ordinal, L.section),
    )

    DC = v.conclusions.c
    conc_rows = await fetch_rows(
        conn,
        select(
            DC.student_id,
            DC.competency_code,
            DC.status,
            DC.subject_name,
            DC.section_name,
        ).where(DC.term_id == term["id"], *scope.where(v.conclusions)),
    )

    conc_by_pair: dict[tuple[Any, str], str] = {
        (r["student_id"], str(r["competency_code"])): str(r["status"]) for r in conc_rows
    }

    buckets: dict[str, dict[str, Any]] = {}
    for row in level_rows:
        key = str(row["subject_name"] if agrupar_por == "area" else row["section_name"])
        b = buckets.setdefault(
            key,
            {
                "grupo": key,
                "obligatorias": 0,
                "completadas": 0,
                "en_borrador": 0,
                "pendientes": 0,
                "total_finales": 0,
                "total_borradores": 0,
            },
        )
        if _is_mandatory_level(row["stage"], str(row["level"])):
            b["obligatorias"] += 1
            st = conc_by_pair.get((row["student_id"], str(row["competency_code"])))
            if st == "final":
                b["completadas"] += 1
            elif st == "draft":
                b["en_borrador"] += 1
                b["pendientes"] += 1
            else:
                b["pendientes"] += 1

    for row in conc_rows:
        key = str(
            row["subject_name"] if agrupar_por == "area" else (row["section_name"] or "Sin sección")
        )
        b = buckets.setdefault(
            key,
            {
                "grupo": key,
                "obligatorias": 0,
                "completadas": 0,
                "en_borrador": 0,
                "pendientes": 0,
                "total_finales": 0,
                "total_borradores": 0,
            },
        )
        if row["status"] == "final":
            b["total_finales"] += 1
        else:
            b["total_borradores"] += 1

    groups: list[dict[str, Any]] = []
    for b in buckets.values():
        b["porcentaje_completado"] = (
            levels.completion_percent(b["completadas"], b["obligatorias"])
            if b["obligatorias"]
            else 100.0
        )
        groups.append(b)

    total_req = sum(g["obligatorias"] for g in groups)
    total_done = sum(g["completadas"] for g in groups)
    total_pending = sum(g["pendientes"] for g in groups)
    total_final = sum(g["total_finales"] for g in groups)
    total_draft = sum(g["total_borradores"] for g in groups)

    result: dict[str, Any] = {
        "periodo": term["name"],
        "alcance": scope.describe(),
        "agrupado_por": agrupar_por,
        "regla": RULE,
        "totales": {
            "obligatorias": total_req,
            "completadas": total_done,
            "pendientes": total_pending,
            "porcentaje_completado": levels.completion_percent(total_done, total_req)
            if total_req
            else 100.0,
            "total_finales": total_final,
            "total_borradores": total_draft,
        },
        "grupos": groups,
    }
    if period_note:
        result["aviso_periodo"] = period_note
    table = blocks.table(
        f"Estado de conclusiones — {resolve.label(term)}",
        ["Grupo", "Obligatorias", "Completadas", "Pendientes", "% Avance", "Borradores"],
        [
            [
                g["grupo"],
                g["obligatorias"],
                g["completadas"],
                g["pendientes"],
                g["porcentaje_completado"],
                g["total_borradores"],
            ]
            for g in groups
        ],
        f"{term['name']} · {scope.describe()}. {total_done} de {total_req} conclusiones "
        f"obligatorias en estado final ({total_pending} pendientes).",
    )
    return ToolOutcome(result=result, blocks=shown(args, table if groups else None))


TOOL = Tool(
    name="estado_de_conclusiones",
    description=(
        "Reports descriptive-conclusion coverage for a period (final vs draft vs missing mandatory "
        "conclusions needed to close the period), grouped by área or section; or, when alumno is "
        "given, returns that student's descriptive conclusions by competency."
    ),
    status="Revisando conclusiones descriptivas…",
    params={
        "periodo": Param(
            'Period, only when the director named one ("actual", "último cerrado" or its name). '
            "Empty = last period with levels."
        ),
        "grado": Param(resolve.GRADO_HINT),
        "seccion": Param(resolve.SECCION_HINT),
        "area": Param("Área, only when the director named one. Empty = every área."),
        "alumno": Param(
            "Student name or surname, only when asking for one student's descriptive conclusions."
        ),
        "agrupar_por": Param(
            'Group by "area" or "seccion". Default: per área, or per section when an área is '
            "given.",
            enum=GROUPINGS,
        ),
        "mostrar_bloque": MOSTRAR_BLOQUE,
    },
    run=run,
    topic="estado y cobertura de conclusiones descriptivas por área, sección o alumno",
)
