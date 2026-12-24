"""A question streams protocol v1 events and both messages are saved."""

import asyncio
import json
from typing import Any

import httpx
import pytest

from chat.llm import ModelTurn
from chat.tools.scope import OUT_OF_SCOPE
from tests.chat.conftest import ANA, BETO, FakeLLM, Session, text_turn, tool_turn


def parse_sse(body: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for chunk in body.replace("\r\n", "\n").split("\n\n"):
        data = [
            line[len("data:") :].strip() for line in chunk.split("\n") if line.startswith("data:")
        ]
        if data:
            events.append(json.loads("\n".join(data)))
    return events


async def ask(
    client: httpx.AsyncClient, headers: dict[str, str], thread_id: str, text: str
) -> list[dict[str, Any]]:
    response = await client.post(
        f"/threads/{thread_id}/messages", json={"texto": text}, headers=headers
    )
    assert response.status_code == 200, response.text
    return parse_sse(response.text)


async def test_a_question_uses_the_tool_and_streams_the_answer(
    client: httpx.AsyncClient, session: Session, fake_llm: FakeLLM
):
    me = await session(ANA)
    thread = (await client.post("/threads", headers=me)).json()
    fake_llm.script(
        tool_turn(arguments='{"mostrar_bloque": true}'),
        text_turn("Tu colegio tiene tres secciones: 2do A, 3ro A y 5to B."),
    )

    events = await ask(client, me, thread["id"], "¿Qué secciones tiene mi colegio?")

    assert all(e["version"] == 1 for e in events)
    kinds = [e["tipo"] for e in events]
    assert kinds[0] == "estado" and kinds[-1] == "fin"
    assert "Consultando los datos del colegio…" in [e.get("texto") for e in events]
    table = next(e for e in events if e["tipo"] == "tabla")
    assert [row[1] for row in table["filas"]] == ["2do A", "3ro A", "5to B"]
    answer = "".join(e["delta"] for e in events if e["tipo"] == "texto")
    assert answer == "Tu colegio tiene tres secciones: 2do A, 3ro A y 5to B."
    assert kinds.index("texto") < kinds.index("tabla")

    messages = (await client.get(f"/threads/{thread['id']}/messages", headers=me)).json()
    assert [m["author"] for m in messages] == ["director", "mawta"]
    assert messages[0]["blocks"] == [{"tipo": "texto", "md": "¿Qué secciones tiene mi colegio?"}]
    assert [b["tipo"] for b in messages[1]["blocks"]] == ["texto", "tabla"]
    assert str(messages[1]["id"]) == events[-1]["message_id"]

    threads = (await client.get("/threads", headers=me)).json()
    assert (
        next(t for t in threads if t["id"] == thread["id"])["title"]
        == "¿Qué secciones tiene mi colegio?"
    )


async def test_the_next_question_carries_the_history(
    client: httpx.AsyncClient, session: Session, fake_llm: FakeLLM
):
    me = await session(ANA)
    thread = (await client.post("/threads", headers=me)).json()
    fake_llm.script(tool_turn(), text_turn("Una sección."), text_turn("Es de turno mañana."))

    await ask(client, me, thread["id"], "¿Cuántas secciones hay?")
    await ask(client, me, thread["id"], "¿De qué turno es?")

    sent = fake_llm.calls[-1]
    assert [m["role"] for m in sent] == ["user", "assistant", "tool", "assistant", "user"]
    assert sent[0]["content"] == "¿Cuántas secciones hay?"
    assert sent[1]["tool_calls"][0]["function"]["name"] == "datos_del_colegio"
    assert sent[2]["tool_call_id"] == sent[1]["tool_calls"][0]["id"]
    assert sent[-1]["content"] == "¿De qué turno es?"


async def test_a_model_failure_becomes_an_error_event_and_is_saved(
    client: httpx.AsyncClient, session: Session, fake_llm: FakeLLM
):
    me = await session(ANA)
    thread = (await client.post("/threads", headers=me)).json()
    fake_llm.script(RuntimeError("the API is down"))

    events = await ask(client, me, thread["id"], "¿Qué secciones hay?")

    assert [e["tipo"] for e in events][-2:] == ["error", "fin"]
    messages = (await client.get(f"/threads/{thread['id']}/messages", headers=me)).json()
    assert messages[-1]["blocks"][0]["codigo"] == "respuesta_fallida"


async def test_a_failed_answer_frees_the_chat_for_the_next_question(
    client: httpx.AsyncClient, session: Session, fake_llm: FakeLLM
):
    me = await session(ANA)
    thread = (await client.post("/threads", headers=me)).json()
    fake_llm.script(RuntimeError("the API is down"), text_turn("Tres secciones."))

    failed = await ask(client, me, thread["id"], "¿Qué secciones hay?")
    again = await ask(client, me, thread["id"], "¿Qué secciones hay?")

    assert [e["tipo"] for e in failed][-2:] == ["error", "fin"]
    assert again[-1]["tipo"] == "fin"
    assert "".join(e["delta"] for e in again if e["tipo"] == "texto") == "Tres secciones."


async def test_after_a_tool_round_the_chat_says_it_is_writing(
    client: httpx.AsyncClient, session: Session, fake_llm: FakeLLM
):
    me = await session(ANA)
    thread = (await client.post("/threads", headers=me)).json()
    fake_llm.script(tool_turn(), text_turn("Una sección."))

    events = await ask(client, me, thread["id"], "¿Cuántas secciones hay?")

    kinds = [(e["tipo"], e.get("texto")) for e in events]
    writing = kinds.index(("estado", "Redactando la respuesta…"))
    assert writing < next(i for i, (tipo, _) in enumerate(kinds) if tipo == "texto")
    assert [e["texto"] for e in events if e["tipo"] == "estado"].count(
        "Redactando la respuesta…"
    ) == 1, "only before the call after the tools, not before the first one"


async def test_asking_in_someone_elses_chat_is_not_found(
    client: httpx.AsyncClient, session: Session, fake_llm: FakeLLM
):
    owner = await session(ANA)
    thread = (await client.post("/threads", headers=owner)).json()
    other = await session(BETO)
    response = await client.post(
        f"/threads/{thread['id']}/messages", json={"texto": "hola"}, headers=other
    )
    assert response.status_code == 404
    assert fake_llm.calls == []


async def test_tool_arguments_that_are_not_json_answer_as_a_tool_error(
    client: httpx.AsyncClient, session: Session, fake_llm: FakeLLM
):
    me = await session(ANA)
    thread = (await client.post("/threads", headers=me)).json()
    fake_llm.script(tool_turn(arguments="{no es json"), text_turn("No pude consultarlo."))

    events = await ask(client, me, thread["id"], "¿Qué secciones hay?")

    assert not [e for e in events if e["tipo"] == "tabla"]
    sent = fake_llm.calls[-1]
    assert sent[-1]["role"] == "tool"
    assert "not valid JSON" in sent[-1]["content"]


@pytest.mark.parametrize(
    ("tool", "arguments", "status", "block", "in_result"),
    [
        ("resumen_de_niveles", '{"mostrar_bloque": true}', "Contando los niveles de logro…",
         "barras_apiladas", "porcentajes_totales"),
        ("comparar_periodos", '{"mostrar_bloque": true}', "Comparando periodos…",
         "barras_variacion", "totales"),
        ("alumnos_con_c", '{"mostrar_bloque": true}', "Buscando alumnos con C…", "tabla",
         "alumnos_con_C"),
        ("riesgo_por_competencia", '{"mostrar_bloque": true}', "Buscando rachas de C…", "tabla",
         "racha_minima"),
        ("proyeccion_de_promocion", '{"grado": "tercero", "mostrar_bloque": true}',
         "Proyectando la promoción…", "tabla", "es_proyeccion"),
        ("historial_del_alumno", '{"alumno": "Ana Alvarez", "mostrar_bloque": true}',
         "Revisando el historial del alumno…", "matriz", "cantidad_de_C_por_periodo"),
    ],
)  # fmt: skip
async def test_each_tool_reaches_the_director_and_the_model(
    client: httpx.AsyncClient,
    session: Session,
    fake_llm: FakeLLM,
    tool: str,
    arguments: str,
    status: str,
    block: str,
    in_result: str,
):
    me = await session(ANA)
    thread = (await client.post("/threads", headers=me)).json()
    fake_llm.script(tool_turn(name=tool, arguments=arguments), text_turn("Listo."))

    events = await ask(client, me, thread["id"], "Pregunta de la directora")

    assert status in [e.get("texto") for e in events]
    assert [e["tipo"] for e in events if e["tipo"] not in ("estado", "texto", "fin")] == [block]
    tool_message = fake_llm.calls[-1][-1]
    assert tool_message["role"] == "tool"
    assert in_result in json.loads(tool_message["content"])
    messages = (await client.get(f"/threads/{thread['id']}/messages", headers=me)).json()
    assert [b["tipo"] for b in messages[-1]["blocks"]] == ["texto", block]


async def test_a_silent_call_reaches_the_model_and_only_suggests_its_chart(
    client: httpx.AsyncClient, session: Session, fake_llm: FakeLLM
):
    me = await session(ANA)
    thread = (await client.post("/threads", headers=me)).json()
    fake_llm.script(
        tool_turn(name="resumen_de_niveles", arguments='{"mostrar_bloque": false}'),
        text_turn("En el Bimestre III hay 18 C."),
    )

    events = await ask(client, me, thread["id"], "¿Cuántas C hay?")

    shown = [e["tipo"] for e in events if e["tipo"] not in ("estado", "texto", "fin")]
    assert shown == ["sugerencias_visuales"]
    result = json.loads(fake_llm.calls[-1][-1]["content"])
    assert result["totales_de_niveles"]["C"] == 18 and result["bloque_mostrado"] is False
    messages = (await client.get(f"/threads/{thread['id']}/messages", headers=me)).json()
    assert [b["tipo"] for b in messages[-1]["blocks"]] == ["texto", "sugerencias_visuales"]


async def test_one_answer_chains_tools_and_shows_only_the_block_it_asks_for(
    client: httpx.AsyncClient, session: Session, fake_llm: FakeLLM
):
    """Compose: compare the periods silently, then show the students with C of one área."""
    me = await session(ANA)
    thread = (await client.post("/threads", headers=me)).json()
    fake_llm.script(
        tool_turn("call_1", "{}", name="comparar_periodos"),
        tool_turn("call_2", '{"area": "Matemática", "mostrar_bloque": true}', name="alumnos_con_c"),
        text_turn("Matemática concentra las C del Bimestre III. Sugerencias: revisar con el área."),
    )

    events = await ask(client, me, thread["id"], "¿Dónde conviene poner el foco?")

    statuses = [e.get("texto") for e in events if e["tipo"] == "estado"]
    assert "Comparando periodos…" in statuses and "Buscando alumnos con C…" in statuses
    assert [e["tipo"] for e in events if e["tipo"] not in ("estado", "texto", "fin")] == ["tabla"]
    sent = fake_llm.calls[-1]
    assert [m["role"] for m in sent] == ["user", "assistant", "tool", "assistant", "tool"]
    assert "totales" in json.loads(sent[2]["content"])
    assert json.loads(sent[4]["content"])["alcance"] == "Matemática"
    messages = (await client.get(f"/threads/{thread['id']}/messages", headers=me)).json()
    assert [b["tipo"] for b in messages[-1]["blocks"]] == ["texto", "tabla"]


async def test_duplicate_identical_blocks_in_one_turn_are_emitted_once(
    client: httpx.AsyncClient, session: Session, fake_llm: FakeLLM
):
    me = await session(ANA)
    thread = (await client.post("/threads", headers=me)).json()
    fake_llm.script(
        tool_turn(
            "call_1",
            '{"area": "Matemática", "agrupar_por": "area", "mostrar_bloque": true}',
            name="resumen_de_niveles",
        ),
        tool_turn(
            "call_2",
            '{"area": "Matemática", "agrupar_por": "area", "mostrar_bloque": true}',
            name="resumen_de_niveles",
        ),
        text_turn("Aquí tienes los niveles de Matemática."),
    )

    events = await ask(client, me, thread["id"], "Muéstrame el gráfico de Matemática")

    assert [e["tipo"] for e in events if e["tipo"] not in ("estado", "texto", "fin")] == [
        "barras_apiladas"
    ]
    messages = (await client.get(f"/threads/{thread['id']}/messages", headers=me)).json()
    assert [b["tipo"] for b in messages[-1]["blocks"]] == ["texto", "barras_apiladas"]


async def test_visual_request_skips_prose_only_answer_and_nudges_a_tool_call(
    client: httpx.AsyncClient, session: Session, fake_llm: FakeLLM
):
    me = await session(ANA)
    thread = (await client.post("/threads", headers=me)).json()
    fake_llm.script(
        # Turn 0: model skips calling any tool and promises a chart in prose.
        text_turn("Aquí tienes el gráfico de los niveles de logro de Matemática."),
        # Retry turn: model calls resumen_de_niveles after the system nudge.
        tool_turn(
            "call_1",
            '{"area": "Matemática", "agrupar_por": "area", "mostrar_bloque": true}',
            name="resumen_de_niveles",
        ),
        text_turn("En el Bimestre III, Matemática muestra su distribución abajo."),
    )

    events = await ask(
        client,
        me,
        thread["id"],
        "Muéstrame en gráfico el total de niveles de logro de Matemática agrupado por área",
    )

    assert [e["tipo"] for e in events if e["tipo"] not in ("estado", "texto", "fin")] == [
        "barras_apiladas"
    ]
    assert len(fake_llm.calls) == 3
    messages = (await client.get(f"/threads/{thread['id']}/messages", headers=me)).json()
    assert [b["tipo"] for b in messages[-1]["blocks"]] == ["texto", "barras_apiladas"]


async def test_visual_request_still_allows_a_clarifying_question_without_retrying(
    client: httpx.AsyncClient, session: Session, fake_llm: FakeLLM
):
    me = await session(ANA)
    thread = (await client.post("/threads", headers=me)).json()
    fake_llm.script(text_turn("¿De qué sección quieres ver el gráfico?"))

    events = await ask(client, me, thread["id"], "Muéstrame el gráfico de la sección")

    assert [e["tipo"] for e in events if e["tipo"] not in ("estado", "texto", "fin")] == []
    assert len(fake_llm.calls) == 1


async def test_a_question_to_clarify_reaches_the_model_without_a_block(
    client: httpx.AsyncClient, session: Session, fake_llm: FakeLLM
):
    me = await session(ANA)
    thread = (await client.post("/threads", headers=me)).json()
    fake_llm.script(
        tool_turn(name="historial_del_alumno", arguments='{"alumno": "Huaman"}'),
        text_turn("¿Te refieres a Gabriel Gomez Huaman o a Hilda Huaman Inca?"),
    )

    events = await ask(client, me, thread["id"], "¿Cómo va Huaman?")

    assert not [e for e in events if e["tipo"] in ("tabla", "matriz", "barras_apiladas")]
    result = json.loads(fake_llm.calls[-1][-1]["content"])
    assert result["opciones"] == ["Gabriel Gomez Huaman (3ro A)", "Hilda Huaman Inca (3ro A)"]


@pytest.mark.parametrize(
    ("questions", "sent"),
    [
        (["¿Cuántos C hay en 3ro A?"], "3ro A"),
        (["¿Cuántos C hay en 3ro A de secundaria?"], "3ro A de secundaria"),
        # A stage named in an earlier question of the chat still counts.
        (["¿Cómo va secundaria?", "¿Y cuántos C hay en 3ro A?"], "3ro A de secundaria"),
    ],
)
async def test_the_tool_never_gets_a_stage_the_director_did_not_name(
    client: httpx.AsyncClient,
    session: Session,
    fake_llm: FakeLLM,
    monkeypatch: pytest.MonkeyPatch,
    questions: list[str],
    sent: str,
):
    import chat.graph

    received: list[Any] = []
    real_run_tool = chat.graph.run_tool

    async def spy(name: str, tool_input: Any, conn: Any, deps: Any = None) -> Any:
        received.append(tool_input)
        return await real_run_tool(name, tool_input, conn, deps)

    monkeypatch.setattr(chat.graph, "run_tool", spy)
    me = await session(ANA)
    thread = (await client.post("/threads", headers=me)).json()
    arguments = '{"seccion": "3ro A de secundaria"}'
    turns = [text_turn("Listo.")] * (len(questions) - 1)
    fake_llm.script(
        *turns, tool_turn(name="alumnos_con_c", arguments=arguments), text_turn("Listo.")
    )

    for question in questions:
        await ask(client, me, thread["id"], question)

    assert received == [{"seccion": sent}]


def _multi_tool_turn(*specs: tuple[str, str, str]) -> ModelTurn:
    return ModelTurn(
        message={
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": arguments},
                }
                for call_id, name, arguments in specs
            ],
        },
        stop_reason="tool_calls",
        model="fake-model",
        input_tokens=100,
        output_tokens=15,
    )


async def test_parallel_tool_calls_run_concurrently_and_keep_deterministic_order(
    client: httpx.AsyncClient,
    session: Session,
    fake_llm: FakeLLM,
    monkeypatch: pytest.MonkeyPatch,
):
    """Two tool calls in one turn must run concurrently on separate transactions (a mutual barrier
    deadlocks if sequential) and emit blocks/tool messages in original call order even when the
    second call finishes first."""
    import chat.graph

    real_run_tool = chat.graph.run_tool
    both_entered = asyncio.Event()
    first_release = asyncio.Event()
    entered: list[str] = []
    conns: list[int] = []

    async def barrier_tool(name: str, tool_input: Any, conn: Any, deps: Any = None) -> Any:
        entered.append(name)
        conns.append(id(conn))
        if len(entered) == 2:
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), timeout=2.0)
        if name == "resumen_de_niveles":
            await asyncio.wait_for(first_release.wait(), timeout=2.0)
            return await real_run_tool(name, tool_input, conn, deps)
        outcome = await real_run_tool(name, tool_input, conn, deps)
        first_release.set()
        return outcome

    monkeypatch.setattr(chat.graph, "run_tool", barrier_tool)
    me = await session(ANA)
    thread = (await client.post("/threads", headers=me)).json()
    fake_llm.script(
        _multi_tool_turn(
            ("call_a", "resumen_de_niveles", '{"mostrar_bloque": true}'),
            ("call_b", "alumnos_con_c", '{"mostrar_bloque": true}'),
        ),
        text_turn("Resumen y alumnos listos."),
    )

    events = await ask(client, me, thread["id"], "Resumen y alumnos con C")

    assert len(set(conns)) == 2, "each concurrent call must open its own chat_tx connection"
    block_types = [e["tipo"] for e in events if e["tipo"] in ("barras_apiladas", "tabla")]
    assert block_types == ["barras_apiladas", "tabla"], "blocks stay in original tool_calls order"
    sent_tools = [m for m in fake_llm.calls[-1] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in sent_tools] == ["call_a", "call_b"]


async def test_parallel_tool_call_error_does_not_abort_sibling_calls(
    client: httpx.AsyncClient,
    session: Session,
    fake_llm: FakeLLM,
    monkeypatch: pytest.MonkeyPatch,
):
    import chat.graph

    real_run_tool = chat.graph.run_tool

    async def flaky_tool(name: str, tool_input: Any, conn: Any, deps: Any = None) -> Any:
        if name == "alumnos_con_c":
            raise RuntimeError("boom")
        return await real_run_tool(name, tool_input, conn, deps)

    monkeypatch.setattr(chat.graph, "run_tool", flaky_tool)
    me = await session(ANA)
    thread = (await client.post("/threads", headers=me)).json()
    fake_llm.script(
        _multi_tool_turn(
            ("call_fail", "alumnos_con_c", '{"mostrar_bloque": true}'),
            ("call_ok", "datos_del_colegio", '{"mostrar_bloque": true}'),
        ),
        text_turn("Con los datos del colegio puedo responder."),
    )

    events = await ask(client, me, thread["id"], "Secciones y alumnos")

    assert [e["tipo"] for e in events if e["tipo"] == "tabla"] == ["tabla"]
    sent_tools = [m for m in fake_llm.calls[-1] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in sent_tools] == ["call_fail", "call_ok"]
    assert "query failed" in sent_tools[0]["content"]
    assert "total_secciones" in sent_tools[1]["content"]


async def test_fuera_de_alcance_short_circuits_sibling_calls_and_blocks(
    client: httpx.AsyncClient,
    session: Session,
    fake_llm: FakeLLM,
    monkeypatch: pytest.MonkeyPatch,
):
    import chat.graph

    called_db: list[str] = []

    async def should_not_run(name: str, tool_input: Any, conn: Any, deps: Any = None) -> Any:
        called_db.append(name)
        raise AssertionError("DB tools must not execute when fuera_de_alcance is present")

    monkeypatch.setattr(chat.graph, "run_tool", should_not_run)
    me = await session(ANA)
    thread = (await client.post("/threads", headers=me)).json()
    fake_llm.script(
        _multi_tool_turn(
            ("call_1", "datos_del_colegio", '{"mostrar_bloque": true}'),
            ("call_2", "fuera_de_alcance", "{}"),
        ),
        text_turn("Siguiente pregunta ok."),
    )

    events = await ask(client, me, thread["id"], "¿Qué hay de almuerzo?")

    assert called_db == []
    assert [e for e in events if e["tipo"] == "tabla"] == []
    assert "".join(e["delta"] for e in events if e["tipo"] == "texto") == OUT_OF_SCOPE
    # Follow-up in the same thread must still see valid paired tool_call_ids.
    await ask(client, me, thread["id"], "¿Y ahora sí del colegio?")
    sent = fake_llm.calls[-1]
    tool_msgs = [m for m in sent if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["call_1", "call_2"]


async def test_oversized_block_projects_to_link_and_loads_via_dedicated_endpoint(
    client: httpx.AsyncClient,
    session: Session,
    fake_llm: FakeLLM,
    monkeypatch: pytest.MonkeyPatch,
):
    import chat.tools.blocks as blocks_mod

    # Lower inline limit in this test so the 3-row school sections table exceeds it.
    monkeypatch.setattr(blocks_mod, "MAX_INLINE_ROWS", 2)
    me = await session(ANA)
    other = await session(BETO)
    thread = (await client.post("/threads", headers=me)).json()
    fake_llm.script(
        tool_turn(arguments='{"mostrar_bloque": true}'),
        text_turn("Tu colegio tiene tres secciones. El detalle completo está en el enlace."),
    )

    events = await ask(client, me, thread["id"], "Dame el listado completo de secciones")

    kinds = [e["tipo"] for e in events]
    assert "tabla" not in kinds
    assert "enlace_bloque" in kinds
    assert kinds.index("texto") < kinds.index("enlace_bloque")
    link_evt = next(e for e in events if e["tipo"] == "enlace_bloque")
    message_id = events[-1]["message_id"]
    assert link_evt["message_id"] == message_id
    assert link_evt["block_index"] == 1
    assert link_evt["bloque_tipo"] == "tabla"
    assert link_evt["total_filas"] == 3

    messages = (await client.get(f"/threads/{thread['id']}/messages", headers=me)).json()
    assert [b["tipo"] for b in messages[-1]["blocks"]] == ["texto", "enlace_bloque"]

    # Dedicated endpoint returns the full stored block for the owning director…
    detail = await client.get(
        f"/threads/{thread['id']}/messages/{message_id}/blocks/{link_evt['block_index']}",
        headers=me,
    )
    assert detail.status_code == 200
    payload = detail.json()
    assert payload["block"]["tipo"] == "tabla"
    assert len(payload["block"]["filas"]) == 3

    # …and answers 404 for another director, text block index, or out-of-range index.
    assert (
        await client.get(
            f"/threads/{thread['id']}/messages/{message_id}/blocks/{link_evt['block_index']}",
            headers=other,
        )
    ).status_code == 404
    assert (
        await client.get(
            f"/threads/{thread['id']}/messages/{message_id}/blocks/0",
            headers=me,
        )
    ).status_code == 404
    assert (
        await client.get(
            f"/threads/{thread['id']}/messages/{message_id}/blocks/99",
            headers=me,
        )
    ).status_code == 404
