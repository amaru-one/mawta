"""Deterministic context compaction applied right before calling the LLM.

Long director conversations accumulate full JSON tool payloads (up to 60 rows per call, full
voice-note transcripts, teacher-class rosters). Compacting older `role="tool"` messages keeps
token usage and latency bounded without mutating `chat.messages` or LangGraph checkpoints, and
without breaking OpenAI's assistant(tool_calls) <-> tool(tool_call_id) pairing.

Invariant: compaction never introduces new digits or computed figures, so follow-ups quoting
retained aggregates always pass the `numeros_del_resultado` check.
"""

import json
from typing import Any

# Recent director questions (the current turn in progress plus the 3 previous complete turns)
# stay untouched so immediate follow-ups have every row and transcript available.
KEEP_RECENT_TURNS = 4

# Deliberately digit-free: never introduces a number absent from the original tool output.
COMPACTION_NOTE = (
    "El detalle fila por fila de esta consulta anterior fue compactado; vuelve a llamar a la "
    "herramienta si necesitas filas o transcripciones específicas."
)

# Top-level list keys that hold bulky row-level detail (totals remain in sibling keys).
_DETAIL_LIST_KEYS = frozenset(
    {
        "filas",
        "experiencias",
        "criterios",
        "competencias",
        "docentes_por_clase",
        "secciones",
    }
)

# `grupos` is compact for a few áreas, but bulky for 22 sections or dozens of competencies.
_MAX_KEPT_GROUPS = 12

# Keys whose presence signals an error, clarification, or empty-data answer (already tiny).
_SKIP_COMPACTION_KEYS = frozenset({"error", "necesita_aclaracion", "sin_datos"})


def compact_tool_content(content: str) -> str:
    """Compact one older `role="tool"` JSON string while keeping totals, period and scope."""
    try:
        parsed = json.loads(content)
    except ValueError:
        return content
    if not isinstance(parsed, dict):
        return content
    data: dict[str, Any] = parsed
    if _SKIP_COMPACTION_KEYS & data.keys():
        return content

    compacted = False
    out: dict[str, Any] = {}
    for key, value in data.items():
        if key in _DETAIL_LIST_KEYS and isinstance(value, list) and value:
            compacted = True
            continue
        if key == "grupos" and isinstance(value, list) and len(value) > _MAX_KEPT_GROUPS:
            compacted = True
            continue
        if isinstance(value, dict) and isinstance(value.get("detalle"), list) and value["detalle"]:
            nested = {k: v for k, v in value.items() if k != "detalle"}
            out[key] = nested
            compacted = True
            continue
        out[key] = value

    if not compacted:
        return content

    out.pop("regla", None)
    out["nota_compactacion"] = COMPACTION_NOTE
    return json.dumps(out, ensure_ascii=False, default=str)


def compact_messages(
    messages: list[dict[str, Any]],
    *,
    keep_recent_turns: int = KEEP_RECENT_TURNS,
) -> list[dict[str, Any]]:
    """Return a view of `messages` with older `role="tool"` payloads deterministically compacted.

    The last `keep_recent_turns` user turns (counted by `role == "user"`) stay completely intact.
    Message count, order, roles, and `tool_call_id` pairings are always preserved.
    """
    if keep_recent_turns < 0:
        raise ValueError("keep_recent_turns must be >= 0")

    user_indices = [i for i, m in enumerate(messages) if m.get("role") == "user"]
    if keep_recent_turns == 0:
        cutoff = len(messages)
    elif len(user_indices) <= keep_recent_turns:
        return list(messages)
    else:
        cutoff = user_indices[-keep_recent_turns]

    out: list[dict[str, Any]] = []
    for idx, msg in enumerate(messages):
        if idx < cutoff and msg.get("role") == "tool" and isinstance(msg.get("content"), str):
            new_content = compact_tool_content(msg["content"])
            if new_content != msg["content"]:
                out.append({**msg, "content": new_content})
                continue
        out.append(msg)
    return out
