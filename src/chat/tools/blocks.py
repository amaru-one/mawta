"""The blocks a tool can show the director (protocol v1): tabla, barras_apiladas, barras_variacion,
matriz and lineas. The tool builds the block from the database and picks its kind; the model only
decides whether it is shown (mostrar_bloque), never what it contains."""

from typing import Any

LEVELS = ("AD", "A", "B", "C")


def table(title: str, columns: list[str], rows: list[list[Any]], note: str) -> dict[str, Any]:
    return {"tipo": "tabla", "titulo": title, "columnas": columns, "filas": rows, "nota": note}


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
