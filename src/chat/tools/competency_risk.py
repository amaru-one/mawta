"""riesgo_por_competencia: students with C in the same competency in consecutive periods."""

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
    rows_for_model,
    students_by_group,
)
from mawta_schema import api_views as v

RULE = (
    "En riesgo = C en la misma competencia en periodos seguidos, terminando en el último periodo "
    "con niveles. La racha cuenta periodos consecutivos; un periodo sin nivel en esa competencia "
    "la corta."
)

VIEWS = ("detalle", "grafico_grado", "grafico_area")

MODEL_ROWS_FORMAT = (
    "Una fila por alumno, listados por grado, sección y apellido: no es un ranking. Si hay más "
    "alumnos que filas, aquí están los que tienen más competencias en C; los totales cuentan a "
    "todos. Cada competencia va por su código (el nombre está en nombres_competencias); «×N» marca "
    "una racha de N periodos y sin marca la racha es racha_minima. La racha termina en "
    "hasta_el_periodo. Códigos y marcas son solo para tu lectura: la tabla del director y su vista "
    "completa listan a los alumnos por grado, sección y apellido, con el nombre completo de cada "
    "competencia, su racha y sus periodos."
)


def compact_student_rows(
    found: list[dict[str, Any]], minimum: int
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """The compact rows the model reads, one per student, and the name of every competency code.
    When there are more students than MAX_MODEL_ROWS, the rows that reach the model are those of
    the students with the most competencies in C (then the longest streak), so a cut list drops
    the mildest cases; they are still listed by grade, section and surname, never as a ranking.
    The director's table keeps the full detail in the same order: names, streaks and periods
    repeated in every row made a whole-school answer ~47 KB for the model."""
    names: dict[str, str] = {}
    students: dict[Any, dict[str, Any]] = {}
    for position, r in enumerate(found):
        code = r["competency_code"]
        names.setdefault(code, r["competency_name"])
        student = students.setdefault(
            r["student_id"],
            {
                "alumno": r["full_name"],
                "seccion": r["section_name"],
                "competencias": [],
                "racha_max": 0,
                "position": position,
            },
        )
        student["competencias"].append(code if r["streak"] == minimum else f"{code}×{r['streak']}")
        student["racha_max"] = max(student["racha_max"], r["streak"])
    by_severity = sorted(
        students.values(),
        key=lambda s: (-len(s["competencias"]), -s["racha_max"], s["position"]),
    )
    chosen = {id(s) for s in by_severity[:MAX_MODEL_ROWS]}
    # Insertion order is found's order: grade, section, surname.
    ordered = [s for s in students.values() if id(s) in chosen] + [
        s for s in students.values() if id(s) not in chosen
    ]
    rows = [
        {
            "alumno": s["alumno"],
            "seccion": s["seccion"],
            "cantidad_competencias": len(s["competencias"]),
            "competencias": s["competencias"],
        }
        for s in ordered
    ]
    return rows, names


def _stage_label(stage: str | None) -> str:
    if not stage:
        return ""
    return stage[:1].upper() + stage[1:].lower()


def _grade_chart(
    found: list[dict[str, Any]],
    last: dict[str, Any],
    scope: resolve.Scope,
    minimum: int,
    total_students: int,
) -> dict[str, Any]:
    """Horizontal bar chart of distinct at-risk students per grade (or per section if one grade)."""
    by_grade: dict[tuple[int, str, str], set[Any]] = {}
    by_section: dict[tuple[int, str, str, str], set[Any]] = {}
    by_stage: dict[str, set[Any]] = {}
    for r in found:
        stage_lbl = _stage_label(r["stage"])
        by_stage.setdefault(stage_lbl, set()).add(r["student_id"])
        g_key = (r["grade_ordinal"], stage_lbl, r["grade_long"])
        by_grade.setdefault(g_key, set()).add(r["student_id"])
        s_key = (r["grade_ordinal"], r["section"], stage_lbl, r["section_name"])
        by_section.setdefault(s_key, set()).add(r["student_id"])

    summary: list[dict[str, Any]] = [
        {"etiqueta": "Alumnos en riesgo", "valor": total_students, "tono": "danger"}
    ]
    if len(by_stage) > 1:
        for stage_lbl, st_ids in by_stage.items():
            summary.append({"etiqueta": stage_lbl, "valor": len(st_ids), "tono": "neutral"})

    use_sections = len(by_grade) == 1 and len(by_section) > 1
    if use_sections:
        groups = [
            {"etiqueta": section_name, "valores": [len(st_ids)]}
            for (_, _, _, section_name), st_ids in sorted(by_section.items())
        ]
        subtitle = "por sección"
    else:
        show_stage = len(by_stage) > 1
        groups = [
            {
                **({"seccion": stage_lbl} if show_stage and stage_lbl else {}),
                "etiqueta": grade_long,
                "valores": [len(st_ids)],
            }
            for (_, stage_lbl, grade_long), st_ids in sorted(by_grade.items())
        ]
        subtitle = "por grado"

    group_label = groups[0]["etiqueta"] if len(groups) == 1 else subtitle
    return blocks.bars(
        f"Alumnos en riesgo por competencia ({group_label}): hasta {resolve.label(last)}",
        [{"clave": "alumnos", "etiqueta": "Alumnos en riesgo", "tono": "danger"}],
        groups,
        f"Alumnos únicos con C en la misma competencia en {minimum} o más periodos seguidos, "
        f"hasta {last['name']} · {scope.describe()}. Ordenado por grado.",
        summary=summary,
    )


def _area_chart(
    found: list[dict[str, Any]],
    last: dict[str, Any],
    scope: resolve.Scope,
    minimum: int,
    total_students: int,
) -> dict[str, Any]:
    """Horizontal bar chart of distinct at-risk students per curriculum área."""
    by_area: dict[str, tuple[int, set[Any]]] = {}
    for r in found:
        name = r["subject_name"]
        order, st_ids = by_area.setdefault(name, (r["subject_order"], set()))
        st_ids.add(r["student_id"])
    ordered = sorted(by_area.items(), key=lambda item: (-len(item[1][1]), item[1][0], item[0]))
    groups = [{"etiqueta": area, "valores": [len(st_ids)]} for area, (_, st_ids) in ordered]
    summary = [
        {"etiqueta": "Alumnos en riesgo", "valor": total_students, "tono": "danger"},
        {"etiqueta": "Casos (alumno × competencia)", "valor": len(found), "tono": "neutral"},
    ]
    title = (
        f"Alumnos en riesgo en {groups[0]['etiqueta']}: hasta {resolve.label(last)}"
        if len(groups) == 1
        else f"Alumnos en riesgo por área: hasta {resolve.label(last)}"
    )
    return blocks.bars(
        title,
        [{"clave": "alumnos", "etiqueta": "Alumnos en riesgo", "tono": "danger"}],
        groups,
        f"Alumnos únicos con racha de C ({minimum}+ periodos) en cada área, hasta {last['name']} · "
        f"{scope.describe()}. Un alumno puede aparecer en más de un área.",
        summary=summary,
    )


async def run(conn: AsyncConnection, args: Args) -> ToolOutcome:
    try:
        all_terms = await resolve.terms(conn)
        last = resolve.resolve_term(all_terms, None)
        scope = await resolve.resolve_scope(
            conn, args.get("grado"), args.get("seccion"), args.get("area")
        )
    except Clarify as c:
        return c.outcome()
    minimum = max(2, int(args.get("minimo") or 2))
    view = str(args.get("vista") or "detalle")
    L = v.levels.c
    # Every C of the year up to the last period with levels; the streak is counted below.
    c_terms: dict[tuple[Any, str], set[int]] = {}
    info: dict[tuple[Any, str], dict[str, Any]] = {}
    for r in await fetch_rows(
        conn,
        select(
            L.student_id,
            L.full_name,
            L.paternal_surname,
            L.maternal_surname,
            L.grade,
            L.grade_long,
            L.grade_ordinal,
            L.stage,
            L.section,
            L.section_name,
            L.subject_name,
            L.subject_order,
            L.competency_code,
            L.competency_name,
            L.competency_order,
            L.term_sequence,
        ).where(  # fmt: skip
            L.academic_year_status == "active",
            L.level == "C",
            L.term_sequence <= last["sequence"],
            *scope.where(v.levels),
        ),
    ):
        key = (r["student_id"], r["competency_code"])
        c_terms.setdefault(key, set()).add(r["term_sequence"])
        if r["term_sequence"] == last["sequence"]:
            info[key] = r  # the section of the latest period
    names = {t["sequence"]: resolve.label(t) for t in all_terms}

    found: list[dict[str, Any]] = []
    for key, r in info.items():
        streak = 0
        while last["sequence"] - streak in c_terms[key]:
            streak += 1
        if streak >= minimum:
            seqs = range(last["sequence"] - streak + 1, last["sequence"] + 1)
            found.append({**r, "streak": streak, "periods": [names[s] for s in seqs]})
    found.sort(
        key=lambda r: (
            r["grade_ordinal"],
            r["section"],
            r["paternal_surname"],
            r["maternal_surname"] or "",
            r["full_name"],
            r["subject_order"],
            r["competency_order"],
        )  # fmt: skip
    )

    # Group rows 1-per-student so the director's table stays consistent with alumnos_con_c and
    # promotion. The model reads its own compact rows instead (compact_student_rows).
    grouped_students: dict[Any, dict[str, Any]] = {}
    for r in found:
        student = grouped_students.setdefault(
            r["student_id"],
            {
                "alumno": r["full_name"],
                "seccion": r["section_name"],
                "competencias": [],
            },
        )
        student["competencias"].append(
            {
                "competencia": f"{r['competency_code']} · {r['competency_name']}",
                "racha": r["streak"],
                "periodos": r["periods"],
            }
        )
    student_rows = [
        {
            "alumno": s["alumno"],
            "seccion": s["seccion"],
            "cantidad_competencias": len(s["competencias"]),
            "competencias": s["competencias"],
        }
        for s in grouped_students.values()
    ]
    model_rows, competency_names = compact_student_rows(found, minimum)

    by_competency: dict[str, int] = {}
    by_grade_sets: dict[str, set[Any]] = {}
    by_area_sets: dict[str, set[Any]] = {}
    for r in found:
        by_competency[r["competency_code"]] = by_competency.get(r["competency_code"], 0) + 1
        by_grade_sets.setdefault(r["grade_long"], set()).add(r["student_id"])
        by_area_sets.setdefault(r["subject_name"], set()).add(r["student_id"])

    total_students = len(student_rows)
    result: dict[str, Any] = {
        "hasta_el_periodo": last["name"],
        "alcance": scope.describe(),
        "regla": RULE,
        "racha_minima": minimum,
        "alumnos_en_riesgo": total_students,
        "total_casos_en_riesgo": len(found),
        "casos_por_competencia": by_competency,
        **(
            {"alumnos_por_grado": {k: len(v) for k, v in by_grade_sets.items()}}
            if len(by_grade_sets) > 1
            else {}
        ),
        **(
            {
                "alumnos_por_area": {
                    k: len(v)
                    for k, v in sorted(
                        by_area_sets.items(), key=lambda item: (-len(item[1]), item[0])
                    )
                }
            }
            if len(by_area_sets) > 1
            else {}
        ),
        **students_by_group(found),
        **rows_for_model(model_rows),
    }
    if model_rows:
        result["formato_competencias"] = MODEL_ROWS_FORMAT
        result["nombres_competencias"] = {
            code: competency_names[code]
            for code in dict.fromkeys(
                code.split("×")[0] for row in result["filas"] for code in row["competencias"]
            )
        }

    block: dict[str, Any] | None = None
    if found:
        if view == "grafico_grado":
            block = _grade_chart(found, last, scope, minimum, total_students)
        elif view == "grafico_area":
            block = _area_chart(found, last, scope, minimum, total_students)
        else:
            block = blocks.table(
                f"Alumnos en riesgo por competencia: hasta {resolve.label(last)}",
                ["Alumno", "Sección", "Competencias", "Detalle"],
                [
                    [
                        s["alumno"],
                        s["seccion"],
                        s["cantidad_competencias"],
                        "; ".join(
                            f"{c['competencia']} ({c['racha']}: {', '.join(c['periodos'])})"
                            for c in s["competencias"]
                        ),
                    ]
                    for s in student_rows
                ],
                f"C en la misma competencia en {minimum} o más periodos seguidos, hasta "
                f"{last['name']} · {scope.describe()}. {total_students} alumnos, {len(found)} "
                "casos.",
            )
    return outcome_with_blocks(result, args, block)


TOOL = Tool(
    name="riesgo_por_competencia",
    description=(
        "Lists students at risk in a competency: those with C in the same competency in two or "
        "more consecutive periods, ending in the last period with levels. The streak counts "
        "consecutive periods; a period with no level in that competency breaks it. Use it for "
        '"en riesgo", "C seguidas" or "dos trimestres en C", and to find which grades, áreas or '
        "competencies concentrate persistent difficulty. "
        "Supports on-demand summary charts via vista (grafico_grado or grafico_area) when the "
        "director explicitly asks for a chart."
    ),
    status="Buscando rachas de C…",
    params={
        "grado": Param(resolve.GRADO_HINT),
        "seccion": Param(resolve.SECCION_HINT),
        "area": Param(resolve.AREA_HINT),
        "minimo": Param("Shortest streak to list, in periods (default 2).", kind="integer"),
        "vista": Param(
            "Block view when mostrar_bloque=true: 'detalle' (student list, default), "
            "'grafico_grado' (compact bar chart by grade/section), or 'grafico_area' (compact "
            "bar chart by área). Use a chart view only when the director asks for a chart.",
            enum=VIEWS,
        ),
        "mostrar_bloque": MOSTRAR_BLOQUE,
    },
    run=run,
    topic="alumnos en riesgo: C en la misma competencia en periodos seguidos",
)
