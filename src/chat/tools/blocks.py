"""The blocks a tool can show the director (protocol v1): tabla, barras, barras_apiladas,
barras_variacion, matriz, lineas, and enlace_bloque (the lightweight link emitted when a saved
block is too large to render inline in the chat).

The tool builds the block from the database and picks its kind; the model only decides whether to
show it (mostrar_bloque) and, where supported, which view (vista), never what it contains.
"""

from typing import Any
from uuid import UUID

LEVELS = ("AD", "A", "B", "C")

# Visual inline limits: blocks above these thresholds are kept in full inside chat.messages.blocks
# but projected as a compact enlace_bloque link in the chat thread so mobile and desktop threads
# stay scannable.
MAX_INLINE_ROWS = 15
MAX_INLINE_GROUPS = 15

_BAR_KINDS = frozenset({"barras", "barras_apiladas", "barras_variacion"})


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


def stacked_bars(title: str, groups: list[tuple[str, list[int]]], note: str) -> dict[str, Any]:
    """One bar per group, split into AD/A/B/C counts (drawn at 100 %)."""
    return {
        "tipo": "barras_apiladas",
        "titulo": title,
        "categorias": list(LEVELS),
        "grupos": [{"etiqueta": label, "valores": values} for label, values in groups],
        "nota": note,
    }


def delta_bars(
    title: str,
    period_start: str,
    period_end: str,
    groups: list[dict[str, Any]],
    total: dict[str, Any],
    note: str,
) -> dict[str, Any]:
    """Percentage-point variations between two periods (A+AD and C) per group plus Total."""
    return {
        "tipo": "barras_variacion",
        "titulo": title,
        "periodo_inicial": period_start,
        "periodo_final": period_end,
        "grupos": groups,
        "total": total,
        "nota": note,
    }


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
) -> dict[str, Any]:
    """Multi-point temporal series (periods or ISO weeks); None is a missing point, never 0."""
    return {
        "tipo": "lineas",
        "titulo": title,
        "eje_x": x_labels,
        "unidad": unit,
        "series": series,
        "nota": note,
    }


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
    """Order blocks as texto -> data/links -> error and project oversized blocks to enlace_bloque.

    Preserves each data block's original index in raw_blocks so enlace_bloque URLs resolve
    accurately against both newly saved messages and legacy messages saved in block-first order.
    """
    text_items: list[dict[str, Any]] = []
    data_items: list[dict[str, Any]] = []
    error_items: list[dict[str, Any]] = []
    for index, block in enumerate(raw_blocks):
        if not isinstance(block, dict):
            continue
        kind = block.get("tipo")
        if kind == "texto":
            text_items.append(block)
        elif kind == "error":
            error_items.append(block)
        elif is_large_block(block):
            data_items.append(to_block_link(block, message_id, index))
        else:
            data_items.append(block)
    return [*text_items, *data_items, *error_items]
