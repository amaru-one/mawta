"""Protocol v1 between the chat service and the UI.

While answering, the service streams Server-Sent Events. Every event carries
"version" and "tipo"; the UI ignores a tipo it does not know.

Streamed events:
    estado   {"texto"}                         what the chat is doing now
    texto    {"delta"}                         a fragment of the answer text
    tabla    {"titulo", "columnas", "filas", "nota"}
    barras   {"titulo", "series", "resumen"?, "grupos", "nota"}
                                               horizontal single or proportional stacked bars
                                               with optional KPI summary chips
    barras_apiladas {"titulo", "categorias", "grupos": [{"etiqueta", "valores"}], "total"?, "nota"}
                                               one bar per group, split into categorias
                                               (AD, A, B, C), drawn at 100 %; optional total
                                               carries the scope-wide [AD, A, B, C] partition
    barras_variacion {"titulo", "periodo_inicial", "periodo_final", "categorias"?, "grupos", "total", "nota"}
                                               period comparison with full [AD, A, B, C]
                                               counts per period and full table fallback
    matriz   {"titulo", "columnas", "filas": [{"grupo", "etiqueta", "celdas"}], "nota"}
                                               rows grouped under a heading × columns; a
                                               null cell is empty
    lineas   {"titulo", "eje_x", "unidad", "series": [{"etiqueta", "valores", "tono"}],
              "categorias"?, "por_periodo_niveles"?, "series_por_metrica"?, "grupos_niveles"?, "nota"}
                                               multi-point temporal series (periods or weekly
                                               attendance); null is a missing point; optional
                                               full-level matrices let the UI switch views safely
    enlace_bloque {"message_id", "block_index", "bloque_tipo", "titulo", "resumen", "total_filas", "nota"?}
                                               compact link to open an oversized saved block
                                               in the dedicated full-page view
    sugerencias_visuales {"opciones": [{"vista", "etiqueta"}], "bloque"}
                                               buttons to open a chart the answer did not show;
                                               bloque is the whole data block, so opening it needs
                                               no request; never sent with another data block
    error    {"codigo", "mensaje"}
    fin      {"message_id"}                    the answer is complete and saved

Saved blocks (chat.messages.blocks) store the canonical full blocks in texto-first order: the
streamed texto deltas become one {"tipo": "texto", "md": "..."} block, followed by any data blocks,
the visual suggestions and errors. Oversized blocks are projected to enlace_bloque on SSE and GET .../messages.
"""

import json
from typing import Any

PROTOCOL_VERSION = 1


def event(tipo: str, **fields: Any) -> dict[str, Any]:
    return {"version": PROTOCOL_VERSION, "tipo": tipo, **fields}


def to_sse(evt: dict[str, Any]) -> dict[str, str]:
    """The shape sse_starlette's EventSourceResponse expects."""
    return {
        "event": evt["tipo"],
        "data": json.dumps(evt, ensure_ascii=False, default=str),
    }
