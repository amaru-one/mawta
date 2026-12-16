"""evolucion_temporal: multi-period achievement-level evolution (A+AD and C across all periods
with levels) and weekly ISO attendance evolution, rendered as a protocol v1 `lineas` block."""

from datetime import date, timedelta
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

INDICATORS = ("logro", "asistencia_semanal")
METRICS = ("logro", "c")
GROUPINGS = ("total", "area", "seccion", "competencia")
MAX_CHART_SERIES = 6

_MONTHS_SHORT = (
    "ene",
    "feb",
    "mar",
    "abr",
    "may",
    "jun",
    "jul",
    "ago",
    "sep",
    "oct",
    "nov",
    "dic",
)
_SERIES_TONES = ("accent", "ad", "b", "c", "a", "muted")

RULE_LOGRO = (
    "Muestra la evolución acumulada de los cuatro niveles de logro vigentes (AD, A, B y C) a lo "
    "largo de todos los periodos con niveles registrados del año activo, en el mismo alcance. "
    "Los porcentajes de AD, A, B y C se calculan sobre los niveles registrados de cada periodo "
    "(alumno × competencia); las variaciones están en puntos porcentuales (último − primero). "
    "Describe cada porcentaje nombrando siempre su nivel (AD, A, B o C), sin agrupar en A + AD. "
    "Sin nivel no se cuenta y nunca es C."
)

RULE_ATTENDANCE = (
    "Muestra la evolución semanal (semanas calendario iniciando en lunes) de la tasa de "
    "asistencia = (presentes + tardanzas) / total de registros de cada semana en el alcance "
    "indicado. Las ausencias justificadas y autorizadas no cuentan en contra del estudiante."
)


def _parse_date(value: str | None, name: str) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        raise Clarify(f'{name} "{value}" debe tener formato AAAA-MM-DD.', []) from None


def _week_label(monday: date, *, include_year: bool) -> str:
    base = f"{monday.day:02d} {_MONTHS_SHORT[monday.month - 1]}"
    return f"{base} {monday.year}" if include_year else base


_LEVEL_LABELS = (
    ("AD", "AD · Logro destacado", "ad"),
    ("A", "A · Logro esperado", "a"),
    ("B", "B · En proceso", "b"),
    ("C", "C · En inicio", "c"),
)


def _level_series(per_period_levels: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build the four official AD/A/B/C percentage series from accumulated per-period totals."""
    out: list[dict[str, Any]] = []
    for idx, (_code, label, tone) in enumerate(_LEVEL_LABELS):
        out.append(
            {
                "etiqueta": label,
                "valores": [
                    (p["porcentajes"][idx] if idx < len(p.get("porcentajes") or []) else None)
                    for p in per_period_levels
                ],
                "tono": tone,
            }
        )
    return out


def _span_delta(values: list[float | None]) -> float | None:
    present = [v for v in values if v is not None]
    if len(present) < 2:
        return None
    return round(present[-1] - present[0], 1)


async def _run_logro(
    conn: AsyncConnection,
    args: Args,
    all_terms: list[dict[str, Any]],
    scope: resolve.Scope,
) -> ToolOutcome:
    with_levels = [t for t in all_terms if t["has_levels"]]
    if not with_levels:
        return ToolOutcome(
            result={
                "indicador": "logro",
                "alcance": scope.describe(),
                "sin_datos": (
                    "Ningún periodo del año activo tiene todavía niveles de logro para graficar "
                    "su evolución."
                ),
            }
        )
    if len(with_levels) < 2:
        return ToolOutcome(
            result={
                "indicador": "logro",
                "alcance": scope.describe(),
                "sin_datos": (
                    f"Solo {with_levels[0]['name']} tiene niveles de logro en el año activo; "
                    "se necesitan al menos dos periodos con niveles para ver la evolución."
                ),
            }
        )

    agrupar_por = str(args.get("agrupar_por") or "total")
    metrica = str(args.get("metrica") or "logro")
    x_labels = [resolve.label(t) for t in with_levels]
    first_term, last_term = with_levels[0], with_levels[-1]
    missing_terms = resolve.open_terms_without_levels(all_terms)
    missing_note = resolve.periods_without_levels_note(missing_terms)

    # Idea A: competency-level evolution collapses to accumulated scope AD/A/B/C levels so
    # competencies evaluated in only one term are never misread as evolution or unlabelled A+AD %.
    redirected_competencia = agrupar_por == "competencia"
    if agrupar_por in ("total", "competencia"):
        inner_group = levels.default_grouping(scope)
        summaries = [await levels.summarize(conn, t, scope, inner_group) for t in with_levels]
        per_period: list[dict[str, Any]] = []
        per_period_levels: list[dict[str, Any]] = []
        for term, summary in zip(with_levels, summaries, strict=True):
            total = summary.total()
            count_total = sum(total.counts)
            pcts = levels.percentages(total.counts) if count_total else {}
            per_period.append(
                {
                    "periodo": term["name"],
                    "etiqueta": resolve.label(term),
                    **dict(zip(blocks.LEVELS, total.counts, strict=True)),
                    "total_niveles": count_total,
                    "porcentaje_AD": pcts["porcentaje_AD"] if count_total else None,
                    "porcentaje_A": pcts["porcentaje_A"] if count_total else None,
                    "porcentaje_B": pcts["porcentaje_B"] if count_total else None,
                    "porcentaje_C": pcts["porcentaje_C"] if count_total else None,
                    "alumnos_evaluados": total.students,
                    "alumnos_con_C": total.students_with_c,
                }
            )
            per_period_levels.append(
                {
                    "etiqueta": resolve.label(term),
                    "periodo": term["name"],
                    "valores": list(total.counts),
                    "porcentajes": (
                        [
                            pcts["porcentaje_AD"],
                            pcts["porcentaje_A"],
                            pcts["porcentaje_B"],
                            pcts["porcentaje_C"],
                        ]
                        if count_total
                        else [None, None, None, None]
                    ),
                    "total_niveles": count_total,
                }
            )

        non_empty = [p for p in per_period if p["total_niveles"] > 0]
        if not non_empty:
            return ToolOutcome(
                result={
                    "indicador": "logro",
                    "periodo_inicial": first_term["name"],
                    "periodo_final": last_term["name"],
                    "alcance": scope.describe(),
                    "sin_datos": f"No hay niveles de logro registrados para {scope.describe()}.",
                }
            )

        span_variation: dict[str, Any] = {}
        if len(non_empty) >= 2:
            p0, p1 = non_empty[0], non_empty[-1]
            span_variation = {
                "var_AD_pp": round(p1["porcentaje_AD"] - p0["porcentaje_AD"], 1),
                "var_A_pp": round(p1["porcentaje_A"] - p0["porcentaje_A"], 1),
                "var_B_pp": round(p1["porcentaje_B"] - p0["porcentaje_B"], 1),
                "var_C_pp": round(p1["porcentaje_C"] - p0["porcentaje_C"], 1),
                "alumnos_con_C": p1["alumnos_con_C"] - p0["alumnos_con_C"],
                "alumnos_evaluados": p1["alumnos_evaluados"] - p0["alumnos_evaluados"],
            }

        step_variations: list[dict[str, Any]] = []
        for prev, curr in zip(per_period, per_period[1:], strict=False):
            if prev["total_niveles"] > 0 and curr["total_niveles"] > 0:
                step_variations.append(
                    {
                        "tramo": f"{prev['etiqueta']} → {curr['etiqueta']}",
                        "var_AD_pp": round(curr["porcentaje_AD"] - prev["porcentaje_AD"], 1),
                        "var_A_pp": round(curr["porcentaje_A"] - prev["porcentaje_A"], 1),
                        "var_B_pp": round(curr["porcentaje_B"] - prev["porcentaje_B"], 1),
                        "var_C_pp": round(curr["porcentaje_C"] - prev["porcentaje_C"], 1),
                        "var_alumnos_con_C": curr["alumnos_con_C"] - prev["alumnos_con_C"],
                    }
                )

        series = _level_series(per_period_levels)
        result: dict[str, Any] = {
            "indicador": "logro",
            "periodo_inicial": first_term["name"],
            "periodo_final": last_term["name"],
            "periodos": [t["name"] for t in with_levels],
            "alcance": scope.describe(),
            "agrupado_por": "total",
            "que_muestra_el_grafico": (
                "Distribución acumulada de los cuatro niveles de logro (AD, A, B y C) por periodo "
                "en este alcance."
            ),
            "regla": RULE_LOGRO,
            "por_periodo": per_period,
            "variacion_total": span_variation,
            "variaciones_por_tramo": step_variations,
        }
        if redirected_competencia:
            result["nota_agrupacion"] = (
                "La evolución muestra el acumulado de los cuatro niveles (AD, A, B y C) del "
                "alcance por periodo en lugar de competencias individuales."
            )
        if missing_terms:
            result["periodos_sin_niveles"] = missing_terms
        chart = blocks.trend_lines(
            f"Evolución de niveles de logro: {x_labels[0]} a {x_labels[-1]}",
            x_labels,
            series,
            (
                f"{first_term['name']} a {last_term['name']} · {scope.describe()}. "
                "Acumulado de niveles de logro del alcance por periodo (alumno × competencia); "
                f"sin nivel no se cuenta.{missing_note}"
            ),
            unit="%",
            categorias=list(blocks.LEVELS),
            por_periodo_niveles=per_period_levels,
        )
        return outcome_with_blocks(result, args, chart)

    # Grouped factual breakdown for the model (area, seccion, competencia).
    # The visual evolution chart always renders the accumulated scope achievement levels (AD-C)
    # by period so competencies worked only once in the year are never plotted as fake evolution.
    summaries = [await levels.summarize(conn, t, scope, agrupar_por) for t in with_levels]
    names: list[str] = []
    for summary in summaries:
        for group in summary.groups:
            if group.name not in names:
                names.append(group.name)
    if not names:
        return ToolOutcome(
            result={
                "indicador": "logro",
                "periodo_inicial": first_term["name"],
                "periodo_final": last_term["name"],
                "alcance": scope.describe(),
                "sin_datos": f"No hay niveles de logro registrados para {scope.describe()}.",
            }
        )

    metric_key = "porcentaje_logro" if metrica == "logro" else "porcentaje_C"
    group_rows: list[dict[str, Any]] = []
    for name in names:
        vals: list[float | None] = []
        by_label: dict[str, float | None] = {}
        for x_lbl, summary in zip(x_labels, summaries, strict=True):
            g = summary.group(name)
            if g is not None and sum(g.counts) > 0:
                pcts_g = levels.percentages(g.counts)
                val = pcts_g[metric_key]
            else:
                val = None
            vals.append(val)
            by_label[x_lbl] = val
        group_rows.append(
            {
                "grupo": name,
                "valores_por_periodo": by_label,
                "variacion_total_pp": _span_delta(vals),
            }
        )

    per_period_grouped: list[dict[str, Any]] = []
    per_period_levels_grouped: list[dict[str, Any]] = []
    for term, summary in zip(with_levels, summaries, strict=True):
        total_g = summary.total()
        count_total_g = sum(total_g.counts)
        pcts_tot = levels.percentages(total_g.counts) if count_total_g else {}
        per_period_grouped.append(
            {
                "periodo": term["name"],
                "etiqueta": resolve.label(term),
                **dict(zip(blocks.LEVELS, total_g.counts, strict=True)),
                "total_niveles": count_total_g,
                "porcentaje_AD": pcts_tot["porcentaje_AD"] if count_total_g else None,
                "porcentaje_A": pcts_tot["porcentaje_A"] if count_total_g else None,
                "porcentaje_B": pcts_tot["porcentaje_B"] if count_total_g else None,
                "porcentaje_C": pcts_tot["porcentaje_C"] if count_total_g else None,
            }
        )
        per_period_levels_grouped.append(
            {
                "etiqueta": resolve.label(term),
                "periodo": term["name"],
                "valores": list(total_g.counts),
                "porcentajes": (
                    [
                        pcts_tot["porcentaje_AD"],
                        pcts_tot["porcentaje_A"],
                        pcts_tot["porcentaje_B"],
                        pcts_tot["porcentaje_C"],
                    ]
                    if count_total_g
                    else [None, None, None, None]
                ),
                "total_niveles": count_total_g,
            }
        )

    result = {
        "indicador": "logro",
        "metrica": metrica,
        "periodo_inicial": first_term["name"],
        "periodo_final": last_term["name"],
        "periodos": [t["name"] for t in with_levels],
        "alcance": scope.describe(),
        "agrupado_por": agrupar_por,
        "que_muestra_el_grafico": (
            "Distribución acumulada de los cuatro niveles de logro (AD, A, B y C) por periodo "
            "en este alcance."
        ),
        "por_periodo": per_period_grouped,
        "regla": RULE_LOGRO,
        **rows_for_model(group_rows),
    }
    if missing_terms:
        result["periodos_sin_niveles"] = missing_terms
    chart = blocks.trend_lines(
        f"Evolución de niveles de logro: {x_labels[0]} a {x_labels[-1]}",
        x_labels,
        _level_series(per_period_levels_grouped),
        (
            f"{first_term['name']} a {last_term['name']} · {scope.describe()}. "
            "Acumulado de niveles de logro del alcance por periodo (alumno × competencia); "
            f"sin nivel no se cuenta.{missing_note}"
        ),
        unit="%",
        categorias=list(blocks.LEVELS),
        por_periodo_niveles=per_period_levels_grouped,
    )
    return outcome_with_blocks(result, args, chart)


async def _run_weekly_attendance(
    conn: AsyncConnection,
    args: Args,
    all_terms: list[dict[str, Any]],
    scope: resolve.Scope,
) -> ToolOutcome:
    agrupar_por = str(args.get("agrupar_por") or "total")
    if agrupar_por == "competencia":
        raise Clarify(
            "La evolución semanal de asistencia no se agrupa por competencia; usa total, seccion "
            "o area.",
            ["total", "seccion", "area"],
        )

    desde = _parse_date(args.get("desde"), "desde")
    hasta = _parse_date(args.get("hasta"), "hasta")
    term = (
        resolve.resolve_active_term(all_terms, args.get("periodo"))
        if (args.get("periodo") or (desde is None and hasta is None))
        else None
    )

    AR = v.attendance.c

    async def load(term_filter: dict[str, Any] | None) -> list[dict[str, Any]]:
        conds: list[Any] = [AR.academic_year_status == "active", *scope.where(v.attendance)]
        if term_filter is not None:
            conds.append(AR.term_id == term_filter["id"])
        if desde is not None:
            conds.append(AR.session_date >= desde)
        if hasta is not None:
            conds.append(AR.session_date <= hasta)
        return await fetch_rows(
            conn,
            select(
                AR.session_date,
                AR.grade_ordinal,
                AR.section,
                AR.section_name,
                AR.subject_order,
                AR.subject_name,
                AR.status,
            )
            .where(*conds)
            .order_by(AR.session_date, AR.grade_ordinal, AR.section, AR.subject_order),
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
                f"{term['name']} todavía no tiene registros de asistencia; esta evolución cubre "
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
    if not rows:
        return ToolOutcome(
            result={
                "indicador": "asistencia_semanal",
                "periodo": period_label,
                "alcance": scope.describe(),
                "sin_datos": (
                    f"No hay registros de asistencia para {scope.describe()} en {period_label}."
                ),
            }
        )

    mondays_set: set[date] = set()
    for r in rows:
        d: date = r["session_date"]
        mondays_set.add(d - timedelta(days=d.weekday()))
    mondays = sorted(mondays_set)
    include_year = len({m.year for m in mondays}) > 1
    x_labels = [_week_label(m, include_year=include_year) for m in mondays]

    total_reg = len(rows)
    total_pres = sum(1 for r in rows if r["status"] == "present")
    total_late = sum(1 for r in rows if r["status"] == "late")
    total_abs = sum(1 for r in rows if r["status"] == "absent")
    total_just = sum(1 for r in rows if r["status"] in ("excused", "justified"))
    totales = {
        "semanas": len(mondays),
        "registros": total_reg,
        "presentes": total_pres,
        "tardanzas": total_late,
        "faltas_injustificadas": total_abs,
        "justificadas": total_just,
        "porcentaje_asistencia": levels.percent(total_pres + total_late, total_reg),
    }

    if agrupar_por == "total":
        buckets: dict[date, dict[str, int]] = {
            m: {"registros": 0, "presentes": 0, "tardanzas": 0, "faltas": 0, "justificadas": 0}
            for m in mondays
        }
        for r in rows:
            d = r["session_date"]
            b = buckets[d - timedelta(days=d.weekday())]
            b["registros"] += 1
            st = r["status"]
            if st == "present":
                b["presentes"] += 1
            elif st == "late":
                b["tardanzas"] += 1
            elif st == "absent":
                b["faltas"] += 1
            elif st in ("excused", "justified"):
                b["justificadas"] += 1

        weeks_out: list[dict[str, Any]] = []
        vals: list[float | None] = []
        for monday, lbl in zip(mondays, x_labels, strict=True):
            b = buckets[monday]
            pct = levels.percent(b["presentes"] + b["tardanzas"], b["registros"])
            vals.append(pct)
            weeks_out.append(
                {
                    "semana_inicio": monday.isoformat(),
                    "etiqueta": lbl,
                    "registros": b["registros"],
                    "presentes": b["presentes"],
                    "tardanzas": b["tardanzas"],
                    "faltas_injustificadas": b["faltas"],
                    "justificadas": b["justificadas"],
                    "porcentaje_asistencia": pct,
                }
            )

        result: dict[str, Any] = {
            "indicador": "asistencia_semanal",
            "periodo": period_label,
            "alcance": scope.describe(),
            "agrupado_por": "total",
            "regla": RULE_ATTENDANCE,
            "totales": totales,
            "variacion_total_pp": _span_delta(vals),
            **rows_for_model(weeks_out),
        }
        if period_note:
            result["aviso_periodo"] = period_note
        chart = blocks.trend_lines(
            f"Evolución semanal de asistencia: {period_label}",
            x_labels,
            [{"etiqueta": "Asistencia (%)", "valores": vals, "tono": "accent"}],
            (
                f"{period_label} · {scope.describe()}. {len(mondays)} semanas; tasa = "
                "(presentes + tardanzas) / total de registros."
            ),
            unit="%",
        )
        return outcome_with_blocks(result, args, chart)

    # Grouped weekly attendance (seccion or area)
    group_order: list[str] = []
    seen_groups: set[str] = set()
    by_group_week: dict[tuple[str, date], list[int]] = {}  # [attended, total]
    ordered_rows = (
        sorted(rows, key=lambda r: (r["grade_ordinal"], r["section"], r["section_name"]))
        if agrupar_por == "seccion"
        else sorted(rows, key=lambda r: (r["subject_order"], r["subject_name"]))
    )
    for r in ordered_rows:
        g_name = str(r["section_name"] if agrupar_por == "seccion" else r["subject_name"])
        if g_name not in seen_groups:
            seen_groups.add(g_name)
            group_order.append(g_name)
        d = r["session_date"]
        monday = d - timedelta(days=d.weekday())
        pair = by_group_week.setdefault((g_name, monday), [0, 0])
        pair[1] += 1
        if r["status"] in ("present", "late"):
            pair[0] += 1

    group_rows: list[dict[str, Any]] = []
    chart_series: list[dict[str, Any]] = []
    for idx, g_name in enumerate(group_order):
        vals = []
        by_lbl: dict[str, float | None] = {}
        for monday, lbl in zip(mondays, x_labels, strict=True):
            pair = by_group_week.get((g_name, monday))
            pct = levels.percent(pair[0], pair[1]) if pair and pair[1] else None
            vals.append(pct)
            by_lbl[lbl] = pct
        group_rows.append(
            {
                "grupo": g_name,
                "porcentaje_por_semana": by_lbl,
                "variacion_total_pp": _span_delta(vals),
            }
        )
        if idx < MAX_CHART_SERIES:
            chart_series.append(
                {
                    "etiqueta": g_name,
                    "valores": vals,
                    "tono": _SERIES_TONES[idx % len(_SERIES_TONES)],
                }
            )

    extra_note = (
        f" El gráfico muestra las primeras {MAX_CHART_SERIES} de {len(group_order)} series; "
        "filtra por grado o sección para ver otras."
        if len(group_order) > MAX_CHART_SERIES
        else ""
    )
    result = {
        "indicador": "asistencia_semanal",
        "periodo": period_label,
        "alcance": scope.describe(),
        "agrupado_por": agrupar_por,
        "semanas": x_labels,
        "regla": RULE_ATTENDANCE,
        "totales": totales,
        **rows_for_model(group_rows),
    }
    if period_note:
        result["aviso_periodo"] = period_note
    title = (
        f"Evolución semanal de asistencia en {chart_series[0]['etiqueta']}: {period_label}"
        if len(chart_series) == 1
        else f"Evolución semanal de asistencia por {levels.GROUPING_LABEL[agrupar_por]}: {period_label}"
    )
    chart = blocks.trend_lines(
        title,
        x_labels,
        chart_series,
        (
            f"{period_label} · {scope.describe()}. {len(mondays)} semanas; tasa = "
            f"(presentes + tardanzas) / total.{extra_note}"
        ),
        unit="%",
    )
    return outcome_with_blocks(result, args, chart)


async def run(conn: AsyncConnection, args: Args) -> ToolOutcome:
    try:
        all_terms = await resolve.terms(conn)
        scope = await resolve.resolve_scope(
            conn, args.get("grado"), args.get("seccion"), args.get("area")
        )
        indicador = str(args.get("indicador") or "logro")
        if indicador == "asistencia_semanal":
            return await _run_weekly_attendance(conn, args, all_terms, scope)
        return await _run_logro(conn, args, all_terms, scope)
    except Clarify as c:
        return c.outcome()


TOOL = Tool(
    name="evolucion_temporal",
    description=(
        "Builds temporal trend data and its visual chart (`lineas`): either accumulated "
        "achievement-level evolution across every period with levels in the active year "
        "(indicador='logro': the four official levels AD, A, B and C across periods for the "
        "requested scope; always leave agrupar_por='total' for achievement-level evolution) or "
        "weekly ISO attendance evolution (indicador='asistencia_semanal': weekly attendance % "
        "across a period, date range or active year, overall or by seccion/area). "
        "Use it for multi-period trajectories, trends over the year, or weekly attendance curves; "
        "for a direct two-period comparison use comparar_periodos."
    ),
    status="Calculando evolución temporal…",
    params={
        "indicador": Param(
            'What trend to chart: "logro" (multi-period accumulated AD, A, B and C distribution '
            'across periods with levels, default) or "asistencia_semanal" (weekly attendance rate).',
            enum=INDICATORS,
        ),
        "metrica": Param(
            'Only when indicador="logro" and agrupar_por is "area" or "seccion": "logro" or "c".',
            enum=METRICS,
        ),
        "periodo": Param(
            'Only for indicador="asistencia_semanal" when the director named a period '
            '("actual", "último cerrado" or its name).'
        ),
        "desde": Param('Start date YYYY-MM-DD (only for indicador="asistencia_semanal").'),
        "hasta": Param('End date YYYY-MM-DD (only for indicador="asistencia_semanal").'),
        "grado": Param(resolve.GRADO_HINT),
        "seccion": Param(resolve.SECCION_HINT),
        "area": Param(resolve.AREA_HINT),
        "agrupar_por": Param(
            'Default "total" (always use "total" for achievement-level evolution). '
            '"area" or "seccion" only when explicitly comparing weekly attendance by group.',
            enum=GROUPINGS,
        ),
        "mostrar_bloque": MOSTRAR_BLOQUE,
    },
    run=run,
    topic=(
        "evolución temporal: distribución acumulada de niveles de logro (AD, A, B y C) a lo largo "
        "de los periodos del año y asistencia semanal"
    ),
)
