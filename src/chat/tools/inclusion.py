"""seguimiento_inclusion: RVM 048-2024 compliance and holistic follow-up for students with
inclusion_support = true (educational barriers / reasonable adjustments)."""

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
    "Según RVM 048-2024 (num. 5.1.1.3), todo estudiante con barreras educativas / apoyo de "
    "inclusión (inclusion_support) requiere conclusión descriptiva en estado 'final' en cada "
    "competencia evaluada del periodo indicando los apoyos brindados, sin importar el nivel "
    "alcanzado. Se listan ordenados por sección y apellido, sin ranking."
)


async def run(conn: AsyncConnection, args: Args) -> ToolOutcome:
    try:
        all_terms = await resolve.terms(conn)
        if args.get("periodo"):
            term = resolve.resolve_active_term(all_terms, args["periodo"])
        else:
            term = resolve.last_with_levels(all_terms) or resolve.resolve_active_term(
                all_terms, None
            )
        scope = await resolve.resolve_scope(conn, args.get("grado"), args.get("seccion"), None)
    except Clarify as c:
        return c.outcome()

    solo_pendientes = bool(args.get("solo_con_pendientes"))
    ST = v.students.c
    students = await fetch_rows(
        conn,
        select(
            ST.student_id,
            ST.full_name,
            ST.section_name,
            ST.grade_long,
        )
        .where(
            ST.academic_year_status == "active",
            ST.left_on.is_(None),
            ST.inclusion_support.is_(True),
            *scope.where(v.students),
        )
        .order_by(
            ST.grade_ordinal,
            ST.section,
            ST.paternal_surname,
            ST.maternal_surname,
            ST.full_name,
        ),
    )

    if not students:
        return ToolOutcome(
            result={
                "periodo": term["name"],
                "alcance": scope.describe(),
                "sin_datos": (
                    f"No hay estudiantes registrados con apoyo de inclusión en {scope.describe()}."
                ),
            }
        )

    sids = [s["student_id"] for s in students]

    L = v.levels.c
    level_rows = await fetch_rows(
        conn,
        select(L.student_id, L.competency_code, L.level).where(
            L.term_id == term["id"], L.student_id.in_(sids)
        ),
    )

    DC = v.conclusions.c
    conc_rows = await fetch_rows(
        conn,
        select(DC.student_id, DC.competency_code, DC.status, DC.requirement).where(
            DC.term_id == term["id"], DC.student_id.in_(sids)
        ),
    )

    AR = v.attendance.c
    att_rows = await fetch_rows(
        conn,
        select(AR.student_id, AR.status).where(
            AR.academic_year_status == "active", AR.student_id.in_(sids)
        ),
    )

    VN = v.voice_notes.c
    vn_rows = await fetch_rows(
        conn,
        select(VN.student_id).where(VN.academic_year_status == "active", VN.student_id.in_(sids)),
    )

    levels_by_s: dict[Any, list[dict[str, Any]]] = {}
    for r in level_rows:
        levels_by_s.setdefault(r["student_id"], []).append(r)

    conc_by_s_comp: dict[tuple[Any, str], str] = {
        (r["student_id"], str(r["competency_code"])): str(r["status"]) for r in conc_rows
    }
    concs_by_s: dict[Any, list[dict[str, Any]]] = {}
    for r in conc_rows:
        concs_by_s.setdefault(r["student_id"], []).append(r)

    att_by_s: dict[Any, list[str]] = {}
    for r in att_rows:
        att_by_s.setdefault(r["student_id"], []).append(str(r["status"]))

    vn_count_by_s: dict[Any, int] = {}
    for r in vn_rows:
        vn_count_by_s[r["student_id"]] = vn_count_by_s.get(r["student_id"], 0) + 1

    all_rows: list[dict[str, Any]] = []
    for st in students:
        sid = st["student_id"]
        s_levels = levels_by_s.get(sid, [])
        s_concs = concs_by_s.get(sid, [])
        s_att = att_by_s.get(sid, [])
        evaluated = len(s_levels)
        c_count = sum(1 for r in s_levels if r["level"] == "C")
        final_count = sum(1 for r in s_concs if r["status"] == "final")
        draft_count = sum(1 for r in s_concs if r["status"] != "final")
        pending_count = sum(
            1 for r in s_levels if conc_by_s_comp.get((sid, str(r["competency_code"]))) != "final"
        )
        att_pct = (
            levels.percent(sum(1 for a in s_att if a in ("present", "late")), len(s_att))
            if s_att
            else None
        )
        all_rows.append(
            {
                "alumno": st["full_name"],
                "seccion": st["section_name"],
                "grado": st["grade_long"],
                "competencias_evaluadas": evaluated,
                "niveles_C": c_count,
                "conclusiones_finales": final_count,
                "conclusiones_borrador": draft_count,
                "conclusiones_pendientes": pending_count,
                "porcentaje_asistencia": att_pct,
                "notas_de_voz": vn_count_by_s.get(sid, 0),
            }
        )

    shown_rows = (
        [r for r in all_rows if r["conclusiones_pendientes"] > 0] if solo_pendientes else all_rows
    )

    total_pending = sum(r["conclusiones_pendientes"] for r in all_rows)
    students_with_pending = sum(1 for r in all_rows if r["conclusiones_pendientes"] > 0)
    students_without_vn = sum(1 for r in all_rows if r["notas_de_voz"] == 0)
    students_with_c = sum(1 for r in all_rows if r["niveles_C"] > 0)

    result: dict[str, Any] = {
        "periodo": term["name"],
        "alcance": scope.describe(),
        "solo_con_pendientes": solo_pendientes,
        "regla": RULE,
        "totales": {
            "estudiantes_inclusion": len(all_rows),
            "con_conclusiones_pendientes": students_with_pending,
            "conclusiones_pendientes_total": total_pending,
            "sin_notas_de_voz": students_without_vn,
            "con_niveles_C": students_with_c,
            "sin_niveles_C": len(all_rows) - students_with_c,
        },
        **rows_for_model(shown_rows),
    }
    table = blocks.table(
        f"Seguimiento de inclusión: {resolve.label(term)}",
        [
            "Alumno",
            "Sección",
            "Niveles C",
            "Concl. finales",
            "Concl. pend.",
            "% Asist.",
            "Notas voz",
        ],
        [
            [
                r["alumno"],
                r["seccion"],
                r["niveles_C"],
                r["conclusiones_finales"],
                r["conclusiones_pendientes"],
                r["porcentaje_asistencia"] if r["porcentaje_asistencia"] is not None else "—",
                r["notas_de_voz"],
            ]
            for r in shown_rows
        ],
        f"{term['name']} · {scope.describe()}. {len(all_rows)} estudiantes con apoyo de inclusión "
        f"({students_with_pending} con conclusiones obligatorias pendientes).",
    )
    return outcome_with_blocks(result, args, table if shown_rows else None)


TOOL = Tool(
    name="seguimiento_inclusion",
    description=(
        "Tracks students with educational barriers / inclusion support (inclusion_support=true, "
        "RVM 048-2024): lists them by section and surname with their C levels, mandatory "
        "descriptive conclusions (final, draft, pending), attendance rate, and voice notes."
    ),
    status="Consultando seguimiento de estudiantes con apoyo de inclusión…",
    params={
        "periodo": Param(
            'Period, only when the director named one ("actual", "último cerrado" or its name). '
            "Empty = last period with levels (or current period)."
        ),
        "grado": Param(resolve.GRADO_HINT),
        "seccion": Param(resolve.SECCION_HINT),
        "solo_con_pendientes": Param(
            "true to return only inclusion students with pending mandatory descriptive conclusions.",
            kind="boolean",
        ),
        "mostrar_bloque": MOSTRAR_BLOQUE,
    },
    run=run,
    topic=(
        "seguimiento de estudiantes con apoyo de inclusión / barreras educativas (conclusiones "
        "obligatorias, niveles, asistencia y notas de voz)"
    ),
)
