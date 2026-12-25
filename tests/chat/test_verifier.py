"""The post-verifier (CHAT_VERIFIER_ENABLED): its pure rules and correction, and through HTTP the
held draft, the one repair with no tools, the verdicts, and the checkpoint that never keeps a
rejected draft."""

import json
from datetime import date
from typing import Any

import httpx

from chat.graph import REVIEW_PREFIX, REVIEWING, thread_key
from chat.llm import ModelTurn
from chat.prompt import SchoolContext, calendar_anchor
from chat.service import ChatService
from chat.tools.scope import OUT_OF_SCOPE
from chat.verifier import (
    CLOSING,
    Violation,
    answer_sources,
    correction,
    strip_correction_preamble,
    unnumber_lists,
    verify_answer,
)
from tests.chat.conftest import (
    ANA,
    FakeLLM,
    FakeRouter,
    RecordingTracer,
    Session,
    decision,
    text_turn,
    tool_turn,
)
from tests.chat.test_answer_saved import app_of
from tests.chat.test_ask import ask
from tests.chat.test_router import mounted

SCHOOL = SchoolContext(
    school="Cristo Rey",
    today=date(2026, 12, 11),
    academic_year=2026,
    current_term_name="Trimestre III",
    current_term_starts_on=date(2026, 9, 14),
    current_term_ends_on=date(2026, 12, 18),
)

# --- the rules -----------------------------------------------------------------------------


def test_numbers_backed_by_a_result_the_question_or_the_anchor_pass():
    results = ['{"total_C": 1094, "porcentaje_C": 45.7, "periodo": "Trimestre II"}']
    sources = ["¿Cuántos alumnos tienen más de 3 C?", calendar_anchor(SCHOOL)]

    text = (
        "En el Trimestre II hay 1.094 niveles en C (45,7 %). Hoy, 11 de diciembre de 2026, los "
        "alumnos con más de 3 C siguen ahí."
    )

    assert verify_answer(text, results=results, sources=sources) == []


def test_each_broken_rule_is_one_violation_in_a_fixed_order():
    text = (
        "El mejor alumno es Kevin, en nivel satisfactorio, y hay 37 alumnos con C.\n\n"
        "| Área | C |\n|---|---|\n| Matemática | 12 |\n\n"
        "Con C:\n1. Brenda Quispe\n2. Kevin Huamaní"
    )

    found = verify_answer(text, results=['{"C": 12}'], sources=["¿Cómo vamos?"])

    assert found == [
        Violation("numeros", ("37",)),
        Violation("tabla", ("| Área | C |",)),
        Violation("lista_de_personas", ("1. Brenda Quispe",)),
        Violation("juicio", ("el mejor alumno",)),
        Violation("nombres_de_nivel", ("satisfactorio",)),
    ]


def test_list_markers_clock_times_and_unasked_suggestions_are_not_violations():
    text = (
        "En el Trimestre II, Matemática tiene niveles en C.\n\n"
        "Sugerencias:\n1. Reunión con el área a las 10:00 h.\n2. Revisar las competencias."
    )

    assert verify_answer(text, results=["{}"], sources=["¿Cómo va Matemática?"]) == []


def test_answer_sources_reads_every_tool_and_director_message_of_the_thread():
    call = {"id": "c1", "type": "function", "function": {"name": "x", "arguments": "{}"}}
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "¿Cuántos C hay?"},
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "c1", "content": '{"total_C": 1094}'},
        {"role": "assistant", "content": "Hay 1094 niveles en C."},
        {"role": "user", "content": "¿Y en 2do A?"},
        {"role": "assistant", "content": None, "tool_calls": [{**call, "id": "c2"}]},
        {"role": "tool", "tool_call_id": "c2", "content": '{"total_C": 31}'},
    ]

    results, sources = answer_sources(messages, SCHOOL)

    assert results == ['{"total_C": 1094}', '{"total_C": 31}']
    assert sources == ["¿Cuántos C hay?", "¿Y en 2do A?", calendar_anchor(SCHOOL)]
    assert answer_sources(messages, "Cristo Rey")[1] == ["¿Cuántos C hay?", "¿Y en 2do A?"]


def test_the_correction_names_each_item_and_closes_with_the_instruction():
    note = correction(
        [
            Violation("numeros", tuple(str(n) for n in range(101, 111))),
            Violation("tabla", ("| Área | C |",)),
            Violation("lista_de_personas", ("1. Brenda Quispe",)),
            Violation("juicio", ("el mejor alumno",)),
            Violation("nombres_de_nivel", ("satisfactorio", "avanzado")),
        ]
    )

    assert "101, 102, 103, 104, 105, 106, 107, 108 and 2 more" in note
    assert "109" not in note
    assert '"| Área | C |"' in note
    assert '"1. Brenda Quispe"' in note
    assert '"el mejor alumno"' in note
    assert '"satisfactorio", "avanzado"' in note
    assert "AD (Logro destacado)" in note
    assert "Do not call tools" in note
    assert note.endswith(CLOSING)


# --- through HTTP --------------------------------------------------------------------------

QUESTION = "¿Qué secciones tiene mi colegio?"
FIXED = "Tu colegio tiene tres secciones: 2do A, 3ro A y 5to B."
INVENTED = "Tu colegio tiene 4817 alumnos en tres secciones: 2do A, 3ro A y 5to B."
TABLE = "Estas son las secciones:\n\n| Sección |\n|---|\n| 2do A |\n| 3ro A |\n| 5to B |"
NUMBERED = "Docentes de tus secciones:\n1. Rosa Quispe\n2. Mario Huamaní"


def answer_of(events: list[dict[str, Any]]) -> str:
    return "".join(e["delta"] for e in events if e["tipo"] == "texto")


async def verified_client(
    chat_client_for: Any, fake_llm: FakeLLM, tracer: RecordingTracer, **settings: Any
) -> httpx.AsyncClient:
    return await chat_client_for(
        fake_llm, chat_tracer=tracer, chat_verifier_enabled=True, **settings
    )


async def new_thread(client: httpx.AsyncClient, me: dict[str, str]) -> str:
    return (await client.post("/threads", headers=me)).json()["id"]


async def saved_text(client: httpx.AsyncClient, me: dict[str, str], thread: str) -> list[str]:
    messages = (await client.get(f"/threads/{thread}/messages", headers=me)).json()
    return [b["md"] for b in messages[-1]["blocks"] if b["tipo"] == "texto"]


def outcomes(tracer: RecordingTracer, question: int = 0) -> list[tuple[str, str | None]]:
    return [(c["outcome"], c["reason"]) for c in tracer.questions[question].verifications]


async def test_a_clean_answer_passes_with_no_extra_call(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    tracer = RecordingTracer()
    client = await verified_client(chat_client_for, fake_llm, tracer)
    me = await session(ANA)
    thread = await new_thread(client, me)
    fake_llm.script(tool_turn(), text_turn(FIXED))

    events = await ask(client, me, thread, QUESTION)

    assert len(fake_llm.calls) == 2
    assert [e["delta"] for e in events if e["tipo"] == "texto"] == [FIXED], "once, whole"
    assert REVIEWING not in [e.get("texto") for e in events]
    assert events[-1]["tipo"] == "fin"
    assert await saved_text(client, me, thread) == [FIXED]
    assert outcomes(tracer) == [("passed", None)]
    check = tracer.questions[0].verifications[0]
    assert check["attempt"] == 0 and check["violations"] == [] and check["draft"] == FIXED
    assert "verification" not in {e["tipo"] for e in events}, "protocol v1 does not change"


async def _repair(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM, draft: str
) -> tuple[RecordingTracer, list[dict[str, Any]], httpx.AsyncClient, dict[str, str], str]:
    tracer = RecordingTracer()
    client = await verified_client(chat_client_for, fake_llm, tracer)
    me = await session(ANA)
    thread = await new_thread(client, me)
    fake_llm.script(tool_turn(), text_turn(draft), text_turn(FIXED))
    events = await ask(client, me, thread, QUESTION)
    return tracer, events, client, me, thread


async def test_an_invented_number_is_repaired_once_with_no_tools(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    tracer, events, client, me, thread = await _repair(chat_client_for, session, fake_llm, INVENTED)

    assert len(fake_llm.calls) == 3
    repair = fake_llm.calls[2]
    assert [m["role"] for m in repair] == ["user", "assistant", "tool", "assistant", "user"]
    assert repair[-2] == {"role": "assistant", "content": INVENTED}
    note = repair[-1]["content"]
    assert note.startswith(REVIEW_PREFIX) and "4817" in note and "Do not call tools" in note
    assert fake_llm.tools[2] == []
    assert fake_llm.systems[2] == fake_llm.systems[1], "the same system prompt"
    assert answer_of(events) == FIXED
    assert not any("4817" in json.dumps(e, ensure_ascii=False) for e in events)
    assert REVIEWING in [e.get("texto") for e in events]
    assert await saved_text(client, me, thread) == [FIXED]
    assert outcomes(tracer) == [("repairing", None), ("repaired", None)]
    first, second = tracer.questions[0].verifications
    assert first["violations"] == [{"rule": "numeros", "items": ["4817"]}]
    assert (second["attempt"], second["violations"]) == (1, [])


async def test_a_markdown_table_is_repaired(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    tracer, events, client, me, thread = await _repair(chat_client_for, session, fake_llm, TABLE)

    assert fake_llm.calls[2][-2] == {"role": "assistant", "content": TABLE}
    assert '"| Sección |"' in fake_llm.calls[2][-1]["content"]
    assert fake_llm.tools[2] == []
    assert answer_of(events) == FIXED
    assert await saved_text(client, me, thread) == [FIXED]
    assert tracer.questions[0].verifications[0]["violations"] == [
        {"rule": "tabla", "items": ["| Sección |"]}
    ]


async def test_a_numbered_list_of_people_becomes_bullets_with_no_extra_call(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    tracer = RecordingTracer()
    client = await verified_client(chat_client_for, fake_llm, tracer)
    me = await session(ANA)
    thread = await new_thread(client, me)
    fake_llm.script(tool_turn(), text_turn(NUMBERED))

    events = await ask(client, me, thread, QUESTION)

    bulleted = "Docentes de tus secciones:\n- Rosa Quispe\n- Mario Huamaní"
    assert len(fake_llm.calls) == 2
    assert answer_of(events) == bulleted
    assert REVIEWING not in [e.get("texto") for e in events]
    assert await saved_text(client, me, thread) == [bulleted]
    assert outcomes(tracer) == [("repairing_locally", None), ("repaired", None)]
    first, second = tracer.questions[0].verifications
    assert first["violations"] == [{"rule": "lista_de_personas", "items": ["1. Rosa Quispe"]}]
    assert (second["attempt"], second["violations"], second["local"]) == (0, [], True)


async def test_a_numbered_list_with_another_broken_rule_is_repaired_by_the_model(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    draft = NUMBERED + "\nSon 4817 en total."
    tracer, events, client, me, thread = await _repair(chat_client_for, session, fake_llm, draft)

    assert len(fake_llm.calls) == 3
    assert '"1. Rosa Quispe"' in fake_llm.calls[2][-1]["content"]
    assert answer_of(events) == FIXED
    assert outcomes(tracer) == [("repairing", None), ("repaired", None)]


async def test_a_repair_that_appends_a_correction_goes_out_as_the_corrected_answer_only(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    # base-primero-tii: the repair repeated the draft, then «--- **Corrección:** … Lo corrijo
    # así:» and the corrected answer.
    tracer = RecordingTracer()
    client = await verified_client(chat_client_for, fake_llm, tracer)
    me = await session(ANA)
    thread = await new_thread(client, me)
    echoed = (
        f"{INVENTED}\n\n---\n\n**Corrección:** El total (4817) no aparece en el resultado. "
        f"Lo corrijo así:\n\n{FIXED}"
    )
    fake_llm.script(tool_turn(), text_turn(INVENTED), text_turn(echoed))

    events = await ask(client, me, thread, QUESTION)

    assert answer_of(events) == FIXED
    assert await saved_text(client, me, thread) == [FIXED]
    assert outcomes(tracer) == [("repairing", None), ("repaired", None)]


async def test_a_repair_that_still_breaks_a_rule_is_emitted_and_unresolved(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    tracer = RecordingTracer()
    client = await verified_client(chat_client_for, fake_llm, tracer)
    me = await session(ANA)
    thread = await new_thread(client, me)
    still = "Tu colegio tiene 5123 alumnos en tres secciones."
    fake_llm.script(tool_turn(), text_turn(INVENTED), text_turn(still), text_turn("never read"))

    events = await ask(client, me, thread, QUESTION)

    assert len(fake_llm.calls) == 3 and len(fake_llm.turns) == 1, "no fourth call"
    assert answer_of(events) == still
    assert "error" not in {e["tipo"] for e in events}
    assert await saved_text(client, me, thread) == [still]
    assert outcomes(tracer) == [("repairing", None), ("unresolved", "sigue_fallando")]
    assert tracer.questions[0].verifications[1]["violations"] == [
        {"rule": "numeros", "items": ["5123"]}
    ]


async def test_the_checkpoint_never_keeps_the_rejected_draft(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    _tracer, _events, client, me, thread = await _repair(
        chat_client_for, session, fake_llm, INVENTED
    )
    chat: ChatService = app_of(client).state.chat
    assert chat.saver is not None
    config: Any = {"configurable": {"thread_id": thread_key(ANA, thread)}}

    state = await chat.graph.aget_state(config)
    messages = state.values["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "tool", "assistant"]
    assert messages[-1] == {"role": "assistant", "content": FIXED}
    assert "pending_answer" not in state.values and "repair_note" not in state.values
    assert state.values["repair_attempts"] == 1
    checkpoints = [saved async for saved in chat.saver.alist(config)]
    assert len(checkpoints) > 3
    for saved in checkpoints:
        dumped = json.dumps(
            [saved.checkpoint, saved.metadata, saved.pending_writes],
            default=repr,
            ensure_ascii=False,
        )
        # The draft's words, not its bare number: LangGraph's channel versions are random digits.
        assert "4817 alumnos" not in dumped and "Automatic review" not in dumped

    # The next question's history has the fixed answer only.
    fake_llm.script(text_turn("Son de turno mañana."))
    await ask(client, me, thread, "¿De qué turno son?")
    assert not any("4817" in json.dumps(m, ensure_ascii=False) for m in fake_llm.calls[-1])
    assert fake_llm.calls[-1][3] == {"role": "assistant", "content": FIXED}


async def test_without_a_model_call_left_the_draft_is_emitted_unrepaired(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    tracer = RecordingTracer()
    client = await verified_client(chat_client_for, fake_llm, tracer, chat_max_model_calls=2)
    me = await session(ANA)
    thread = await new_thread(client, me)
    fake_llm.script(tool_turn(), text_turn(INVENTED))

    events = await ask(client, me, thread, QUESTION)

    assert len(fake_llm.calls) == 2
    assert answer_of(events) == INVENTED
    assert outcomes(tracer) == [("unresolved", "sin_presupuesto")]
    assert tracer.questions[0].verifications[0]["attempt"] == 0


async def test_a_repair_call_that_fails_emits_the_draft_with_no_error(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    tracer = RecordingTracer()
    client = await verified_client(chat_client_for, fake_llm, tracer)
    me = await session(ANA)
    thread = await new_thread(client, me)
    fake_llm.script(tool_turn(), text_turn(INVENTED), RuntimeError("the API is down"))

    events = await ask(client, me, thread, QUESTION)

    assert len(fake_llm.calls) == 3
    assert answer_of(events) == INVENTED
    assert "error" not in {e["tipo"] for e in events} and events[-1]["tipo"] == "fin"
    assert await saved_text(client, me, thread) == [INVENTED]
    assert outcomes(tracer) == [("repairing", None), ("unresolved", "repair_error")]


async def test_a_repair_cut_by_the_length_keeps_the_draft(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    tracer = RecordingTracer()
    client = await verified_client(chat_client_for, fake_llm, tracer)
    me = await session(ANA)
    thread = await new_thread(client, me)
    cut = ModelTurn(
        message={"role": "assistant", "content": "Tu colegio tiene tres"},
        stop_reason="length",
        model="fake-model",
        input_tokens=150,
        output_tokens=20,
    )
    fake_llm.script(tool_turn(), text_turn(INVENTED), cut)

    events = await ask(client, me, thread, QUESTION)

    assert answer_of(events) == INVENTED
    assert "error" not in {e["tipo"] for e in events}
    assert outcomes(tracer) == [("repairing", None), ("unresolved", "repair_length")]


async def test_a_cut_turn_is_not_verified_and_its_text_comes_before_the_error(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    tracer = RecordingTracer()
    client = await verified_client(chat_client_for, fake_llm, tracer)
    me = await session(ANA)
    thread = await new_thread(client, me)
    fake_llm.script(
        tool_turn(),
        ModelTurn(
            message={"role": "assistant", "content": INVENTED},
            stop_reason="length",
            model="fake-model",
            input_tokens=150,
            output_tokens=20,
        ),
    )

    events = await ask(client, me, thread, QUESTION)

    kinds = [e["tipo"] for e in events]
    assert answer_of(events) == INVENTED
    assert kinds.index("texto") < kinds.index("error")
    assert next(e for e in events if e["tipo"] == "error")["codigo"] == "cortada"
    assert len(fake_llm.calls) == 2
    assert tracer.questions[0].verifications == []


async def test_the_out_of_scope_answer_is_not_verified(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    tracer = RecordingTracer()
    client = await verified_client(chat_client_for, fake_llm, tracer)
    me = await session(ANA)
    thread = await new_thread(client, me)
    fake_llm.script(tool_turn(name="fuera_de_alcance"))

    events = await ask(client, me, thread, "¿Qué hay de almuerzo hoy?")

    assert answer_of(events) == OUT_OF_SCOPE
    assert tracer.questions[0].verifications == []


async def test_with_the_verifier_off_the_answer_streams_as_before(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    tracer = RecordingTracer()
    client = await chat_client_for(fake_llm, chat_tracer=tracer)
    me = await session(ANA)
    thread = await new_thread(client, me)
    fake_llm.script(tool_turn(), text_turn(INVENTED))

    events = await ask(client, me, thread, QUESTION)

    assert answer_of(events) == INVENTED
    assert len(fake_llm.calls) == 2
    assert tracer.questions[0].verifications == []
    assert "verifier" not in app_of(client).state.chat.graph.get_graph().nodes


async def test_the_router_and_the_verifier_work_together(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    router = FakeRouter()
    tracer = RecordingTracer()
    client = await verified_client(
        chat_client_for, fake_llm, tracer, chat_router=router, chat_router_enabled=True
    )
    assert "verifier" in app_of(client).state.chat.graph.get_graph().nodes
    me = await session(ANA)
    thread = await new_thread(client, me)
    router.script(decision("niveles_de_logro", mode="precise"))
    fake_llm.script(
        tool_turn(name="resumen_de_niveles"),
        text_turn("En el Trimestre II hay 4817 niveles en C."),
        text_turn("En el Trimestre II hay niveles en C."),
    )

    events = await ask(client, me, thread, "¿Cuántos C hay en el colegio?")

    assert answer_of(events) == "En el Trimestre II hay niveles en C."
    assert fake_llm.tools == [mounted("niveles_de_logro")] * 2 + [[]]
    assert fake_llm.systems[2] == fake_llm.systems[0], "the scoped prompt for the repair too"
    assert outcomes(tracer) == [("repairing", None), ("repaired", None)]


def test_verify_answer_flags_promised_block_only_when_no_block_was_emitted():
    text = "En el Bimestre III hay 18 niveles en C. El gráfico está visible abajo."
    assert verify_answer(text, results=['{"C": 18}'], sources=[], has_block=True) == []
    violations = verify_answer(text, results=['{"C": 18}'], sources=[], has_block=False)
    assert [v.rule for v in violations] == ["promesa_de_bloque"]
    note = correction(violations)
    assert "no visual block was emitted" in note and note.endswith(CLOSING)


async def test_verifier_rescues_candidate_block_when_director_asks_for_chart(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    tracer = RecordingTracer()
    client = await verified_client(chat_client_for, fake_llm, tracer)
    me = await session(ANA)
    thread = await new_thread(client, me)
    # Model forgets mostrar_bloque=true, yet the director asked for a chart.
    fake_llm.script(
        tool_turn(name="resumen_de_niveles", arguments='{"mostrar_bloque": false}'),
        text_turn("En el Bimestre III hay 18 niveles en C."),
    )

    events = await ask(client, me, thread, "Muéstrame un gráfico de niveles de logro")

    assert [e["tipo"] for e in events if e["tipo"] == "barras_apiladas"] == ["barras_apiladas"]
    assert outcomes(tracer) == [("passed", None)]
    messages = (await client.get(f"/threads/{thread}/messages", headers=me)).json()
    assert [b["tipo"] for b in messages[-1]["blocks"]] == ["texto", "barras_apiladas"]


async def test_verifier_rescues_candidate_block_when_text_promises_chart_below(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    tracer = RecordingTracer()
    client = await verified_client(chat_client_for, fake_llm, tracer)
    me = await session(ANA)
    thread = await new_thread(client, me)
    # Follow-up without "gráfico" in the question, model omits mostrar_bloque, yet promises it below.
    fake_llm.script(
        tool_turn(name="evolucion_temporal", arguments='{"indicador": "logro"}'),
        text_turn("La evolución del Bimestre I al III está visible abajo en el gráfico."),
    )

    events = await ask(client, me, thread, "Sí, el total del área")

    assert [e["tipo"] for e in events if e["tipo"] == "lineas"] == ["lineas"]
    assert outcomes(tracer) == [("passed", None)]
    messages = (await client.get(f"/threads/{thread}/messages", headers=me)).json()
    assert [b["tipo"] for b in messages[-1]["blocks"]] == ["texto", "lineas"]


async def test_verifier_repairs_ghost_chart_promise_when_no_candidate_block_exists(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    tracer = RecordingTracer()
    client = await verified_client(chat_client_for, fake_llm, tracer)
    me = await session(ANA)
    thread = await new_thread(client, me)
    # Tool returns sin_datos (no candidate block), yet the model claims a chart is visible below.
    fake_llm.script(
        tool_turn(name="resumen_de_niveles", arguments='{"area": "Comunicación", "grado": "5to"}'),
        text_turn("No hay datos disponibles. El gráfico está visible abajo con las dos líneas."),
        text_turn("No hay datos registrados para ese alcance."),
    )

    events = await ask(client, me, thread, "Muéstrame el gráfico")

    assert [e["tipo"] for e in events if e["tipo"] not in ("estado", "texto", "fin")] == []
    assert answer_of(events) == "No hay datos registrados para ese alcance."
    assert outcomes(tracer) == [("repairing", None), ("repaired", None)]
    assert tracer.questions[0].verifications[0]["violations"][0]["rule"] == "promesa_de_bloque"


async def test_plain_count_question_does_not_rescue_unasked_block(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    tracer = RecordingTracer()
    client = await verified_client(chat_client_for, fake_llm, tracer)
    me = await session(ANA)
    thread = await new_thread(client, me)
    fake_llm.script(
        tool_turn(name="resumen_de_niveles", arguments='{"mostrar_bloque": false}'),
        text_turn("En el Bimestre III hay 18 niveles en C. ¿Te gustaría ver un gráfico?"),
    )

    events = await ask(client, me, thread, "¿Cuántas C hay en el colegio?")

    # The chart is only offered (sugerencias_visuales), never drawn.
    shown = [e["tipo"] for e in events if e["tipo"] not in ("estado", "texto", "fin")]
    assert shown == ["sugerencias_visuales"]
    assert outcomes(tracer) == [("passed", None)]


async def test_verifier_fixes_se_muestra_arriba_locally_without_extra_model_call(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    tracer = RecordingTracer()
    client = await verified_client(chat_client_for, fake_llm, tracer)
    me = await session(ANA)
    thread = await new_thread(client, me)
    fake_llm.script(
        tool_turn(name="resumen_de_niveles", arguments='{"mostrar_bloque": true}'),
        text_turn("En el Bimestre III hay 18 niveles en C. El detalle se muestra arriba."),
    )

    events = await ask(client, me, thread, "Muéstrame un gráfico de niveles de logro")

    expected = "En el Bimestre III hay 18 niveles en C. El detalle se muestra abajo."
    assert len(fake_llm.calls) == 2
    assert answer_of(events) == expected
    assert REVIEWING not in [e.get("texto") for e in events]
    assert await saved_text(client, me, thread) == [expected]
    assert outcomes(tracer) == [("repairing_locally", None), ("repaired", None)]
    first, second = tracer.questions[0].verifications
    assert first["violations"] == [{"rule": "posicion_de_bloque", "items": ["se muestra arriba"]}]
    assert (second["attempt"], second["violations"], second["local"]) == (0, [], True)


async def test_explicit_table_request_projects_visual_block_to_standalone_table(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    tracer = RecordingTracer()
    client = await verified_client(chat_client_for, fake_llm, tracer)
    me = await session(ANA)
    thread = await new_thread(client, me)
    fake_llm.script(
        tool_turn(name="resumen_de_niveles", arguments='{"mostrar_bloque": true}'),
        text_turn("En el Bimestre III hay 18 niveles en C."),
    )

    events = await ask(client, me, thread, "Muéstrame en tabla los niveles de logro")

    assert [e["tipo"] for e in events if e["tipo"] == "tabla"] == ["tabla"]
    assert not any(e["tipo"] == "barras_apiladas" for e in events)
    messages = (await client.get(f"/threads/{thread}/messages", headers=me)).json()
    assert [b["tipo"] for b in messages[-1]["blocks"]] == ["texto", "tabla"]


# --- fixes with no model --------------------------------------------------------------------


def test_unnumber_lists_turns_every_numbered_line_into_a_bullet():
    text = "Hay dos:\n1. **Quispe Apaza, Yolanda** – 2do B\n  2) Ana Ruiz\nSon 3. y nada más"
    assert unnumber_lists(text) == (
        "Hay dos:\n- **Quispe Apaza, Yolanda** – 2do B\n  - Ana Ruiz\nSon 3. y nada más"
    )


BASE_PRIMERO_TII = """En el Trimestre II, primero de secundaria registró un **45.7 % de logro** \
(A + AD) sobre 1232 niveles registrados de 56 alumnos.

¿Quieres ver quiénes son los 20 alumnos con C?

---

**Corrección:** El total de niveles (1232) no aparece en el resultado de la herramienta; los \
`totales_de_niveles` dan AD=112, A=451, B=556, C=113 sin un total explícito. Lo corrijo así:

En el Trimestre II, primero de secundaria registró un **45.7 % de logro** (A + AD) en los \
niveles evaluados de 56 alumnos.

¿Quieres ver quiénes son los 20 alumnos con C?"""


def test_strip_correction_preamble_keeps_only_the_corrected_answer():
    assert strip_correction_preamble(BASE_PRIMERO_TII) == (
        "En el Trimestre II, primero de secundaria registró un **45.7 % de logro** (A + AD) en "
        "los niveles evaluados de 56 alumnos.\n\n¿Quieres ver quiénes son los 20 alumnos con C?"
    )
    assert strip_correction_preamble("**Respuesta corregida:**\n\nHola.\n\nAdiós.") == (
        "Hola.\n\nAdiós."
    )
    # An explanation with no «Lo corrijo así»: the answer is the paragraph after it.
    assert strip_correction_preamble("Borrador.\n\nCorrección: quité el 4817.\n\nNuevo.") == (
        "Nuevo."
    )


def test_a_heading_followed_by_a_multi_paragraph_answer_keeps_every_paragraph():
    for text in (
        "**Corrección:** En el Trimestre II hay 113 niveles en C.\n\n¿Quieres ver la lista?",
        f"{INVENTED}\n\n---\n\n**Corrección:** {FIXED}\n\nSon tres en total.",
    ):
        kept = strip_correction_preamble(text)
        assert kept == text.split("**Corrección:** ")[1], text


def test_the_transition_is_found_without_accents_and_on_the_same_line():
    for transition in ("Lo corrijo asi:", "Lo corrijo así:", "Version corregida:"):
        text = f"Borrador.\n\n**Corrección:** quité el 4817. {transition} {FIXED}\n\nFin."
        assert strip_correction_preamble(text) == f"{FIXED}\n\nFin.", transition
    text = "Borrador.\n\nCorreccion: el 4817 no aparece. Lo corrijo asi:\n\nNuevo.\n\nOtro."
    assert strip_correction_preamble(text) == "Nuevo.\n\nOtro."


def test_strip_correction_preamble_leaves_any_other_answer_as_it_is():
    for text in (
        FIXED,
        "La corrección de evidencias está al 80 %.",
        "Borrador.\n\n**Corrección:** quité el número.",  # nothing would be left
    ):
        assert strip_correction_preamble(text) == text
