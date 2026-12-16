"""proyeccion_de_promocion: the promotion rule of the grade, applied to the last period with levels
as if the year ended there."""

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select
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

# Cuadro 5.1.3.A of RVM 048-2024 (p. 8) has one rule for 1.°, 3.° and 4.° de secundaria and
# another, stricter one for 2.° and 5.°, the grades that close a cycle (VI and VII).
MID_CYCLE = (1, 3, 4)
END_OF_CYCLE = (2, 5)
AREAS_TO_REPEAT = 4  # áreas with too many C from which the student would repeat the grade
AREAS_WITH_A = 3  # 2.° and 5.°: áreas with half or more in A or AD needed to be promoted

PROMOTED, RECOVERY, REPEAT = "promovería", "iría a recuperación", "en riesgo de permanecer"
SITUATIONS = (PROMOTED, RECOVERY, REPEAT)
SITUATION_FILTER_MAP = {
    "permanecer": REPEAT,
    "recuperacion": RECOVERY,
}
VIEWS = ("detalle", "grafico_grado", "grafico_seccion")

RULE = (
    "Proyección con los niveles de {term}, como si el año cerrara ahí (cuadro 5.1.3.A, RVM "
    "048-2024). Cuenta las competencias con nivel de cada área; sin nivel no es C. La situación "
    "oficial se decide al cerrar el año."
)
RULE_MID = (
    "1.°, 3.° y 4.° de secundaria: promovería con B o más en la mitad o más de las competencias "
    "de cada área; en riesgo de permanecer con C en más de la mitad de las competencias de 4 o "
    "más áreas; si no, iría a recuperación."
)
RULE_END = (
    "2.° y 5.° de secundaria (cierran ciclo): promovería con A o AD en la mitad o más de las "
    "competencias de al menos 3 áreas y B o más en todas las demás, es decir, sin ninguna C; en "
    "riesgo de permanecer con C en la mitad o más de las competencias de 4 o más áreas; si no, "
    "iría a recuperación."
)


@dataclass
class Area:
    name: str
    with_level: int
    a_or_above: int
    b_or_above: int
    c: int


@dataclass
class Projection:
    situation: str
    reason: str
    detail: dict[str, Any] = field(default_factory=dict)


def names(areas: list[Area]) -> list[str]:
    return [a.name for a in areas]


def project_mid_cycle(areas: list[Area]) -> Projection:
    """1.°, 3.° y 4.°: an área passes with B or above in half or more of its competencies; the
    student repeats with C in more than half of the competencies of 4 or more áreas. With only
    AD/A/B/C, "fewer than half B or above" and "more than half C" are the same áreas."""
    failed = [a for a in areas if 2 * a.b_or_above < a.with_level]
    detail = {"areas_no_aprobadas": names(failed), "cantidad_areas_no_aprobadas": len(failed)}
    if not failed:
        return Projection(PROMOTED, "", detail)
    # Áreas go with ";": "Desarrollo Personal, Ciudadanía y Cívica" has commas of its own.
    reason = "Menos de la mitad en B o más en: " + "; ".join(names(failed))
    return Projection(REPEAT if len(failed) >= AREAS_TO_REPEAT else RECOVERY, reason, detail)


def project_end_of_cycle(areas: list[Area]) -> Projection:
    """2.° y 5.°: promoted with A or AD in half or more of the competencies of at least 3 áreas
    and B or above in all the rest (no C at all); repeats with C in half or more of the
    competencies of 4 or more áreas; otherwise recovery."""
    half_c = [a for a in areas if a.c > 0 and 2 * a.c >= a.with_level]
    with_c = [a for a in areas if a.c > 0]
    half_a = [a for a in areas if 2 * a.a_or_above >= a.with_level]
    detail = {
        "areas_con_C_en_la_mitad_o_mas": names(half_c),
        "cantidad_areas_con_C_en_la_mitad_o_mas": len(half_c),
        "areas_con_alguna_C": names(with_c),
        "cantidad_areas_con_alguna_C": len(with_c),
        "areas_con_A_o_AD_en_la_mitad_o_mas": names(half_a),
    }
    if len(half_c) >= AREAS_TO_REPEAT:
        reason = "C en la mitad o más de las competencias de: " + "; ".join(names(half_c))
        return Projection(REPEAT, reason, detail)
    if not with_c and len(half_a) >= AREAS_WITH_A:
        return Projection(PROMOTED, "", detail)
    reasons: list[str] = []
    if with_c:
        reasons.append("C en: " + "; ".join(names(with_c)))
    if len(half_a) < AREAS_WITH_A:
        how_many = {0: "ninguna área", 1: "solo 1 área"}.get(
            len(half_a), f"solo {len(half_a)} áreas"
        )
        reasons.append(f"{how_many} con A o AD en la mitad o más (se piden {AREAS_WITH_A})")
    return Projection(RECOVERY, " · ".join(reasons), detail)


def rule_for(stage: str | None, position: int | None) -> str | None:
    """Which rule of cuadro 5.1.3.A applies, or None when this tool does not know the grade's."""
    if (stage or "").lower() != "secundaria":
        return None
    if position in MID_CYCLE:
        return "mid"
    if position in END_OF_CYCLE:
        return "end"
    return None


def _promotion_chart(
    ordered: list[dict[str, Any]],
    projections: dict[Any, Projection],
    counts: dict[str, int],
    last: dict[str, Any],
    scope: resolve.Scope,
    by_section: bool,
) -> dict[str, Any]:
    """Proportional segmented horizontal bars for promotion situations by grade or section."""
    buckets: dict[tuple[Any, ...], dict[str, Any]] = {}
    for s in ordered:
        p = projections[s["student_id"]]
        if by_section:
            key: tuple[Any, ...] = (s["grade_ordinal"], s["section"], s["section_name"])
            label = s["section_name"]
        else:
            key = (s["grade_ordinal"], s["grade_long"])
            label = s["grade_long"]
        bucket = buckets.setdefault(
            key,
            {
                "etiqueta": label,
                "end": s["rule"] == "end",
                REPEAT: 0,
                RECOVERY: 0,
                PROMOTED: 0,
            },
        )
        bucket[p.situation] += 1

    groups = [
        {
            "etiqueta": b["etiqueta"],
            **({"subtitulo": "cierra ciclo"} if b["end"] else {}),
            "valores": [b[REPEAT], b[RECOVERY], b[PROMOTED]],
        }
        for _, b in sorted(buckets.items())
    ]
    series = [
        {"clave": "permanecer", "etiqueta": "En riesgo de permanecer", "tono": "danger"},
        {"clave": "recuperacion", "etiqueta": "Iría a recuperación", "tono": "warning"},
        {"clave": "promoveria", "etiqueta": "Promovería", "tono": "ok"},
    ]
    summary = [
        {"etiqueta": "En riesgo de permanecer", "valor": counts[REPEAT], "tono": "danger"},
        {"etiqueta": "Iría a recuperación", "valor": counts[RECOVERY], "tono": "warning"},
        {"etiqueta": "Promoverían", "valor": counts[PROMOTED], "tono": "ok"},
    ]
    unit = (
        groups[0]["etiqueta"]
        if len(groups) == 1
        else ("por sección" if by_section else "por grado")
    )
    return blocks.bars(
        f"Proyección de promoción ({unit}): {resolve.label(last)}",
        series,
        groups,
        f"Proyección con los niveles de {last['name']} (no es la situación oficial; se decide al "
        f"cerrar el año) · {scope.describe()}. 2.° y 5.° cierran ciclo (regla más exigente).",
        summary=summary,
    )


async def run(conn: AsyncConnection, args: Args) -> ToolOutcome:
    try:
        last = resolve.resolve_term(await resolve.terms(conn), None)
        scope = await resolve.resolve_scope(conn, args.get("grado"), args.get("seccion"))
    except Clarify as c:
        return c.outcome()
    view = str(args.get("vista") or "detalle")
    situation_arg = args.get("situacion")
    wanted_situation = SITUATION_FILTER_MAP.get(str(situation_arg)) if situation_arg else None

    L = v.levels.c
    group = (
        L.student_id, L.full_name, L.paternal_surname, L.maternal_surname, L.grade, L.grade_long,
        L.grade_ordinal, L.stage, L.section, L.section_name, L.subject_name, L.subject_order,
    )  # fmt: skip
    students: dict[Any, dict[str, Any]] = {}
    no_rule: set[str] = set()
    for r in await fetch_rows(
        conn,
        select(
            *group,
            func.count().label("with_level"),
            func.count().filter(L.level_ordinal >= 3).label("a_or_above"),
            func.count().filter(L.level_ordinal >= 2).label("b_or_above"),
            func.count().filter(L.level_ordinal == 1).label("c"),
        )
        .where(L.term_id == last["id"], *scope.where(v.levels))
        .group_by(*group)
        .order_by(L.subject_order, L.subject_name),
    ):
        rule = rule_for(r["stage"], resolve.grade_position(r))
        if rule is None:
            no_rule.add(r["grade_long"])
            continue
        s = students.setdefault(r["student_id"], {**r, "rule": rule, "areas": []})
        s["areas"].append(
            Area(r["subject_name"], r["with_level"], r["a_or_above"], r["b_or_above"], r["c"])
        )

    ordered = sorted(
        students.values(),
        key=lambda s: (
            s["grade_ordinal"],
            s["section"],
            s["paternal_surname"],
            s["maternal_surname"] or "",
            s["full_name"],
        ),  # fmt: skip
    )
    counts: dict[str, int] = dict.fromkeys(SITUATIONS, 0)
    per_section: dict[str, dict[str, int]] = {}
    per_grade: dict[str, dict[str, int]] = {}
    projections: dict[Any, Projection] = {}
    flagged: list[dict[str, Any]] = []
    for s in ordered:
        project = project_mid_cycle if s["rule"] == "mid" else project_end_of_cycle
        p = project(s["areas"])
        projections[s["student_id"]] = p
        counts[p.situation] += 1
        section = per_section.setdefault(s["section_name"], dict.fromkeys(SITUATIONS, 0))
        section[p.situation] += 1
        grade = per_grade.setdefault(s["grade_long"], dict.fromkeys(SITUATIONS, 0))
        grade[p.situation] += 1
        if p.situation != PROMOTED and (
            wanted_situation is None or p.situation == wanted_situation
        ):
            flagged.append({"alumno": s["full_name"], "seccion": s["section_name"],
                            "situacion_proyectada": p.situation, "motivo": p.reason,
                            **p.detail})  # fmt: skip
    rules = {s["rule"] for s in students.values()}
    result: dict[str, Any] = {
        "con_los_niveles_de": last["name"],
        "alcance": scope.describe(),
        "regla": " ".join(
            [RULE.format(term=last["name"])]
            + ([RULE_MID] if "mid" in rules else [])
            + ([RULE_END] if "end" in rules else [])
        ),
        "es_proyeccion": True,
        "alumnos_por_situacion": counts,
        **({"alumnos_por_situacion_y_grado": per_grade} if len(per_grade) > 1 else {}),
        **({"alumnos_por_situacion_y_seccion": per_section} if len(per_section) > 1 else {}),
        **rows_for_model(flagged),
    }
    if wanted_situation:
        result["filtro_situacion"] = wanted_situation
    if no_rule:
        result["grados_sin_proyeccion"] = sorted(no_rule)
        result["aviso"] = (
            "La proyección todavía no está disponible para "
            + ", ".join(sorted(no_rule))
            + ": solo se conoce la regla de secundaria."
        )

    block: dict[str, Any] | None = None
    if ordered and view in ("grafico_grado", "grafico_seccion"):
        by_sec = view == "grafico_seccion" or (len(per_grade) == 1 and len(per_section) > 1)
        block = _promotion_chart(ordered, projections, counts, last, scope, by_section=by_sec)
    elif flagged:
        title_suffix = f" ({wanted_situation})" if wanted_situation else ""
        block = blocks.table(
            f"Proyección de promoción con los niveles de {resolve.label(last)}{title_suffix}",
            ["Alumno", "Sección", "Situación proyectada", "Motivo"],
            [[f["alumno"], f["seccion"], f["situacion_proyectada"], f["motivo"]] for f in flagged],
            f"Proyección, no la situación oficial (se decide al cerrar el año) · "
            f"{scope.describe()}. Promoverían {counts[PROMOTED]}; irían a recuperación "
            f"{counts[RECOVERY]}; en riesgo de permanecer {counts[REPEAT]}.",
        )
    return outcome_with_blocks(result, args, block)


TOOL = Tool(
    name="proyeccion_de_promocion",
    description=(
        "Projects, for each secondary student, the promotion rule of their grade (RVM 048-2024, "
        "table 5.1.3.A) onto the levels of the last period with levels, as if the year ended "
        "there. 1st, 3rd and 4th grade: promoted with B or above in half or more of each área's "
        "competencies; would repeat with C in more than half of the competencies of 4 or more "
        "áreas. 2nd and 5th grade (end of cycle) are stricter: promoted only with no C at all and "
        "A or AD in half or more of the competencies of at least 3 áreas; would repeat with C in "
        'half or more of the competencies of 4 or more áreas. Otherwise "iría a recuperación". '
        "Each listed student comes with the reason. It is a projection, not the official result. "
        "Use it for who could repeat the grade or go to recovery, or how many students each "
        "situation has per grade/section. Supports filtering by situacion (permanecer / "
        "recuperacion) and on-demand summary charts via vista (grafico_grado / grafico_seccion)."
    ),
    status="Proyectando la promoción…",
    params={
        "grado": Param(resolve.GRADO_HINT),
        "seccion": Param(resolve.SECCION_HINT),
        "situacion": Param(
            "Filter the listed students to only 'permanecer' (en riesgo de permanecer) or "
            "'recuperacion' (iría a recuperación). Empty = both.",
            enum=tuple(SITUATION_FILTER_MAP),
        ),
        "vista": Param(
            "Block view when mostrar_bloque=true: 'detalle' (student list, default), "
            "'grafico_grado' (stacked bar chart by grade), or 'grafico_seccion' (stacked bar "
            "chart by section). Use a chart view only when the director asks for a chart.",
            enum=VIEWS,
        ),
        "mostrar_bloque": MOSTRAR_BLOQUE,
    },
    run=run,
    topic="proyección de promoción de secundaria (RVM 048-2024), con su motivo",
)
