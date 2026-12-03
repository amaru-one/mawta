"""Tests for deterministic follow-up suggestion chips (protocol fin + GET /messages)."""

import httpx

from chat.suggestions import suggest_follow_ups
from tests.chat.conftest import ANA, FakeLLM, Session, text_turn, tool_turn
from tests.chat.test_ask import ask


def test_suggest_follow_ups_covers_data_tools_and_scopes():
    chips = suggest_follow_ups(
        [
            {
                "name": "comparar_periodos",
                "input": {"area": "Matemática"},
                "result": {"alcance": "Matemática", "periodo_final": "Trimestre II"},
                "is_error": False,
            }
        ]
    )
    assert 2 <= len(chips) <= 3
    assert any("Matemática" in c for c in chips)

    att_chips = suggest_follow_ups(
        [
            {
                "name": "evolucion_temporal",
                "input": {"indicador": "asistencia_semanal"},
                "result": {"indicador": "asistencia_semanal", "alcance": "todo el colegio"},
                "is_error": False,
            }
        ]
    )
    assert 2 <= len(att_chips) <= 3
    assert any("asistencia" in c.lower() for c in att_chips)


def test_suggest_follow_ups_returns_clarification_options_and_skips_errors_or_oos():
    clarify = suggest_follow_ups(
        [
            {
                "name": "resumen_de_niveles",
                "input": {"grado": "primero"},
                "result": {
                    "necesita_aclaracion": "¿Cuál grado?",
                    "opciones": ["Primero de Primaria", "Primero de Secundaria"],
                },
                "is_error": False,
            }
        ]
    )
    assert clarify == ["Primero de Primaria", "Primero de Secundaria"]

    assert suggest_follow_ups([{"name": "fuera_de_alcance", "result": {}, "is_error": False}]) == []
    assert (
        suggest_follow_ups(
            [{"name": "datos_del_colegio", "result": {"total_secciones": 3}, "is_error": False}],
            [{"tipo": "error", "codigo": "cortada", "mensaje": "x"}],
        )
        == []
    )
    assert (
        suggest_follow_ups(
            [{"name": "datos_del_colegio", "result": {"total_secciones": 3}, "is_error": False}],
            stop_reason="error:respuesta_fallida",
        )
        == []
    )


async def test_fin_event_and_reloaded_messages_include_deterministic_suggestions(
    client: httpx.AsyncClient, session: Session, fake_llm: FakeLLM
):
    me = await session(ANA)
    thread = (await client.post("/threads", headers=me)).json()
    fake_llm.script(
        tool_turn(name="comparar_periodos", arguments='{"area": "Matemática"}'),
        text_turn("Matemática subió en logro."),
    )

    events = await ask(client, me, thread["id"], "¿Cómo cambió Matemática?")
    fin = events[-1]
    assert fin["tipo"] == "fin"
    assert isinstance(fin["sugerencias"], list) and 2 <= len(fin["sugerencias"]) <= 3
    assert any("Matemática" in s for s in fin["sugerencias"])

    messages = (await client.get(f"/threads/{thread['id']}/messages", headers=me)).json()
    assert messages[1]["sugerencias"] == fin["sugerencias"]
