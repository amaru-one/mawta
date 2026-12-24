"""The blocks a tool can show the director (protocol v1): tabla, barras, barras_apiladas,
barras_variacion, matriz, lineas, enlace_bloque (the lightweight link emitted when a saved block is
too large to render inline in the chat), and sugerencias_visuales (buttons to open a chart the
director has not seen, only in the views its data allows).

The tool builds the block from the database and picks its kind; the model only decides whether to
show it (mostrar_bloque) and, where supported, which view (vista), never what it contains.
"""

import math
from typing import Any
from uuid import UUID

LEVELS = ("AD", "A", "B", "C")

# Visual inline limits: blocks above these thresholds are kept in full inside chat.messages.blocks
# but projected as a compact enlace_bloque link in the chat thread so mobile and desktop threads
# stay scannable.
MAX_INLINE_ROWS = 15
MAX_INLINE_GROUPS = 15

_BAR_KINDS = frozenset({"barras", "barras_apiladas", "barras_variacion"})

# What the button that opens each chart view says.
VIEW_LABELS = {
    "dona": "Ver en dona",
    "barras": "Ver en barras",
    "barras_apiladas": "Ver en barras",
    "lineas": "Ver en líneas",
}


def table(title: str, columns: list[str], rows: list[list[Any]], note: str) -> dict[str, Any]:
    return {"tipo": "tabla", "titulo": title, "columnas": columns, "filas": rows, "nota": note}


def bars(
    title: str,
    series: list[dict[str, str]],
    groups: list[dict[str, Any]],
    note: str,
    summary: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Horizontal single-series or proportional stacked bars, with optional KPI summary chips."""
    out: dict[str, Any] = {
        "tipo": "barras",
        "titulo": title,
        "series": series,
        "grupos": groups,
        "nota": note,
    }
    if summary:
        out["resumen"] = summary
    return out


def stacked_bars(
    title: str,
    groups: list[tuple[str, list[int]]],
    note: str,
    *,
    total: tuple[str, list[int]] | None = None,
) -> dict[str, Any]:
    """One bar per group, split into AD/A/B/C counts (drawn at 100 %), with optional scope total."""
    out: dict[str, Any] = {
        "tipo": "barras_apiladas",
        "titulo": title,
        "categorias": list(LEVELS),
        "grupos": [{"etiqueta": label, "valores": values} for label, values in groups],
        "nota": note,
    }
    if total is not None:
        out["total"] = {"etiqueta": total[0], "valores": total[1]}
    return out


def delta_bars(
    title: str,
    period_start: str,
    period_end: str,
    groups: list[dict[str, Any]],
    total: dict[str, Any],
    note: str,
    *,
    categorias: list[str] | None = None,
) -> dict[str, Any]:
    """Period-to-period achievement-level comparison per group with full AD/A/B/C counts per
    period."""
    out: dict[str, Any] = {
        "tipo": "barras_variacion",
        "titulo": title,
        "periodo_inicial": period_start,
        "periodo_final": period_end,
        "grupos": groups,
        "total": total,
        "nota": note,
    }
    if categorias:
        out["categorias"] = list(categorias)
    return out


def matrix(
    title: str, columns: list[str], rows: list[tuple[str, str, list[str | None]]], note: str
) -> dict[str, Any]:
    """Rows (grouped under a heading) × columns, one value per cell; None is an empty cell."""
    return {
        "tipo": "matriz",
        "titulo": title,
        "columnas": columns,
        "filas": [
            {"grupo": group, "etiqueta": label, "celdas": cells} for group, label, cells in rows
        ],
        "nota": note,
    }


def trend_lines(
    title: str,
    x_labels: list[str],
    series: list[dict[str, Any]],
    note: str,
    *,
    unit: str = "%",
    categorias: list[str] | None = None,
    por_periodo_niveles: list[dict[str, Any]] | None = None,
    series_por_metrica: dict[str, list[dict[str, Any]]] | None = None,
    grupos_niveles: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Multi-point temporal series (periods or ISO weeks); None is a missing point, never 0.
    Optional enriched level matrices allow the frontend to render bars, donuts or alternative
    metrics deterministically without another model call."""
    out: dict[str, Any] = {
        "tipo": "lineas",
        "titulo": title,
        "eje_x": x_labels,
        "unidad": unit,
        "series": series,
        "nota": note,
    }
    if categorias:
        out["categorias"] = list(categorias)
    if por_periodo_niveles:
        out["por_periodo_niveles"] = por_periodo_niveles
    if series_por_metrica:
        out["series_por_metrica"] = series_por_metrica
    if grupos_niveles:
        out["grupos_niveles"] = grupos_niveles
    return out


def _signed_delta(value: Any) -> str | None:
    if not isinstance(value, (int, float)):
        return None
    rounded = round(float(value), 1)
    if rounded == 0:
        return "0.0"
    return f"{'+' if rounded > 0 else ''}{rounded:.1f}"


def as_table(block: dict[str, Any]) -> dict[str, Any]:
    """Deterministically project any visual data block into a standalone `tabla` block.

    Used when the director explicitly asks for a table (e.g. "en tabla", "muéstrame una tabla")
    so tables render directly without chart chrome or view toggles. Blocks that are already
    `tabla` or `enlace_bloque` are returned unchanged.
    """
    kind = block.get("tipo")
    if kind in ("tabla", "enlace_bloque", "texto", "error"):
        return block
    title = str(block.get("titulo") or "")
    note = str(block.get("nota") or "")

    if kind == "barras_apiladas":
        categories = [str(c) for c in (block.get("categorias") or LEVELS)]
        rows: list[list[Any]] = []
        for g in block.get("grupos") or []:
            vals = [
                g["valores"][i] if i < len(g.get("valores") or []) else 0
                for i in range(len(categories))
            ]
            rows.append(
                [g.get("etiqueta", ""), *vals, sum(v for v in vals if isinstance(v, (int, float)))]
            )
        total = block.get("total")
        if isinstance(total, dict) and len(rows) > 1:
            tvals = [
                total["valores"][i] if i < len(total.get("valores") or []) else 0
                for i in range(len(categories))
            ]
            rows.append(
                [
                    total.get("etiqueta", "Total"),
                    *tvals,
                    sum(v for v in tvals if isinstance(v, (int, float))),
                ]
            )
        return table(title, ["Grupo", *categories, "Total"], rows, note)

    if kind == "barras_variacion":
        a = str(block.get("periodo_inicial") or "Inicial")
        b = str(block.get("periodo_final") or "Final")
        categories = [str(c) for c in (block.get("categorias") or LEVELS)]
        grupos = [g for g in (block.get("grupos") or []) if isinstance(g, dict)]
        has_level_counts = any(
            isinstance(g.get("niveles_inicial"), list) or isinstance(g.get("niveles_final"), list)
            for g in grupos
        )
        if has_level_counts:
            rows: list[list[Any]] = []
            for g in grupos:
                for period_lbl, key in ((a, "niveles_inicial"), (b, "niveles_final")):
                    counts = g.get(key)
                    if not isinstance(counts, list):
                        continue
                    vals = [counts[i] if i < len(counts) else 0 for i in range(len(categories))]
                    total_c = sum(v for v in vals if isinstance(v, (int, float)))
                    if total_c > 0:
                        rows.append([g.get("etiqueta", ""), period_lbl, *vals, total_c])
            return table(title, ["Grupo", "Periodo", *categories, "Total"], rows, note)

        def _delta_row(g: dict[str, Any]) -> list[Any]:
            return [
                g.get("etiqueta", ""),
                g.get("c_inicial"),
                g.get("c_final"),
                _signed_delta(g.get("var_c")),
                g.get("alumnos_c_inicial"),
                g.get("alumnos_c_final"),
            ]

        legacy_rows = [_delta_row(g) for g in grupos]
        return table(
            title,
            [
                "Grupo",
                f"% C {a}",
                f"% C {b}",
                "Var. C",
                f"Alumnos con C {a}",
                f"Alumnos con C {b}",
            ],
            legacy_rows,
            note,
        )

    if kind == "lineas":
        eje_x = [str(x) for x in (block.get("eje_x") or [])]
        categories = [str(c) for c in (block.get("categorias") or LEVELS)]
        grupos_niveles = block.get("grupos_niveles")
        if isinstance(grupos_niveles, list) and grupos_niveles:
            rows = []
            for g in grupos_niveles:
                for p_idx, counts in enumerate(g.get("periodos") or []):
                    if not isinstance(counts, list):
                        continue
                    total_c = sum(v for v in counts if isinstance(v, (int, float)))
                    if total_c <= 0:
                        continue
                    period_lbl = eje_x[p_idx] if p_idx < len(eje_x) else ""
                    vals = [counts[i] if i < len(counts) else 0 for i in range(len(categories))]
                    rows.append([g.get("etiqueta", ""), period_lbl, *vals, total_c])
            return table(title, ["Grupo", "Periodo", *categories, "Total"], rows, note)
        por_periodo = block.get("por_periodo_niveles")
        if isinstance(por_periodo, list) and por_periodo and not block.get("series_por_metrica"):
            unit = str(block.get("unidad") or "%")
            suffix = f" ({unit})" if unit else ""
            rows = []
            for c_idx, cat in enumerate(categories):
                row_vals: list[Any] = []
                for p in por_periodo:
                    pcts = p.get("porcentajes")
                    if isinstance(pcts, list) and c_idx < len(pcts) and pcts[c_idx] is not None:
                        row_vals.append(pcts[c_idx])
                    else:
                        vals = p.get("valores") or []
                        tot = sum(v for v in vals if isinstance(v, (int, float)))
                        val = vals[c_idx] if c_idx < len(vals) else 0
                        row_vals.append(round((val / tot) * 100, 1) if tot > 0 else None)
                rows.append([cat, *row_vals])
            return table(title, [f"Nivel{suffix}", *eje_x], rows, note)
        unit = str(block.get("unidad") or "")
        suffix = f" ({unit})" if unit else ""
        rows = [
            [s.get("etiqueta", ""), *(s.get("valores") or [])] for s in (block.get("series") or [])
        ]
        return table(title, [f"Serie{suffix}", *eje_x], rows, note)

    if kind == "barras":
        series = list(block.get("series") or [])
        multi = len(series) > 1
        cols = [
            "Grupo",
            *[str(s.get("etiqueta", "")) for s in series],
            *(["Total"] if multi else []),
        ]
        rows = []
        for g in block.get("grupos") or []:
            label = str(g.get("etiqueta") or "")
            if g.get("subtitulo"):
                label = f"{label} ({g['subtitulo']})"
            vals = [
                g["valores"][i] if i < len(g.get("valores") or []) else 0
                for i in range(len(series))
            ]
            if multi:
                rows.append([label, *vals, sum(v for v in vals if isinstance(v, (int, float)))])
            else:
                rows.append([label, *vals])
        return table(title, cols, rows, note)

    if kind == "matriz":
        cols = ["Área", "Competencia", *[str(c) for c in (block.get("columnas") or [])]]
        filas = list(block.get("filas") or [])
        rows = []
        for idx, f in enumerate(filas):
            grp = f.get("grupo", "")
            prev_grp = filas[idx - 1].get("grupo", "") if idx > 0 else None
            rows.append(
                [
                    "" if idx > 0 and prev_grp == grp else grp,
                    f.get("etiqueta", ""),
                    *(f.get("celdas") or []),
                ]
            )
        return table(title, cols, rows, note)

    return block


def block_item_count(block: dict[str, Any]) -> int:
    """Visual item count of a data block (rows for tables, groups for bar charts)."""
    kind = block.get("tipo")
    if kind == "tabla":
        filas = block.get("filas")
        return len(filas) if isinstance(filas, list) else 0
    if kind in _BAR_KINDS:
        grupos = block.get("grupos")
        return len(grupos) if isinstance(grupos, list) else 0
    return 0


def is_large_block(block: dict[str, Any]) -> bool:
    """Whether a block exceeds the visual inline limit and should open via a dedicated link."""
    kind = block.get("tipo")
    if kind == "tabla":
        return block_item_count(block) > MAX_INLINE_ROWS
    if kind in _BAR_KINDS:
        return block_item_count(block) > MAX_INLINE_GROUPS
    return False


def _number(value: Any) -> float:
    """A chart value as the UI reads it (`Number(v) || 0`): anything that is no number counts 0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or math.isnan(value):
        return 0.0
    return float(value)


def _is_partition(values: list[float]) -> bool:
    """Whether the values can be the parts of one whole: finite, none negative, not all zero."""
    return all(math.isfinite(v) and v >= 0 for v in values) and sum(values) > 0


def max_contiguous_points(series: list[dict[str, Any]]) -> int:
    """The longest run of finite, non-null points in any series (maxContiguousPoints in the UI's
    viewEngine.ts): a gap is never joined by a line."""
    best = 0
    for s in series:
        run = 0
        for value in s.get("valores") or []:
            is_point = (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(value)
            )
            run = run + 1 if is_point else 0
            best = max(best, run)
    return best


def eligible_chart_views(block: dict[str, Any]) -> list[str]:
    """The chart views the block's data allows, the default one first; empty when no chart fits.

    Mirrors resolveBlockViews in mawta-ui/src/lib/chat/blocks/viewEngine.ts: a view returned here
    is always available there. It is stricter on blocks with nothing to draw (no groups, all
    zeros), which the UI still renders when they are shown but which are not worth offering.
    """
    if is_large_block(block):
        return []
    kind = block.get("tipo")
    if kind == "lineas":
        series: list[dict[str, Any]] = block.get("series") or []
        points = max_contiguous_points(series)
        if points == 0:
            return []
        return ["lineas"] if len(block.get("eje_x") or []) > 2 and points > 2 else ["barras"]

    groups: list[dict[str, Any]] = block.get("grupos") or []
    if kind == "barras_variacion":
        has_levels = any(
            sum(_number(v) for v in g.get(key) or []) > 0
            for g in groups
            for key in ("niveles_inicial", "niveles_final")
        )
        return ["barras_apiladas"] if has_levels else []

    values = [[_number(v) for v in g.get("valores") or []] for g in groups]
    has_data = any(v != 0 for group in values for v in group)
    if kind == "barras_apiladas" and has_data:
        if len(groups) > 1:
            return ["barras_apiladas"]
        parts = len(block.get("categorias") or [])
        if parts >= 2 and len(values[0]) >= parts and _is_partition(values[0][:parts]):
            return ["dona", "barras_apiladas"]
    elif kind == "barras" and has_data:
        parts = len(block.get("series") or [])
        if len(groups) == 1 and parts >= 2 and _is_partition(values[0][:parts]):
            return ["barras", "dona"]
        return ["barras"]
    return []


def visual_suggestions(candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The sugerencias_visuales block of the latest candidate that can be a chart, or None."""
    for block in reversed(candidates):
        if views := eligible_chart_views(block):
            return {
                "tipo": "sugerencias_visuales",
                "opciones": [{"vista": v, "etiqueta": VIEW_LABELS[v]} for v in views],
                "bloque": block,
            }
    return None


def _link_summary(block: dict[str, Any]) -> tuple[int, str]:
    kind = block.get("tipo")
    if kind == "tabla":
        raw_filas = block.get("filas")
        filas: list[Any] = raw_filas if isinstance(raw_filas, list) else []
        raw_cols = block.get("columnas")
        columnas: list[Any] = raw_cols if isinstance(raw_cols, list) else []
        total = len(filas)
        first_col = str(columnas[0]).strip().lower() if columnas else ""
        if first_col == "alumno" and total > 0:
            # Handle both 1-row-per-student tables and legacy multi-row risk tables gracefully.
            distinct_students = {
                (str(row[0]), str(row[1]) if len(row) > 1 else "")
                for row in filas
                if isinstance(row, list) and row
            }
            n_students = len(distinct_students)
            if 0 < n_students < total:
                return n_students, (
                    f"{n_students} alumnos ({total} casos) · Abrir vista completa con filtros"
                )
            noun = "alumno" if total == 1 else "alumnos"
            return total, f"{total} {noun} · Abrir vista completa con filtros"
        noun = "registro" if total == 1 else "registros"
        return total, f"{total} {noun} · Abrir vista completa con filtros"
    total = block_item_count(block)
    noun = "grupo" if total == 1 else "grupos"
    return total, f"{total} {noun} · Abrir gráfico completo"


def to_block_link(
    block: dict[str, Any], message_id: UUID | str, block_index: int
) -> dict[str, Any]:
    """Build a lightweight enlace_bloque descriptor pointing to a stored data block."""
    total, summary = _link_summary(block)
    link: dict[str, Any] = {
        "tipo": "enlace_bloque",
        "message_id": str(message_id),
        "block_index": block_index,
        "bloque_tipo": str(block.get("tipo") or "tabla"),
        "titulo": str(block.get("titulo") or "Detalle completo"),
        "resumen": summary,
        "total_filas": total,
    }
    if block.get("nota"):
        link["nota"] = block["nota"]
    return link


def present_blocks(
    raw_blocks: list[dict[str, Any]], message_id: UUID | str
) -> list[dict[str, Any]]:
    """Order blocks as texto -> data/links -> sugerencias_visuales -> error and project oversized
    data blocks to enlace_bloque.

    Preserves each data block's original index in raw_blocks so enlace_bloque URLs resolve
    accurately against both newly saved messages and legacy messages saved in block-first order.
    """
    text_items: list[dict[str, Any]] = []
    data_items: list[dict[str, Any]] = []
    suggestion_items: list[dict[str, Any]] = []
    error_items: list[dict[str, Any]] = []
    for index, block in enumerate(raw_blocks):
        if not isinstance(block, dict):
            continue
        kind = block.get("tipo")
        if kind == "texto":
            text_items.append(block)
        elif kind == "error":
            error_items.append(block)
        elif kind == "sugerencias_visuales":
            suggestion_items.append(block)
        elif is_large_block(block):
            data_items.append(to_block_link(block, message_id, index))
        else:
            data_items.append(block)
    return [*text_items, *data_items, *suggestion_items, *error_items]
