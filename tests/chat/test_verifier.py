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
from chat.verifier import CLOSING, Violation, answer_sources, correction, verify_answer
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


async def test_a_numbered_list_of_people_is_repaired(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    tracer, events, client, me, thread = await _repair(chat_client_for, session, fake_llm, NUMBERED)

    assert fake_llm.calls[2][-2] == {"role": "assistant", "content": NUMBERED}
    assert '"1. Rosa Quispe"' in fake_llm.calls[2][-1]["content"]
    assert fake_llm.tools[2] == []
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
        assert "4817" not in dumped and "Automatic review" not in dumped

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
