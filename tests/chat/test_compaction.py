"""Tests for deterministic pre-LLM context compaction (N = 4 recent turns intact)."""

import json
import re
from typing import Any

import httpx

from chat.compaction import (
    COMPACTION_NOTE,
    KEEP_RECENT_TURNS,
    compact_messages,
    compact_tool_content,
)
from chat.eval.bank import Case
from chat.eval.checks import Answer, ToolCall, run_checks
from tests.chat.conftest import ANA, FakeLLM, Session, text_turn, tool_turn
from tests.chat.test_ask import ask


def _turn(
    idx: int, tool_result: dict[str, Any], *, tool_name: str = "alumnos_con_c"
) -> list[dict[str, Any]]:
    call_id = f"call_{idx}"
    return [
        {"role": "user", "content": f"Pregunta {idx}"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": tool_name, "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": call_id,
            "content": json.dumps(tool_result, ensure_ascii=False),
        },
        {"role": "assistant", "content": f"Respuesta {idx}"},
    ]


def test_compaction_note_contains_zero_digits():
    assert re.findall(r"\d", COMPACTION_NOTE) == []


def test_four_or_fewer_turns_remain_untouched():
    history: list[dict[str, Any]] = []
    for i in range(1, KEEP_RECENT_TURNS + 1):
        history.extend(
            _turn(
                i,
                {
                    "periodo": "Trimestre II",
                    "alcance": "todo el colegio",
                    "alumnos_con_C": 20,
                    "total_filas": 2,
                    "filas": [{"alumno": "Ana", "cantidad_de_C": 3}],
                },
            )
        )
    assert compact_messages(history) == history


def test_older_turns_compact_rows_and_preserve_totals_and_tool_call_ids():
    big_rows = [
        {"alumno": f"Alumno {n}", "cantidad_de_C": 2, "transcripcion": "x" * 200} for n in range(60)
    ]
    history: list[dict[str, Any]] = []
    for i in range(1, 7):  # 6 turns: turns 1 and 2 compacted, turns 3..6 kept intact
        history.extend(
            _turn(
                i,
                {
                    "periodo": "Trimestre II",
                    "alcance": "Matemática",
                    "regla": "Regla extensa repetitiva.",
                    "alumnos_con_C": 60,
                    "total_de_C": 120,
                    "total_filas": 60,
                    "filas": big_rows,
                },
            )
        )

    compacted = compact_messages(history)
    assert len(compacted) == len(history)
    assert [m["role"] for m in compacted] == [m["role"] for m in history]

    tool_msgs = [m for m in compacted if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == [f"call_{i}" for i in range(1, 7)]

    for old_msg in tool_msgs[:2]:
        body = json.loads(old_msg["content"])
        assert "filas" not in body
        assert "regla" not in body
        assert body["periodo"] == "Trimestre II"
        assert body["alcance"] == "Matemática"
        assert body["alumnos_con_C"] == 60
        assert body["total_de_C"] == 120
        assert body["total_filas"] == 60
        assert body["nota_compactacion"] == COMPACTION_NOTE

    for recent_msg in tool_msgs[2:]:
        body = json.loads(recent_msg["content"])
        assert "nota_compactacion" not in body
        assert len(body["filas"]) == 60


def test_nested_student_360_details_and_large_groups_are_compacted():
    raw = json.dumps(
        {
            "periodo": "Trimestre II",
            "perfil": {"alumno": "Brenda Quispe Condori", "seccion": "1ro A"},
            "valoraciones_formativas": {
                "total": 15,
                "valoradas": 12,
                "detalle": [{"evidencia": f"Ev {i}", "valor": "A"} for i in range(15)],
            },
            "notas_de_voz": {
                "total": 4,
                "detalle": [{"transcripcion": "nota larga " * 30} for _ in range(4)],
            },
            "grupos": [{"grupo": f"Sec {i}", "C": i} for i in range(22)],
        },
        ensure_ascii=False,
    )
    out = json.loads(compact_tool_content(raw))
    assert out["perfil"]["alumno"] == "Brenda Quispe Condori"
    assert out["valoraciones_formativas"] == {"total": 15, "valoradas": 12}
    assert out["notas_de_voz"] == {"total": 4}
    assert "grupos" not in out
    assert out["nota_compactacion"] == COMPACTION_NOTE


def test_errors_and_clarifications_are_not_compacted():
    for payload in (
        {"error": "the query failed"},
        {"necesita_aclaracion": "¿Cuál?", "opciones": ["1ro Primaria", "1ro Secundaria"]},
        {"sin_datos": "No hay datos."},
    ):
        raw = json.dumps(payload, ensure_ascii=False)
        assert compact_tool_content(raw) == raw


def test_compacted_follow_up_still_passes_numeros_del_resultado():
    original = {
        "periodo": "Trimestre II",
        "alcance": "Matemática",
        "alumnos_con_C": 20,
        "total_de_C": 102,
        "total_filas": 20,
        "filas": [{"alumno": "Brenda Quispe", "cantidad_de_C": 14}],
    }
    compacted = json.loads(compact_tool_content(json.dumps(original, ensure_ascii=False)))
    case = Case("fup", "¿Cuántos eran en total?", "base", tools=(None,), facts=("20", "102"))
    answer = Answer(
        "En el Trimestre II fueron 20 alumnos con 102 C en Matemática.",
        earlier_calls=[ToolCall("alumnos_con_c", {}, compacted)],
    )
    checks = {r.name: r for r in run_checks(case, answer)}
    assert checks["numeros_del_resultado"].passed


async def test_graph_compacts_older_turns_without_altering_saved_chat_messages(
    client: httpx.AsyncClient, session: Session, fake_llm: FakeLLM
):
    me = await session(ANA)
    thread = (await client.post("/threads", headers=me)).json()

    # Turn 1 calls datos_del_colegio (has secciones + docentes_por_clase) with block shown.
    fake_llm.script(
        tool_turn("call_1", '{"mostrar_bloque": true}', name="datos_del_colegio"),
        text_turn("Respuesta 1."),
        text_turn("Respuesta 2."),
        text_turn("Respuesta 3."),
        text_turn("Respuesta 4."),
        text_turn("Respuesta 5."),
    )

    for n in range(1, 6):
        await ask(client, me, thread["id"], f"Pregunta {n}")

    # On turn 5 (> 4 user turns), turn 1's tool message sent to the LLM must be compacted.
    sent_turn_5 = fake_llm.calls[-1]
    first_tool = next(m for m in sent_turn_5 if m["role"] == "tool")
    parsed = json.loads(first_tool["content"])
    assert "docentes_por_clase" not in parsed
    assert "secciones" not in parsed
    assert parsed["total_secciones"] == 3
    assert parsed["nota_compactacion"] == COMPACTION_NOTE

    # Saved chat.messages must keep the original rendered table block intact.
    messages = (await client.get(f"/threads/{thread['id']}/messages", headers=me)).json()
    first_answer = next(m for m in messages if m["author"] == "mawta")
    table = next(b for b in first_answer["blocks"] if b["tipo"] == "tabla")
    assert len(table["filas"]) == 3
