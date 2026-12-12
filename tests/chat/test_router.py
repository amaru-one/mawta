"""The router in front of the agent, through HTTP: the tools and the prompt each route mounts,
follow-ups, the out-of-scope shortcut and its veto, failing open, the widening after
sin_herramienta, and the router off."""

from typing import Any

import httpx
import pytest

from agent.llm import Usage
from agent.llm.fake import Fake, FakeReply
from chat.prompt import VOICE_NOTES
from chat.router import BASE_TOOLS, DOMAIN_ROUTES, ModelRouter
from chat.tools import REGISTRY
from chat.tools.scope import OUT_OF_SCOPE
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
from tests.chat.test_ask import ask
from tests.chat.test_question_bank import bank_row
from tests.conftest import Admin

EVERY_TOOL = list(REGISTRY)


def mounted(*routes: str) -> list[str]:
    """The tools the routes mount, in the registry's order."""
    names = set(BASE_TOOLS)
    for route in routes:
        names.update(DOMAIN_ROUTES[route])
    return [n for n in REGISTRY if n in names]


def answer_of(events: list[dict[str, Any]]) -> str:
    return "".join(e["delta"] for e in events if e["tipo"] == "texto")


async def routed_client(
    chat_client_for: Any,
    fake_llm: FakeLLM,
    router: FakeRouter,
    tracer: RecordingTracer | None = None,
    **settings: Any,
) -> httpx.AsyncClient:
    return await chat_client_for(
        fake_llm,
        chat_tracer=tracer,
        chat_router=router,
        chat_router_enabled=True,
        **settings,
    )


async def new_thread(client: httpx.AsyncClient, me: dict[str, str]) -> str:
    return (await client.post("/threads", headers=me)).json()["id"]


async def test_one_route_mounts_its_tools_and_a_scoped_prompt(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    router = FakeRouter()
    tracer = RecordingTracer()
    client = await routed_client(chat_client_for, fake_llm, router, tracer)
    me = await session(ANA)
    thread = await new_thread(client, me)
    router.script(decision("niveles_de_logro", mode="precise"))
    fake_llm.script(
        tool_turn(name="resumen_de_niveles"),
        text_turn("En el Trimestre II hay niveles en C."),
    )

    events = await ask(client, me, thread, "¿Cuántos C hay en el colegio?")

    assert answer_of(events) == "En el Trimestre II hay niveles en C."
    assert router.calls == [("¿Cuántos C hay en el colegio?", "")]
    assert fake_llm.tools == [mounted("niveles_de_logro")] * 2
    system = fake_llm.systems[0]
    assert "- resumen_de_niveles:" in system and "- asistencia:" not in system
    assert VOICE_NOTES not in system
    assert "It reads as a precise question" in system
    assert system != tracer.questions[0].system, "the trace keeps the base prompt"
    # The route is for the trace and the evaluation, not for the stream.
    assert "route" not in {e["tipo"] for e in events}
    route = tracer.questions[0].routers[0]["result"]
    assert route["routes"] == ["niveles_de_logro"] and route["tools"] == fake_llm.tools[0]
    assert route["fallback"] is None and route["full_set"] is None


async def test_two_routes_mount_both_and_the_voice_notes_section(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    router = FakeRouter()
    client = await routed_client(chat_client_for, fake_llm, router)
    me = await session(ANA)
    thread = await new_thread(client, me)
    router.script(decision("niveles_de_logro", "notas_de_voz"))
    fake_llm.script(text_turn("Necesito saber de qué alumno se trata."))

    await ask(client, me, thread, "¿Qué dicen las notas de voz de los alumnos con C?")

    assert fake_llm.tools == [mounted("niveles_de_logro", "notas_de_voz")]
    assert VOICE_NOTES in fake_llm.systems[0]


async def test_more_than_two_domain_routes_mount_every_tool_and_the_full_prompt(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    router = FakeRouter()
    tracer = RecordingTracer()
    client = await routed_client(chat_client_for, fake_llm, router, tracer)
    me = await session(ANA)
    thread = await new_thread(client, me)
    router.script(decision("niveles_de_logro", "alumno", "trabajo_docente"))
    fake_llm.script(text_turn("Hay tres secciones."))

    await ask(client, me, thread, "¿Cómo va todo?")

    assert fake_llm.tools == [EVERY_TOOL]
    assert fake_llm.systems == [tracer.questions[0].system]
    assert tracer.questions[0].routers[0]["result"]["full_set"] == "too_many_routes"


async def test_a_follow_up_adds_the_routes_of_the_earlier_tools(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    router = FakeRouter()
    client = await routed_client(chat_client_for, fake_llm, router)
    me = await session(ANA)
    thread = await new_thread(client, me)
    router.script(decision("niveles_de_logro"), decision("follow_up", mode="precise"))
    fake_llm.script(
        tool_turn(name="resumen_de_niveles", arguments='{"area": "Matemática"}'),
        text_turn("En el Trimestre II, Matemática tiene niveles en C."),
        text_turn("Es el 20 % de los niveles."),
    )

    await ask(client, me, thread, "¿Cómo vamos en matemática?")
    await ask(client, me, thread, "¿Y en porcentaje?")

    assert fake_llm.tools[-1] == mounted("niveles_de_logro")
    question, recent = router.calls[1]
    assert question == "¿Y en porcentaje?"
    assert "Director: ¿Cómo vamos en matemática?" in recent
    assert "Tools: resumen_de_niveles(area='Matemática')" in recent
    assert "Assistant: En el Trimestre II, Matemática tiene niveles en C." in recent
    assert "periodo" not in recent, "never a tool's result"


async def test_the_question_of_a_failed_turn_is_left_out_of_the_digest(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    router = FakeRouter()
    client = await routed_client(chat_client_for, fake_llm, router)
    me = await session(ANA)
    thread = await new_thread(client, me)
    router.script(decision("niveles_de_logro"), decision("niveles_de_logro"))
    fake_llm.script(TimeoutError("the model took too long"), text_turn("Hay niveles en C."))

    await ask(client, me, thread, "¿Cómo vamos en matemática?")
    await ask(client, me, thread, "¿Cómo vamos en comunicación?")

    assert router.calls[1] == ("¿Cómo vamos en comunicación?", "")


async def test_the_answer_to_a_clarification_keeps_the_earlier_tools(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    router = FakeRouter()
    client = await routed_client(chat_client_for, fake_llm, router)
    me = await session(ANA)
    thread = await new_thread(client, me)
    # The second decision forgets follow_up: the tool's clarification is enough.
    router.script(decision("niveles_de_logro", mode="clarify"), decision("trabajo_docente"))
    fake_llm.script(
        # "primero" matches no grade of the test school: the tool answers with options.
        tool_turn(name="resumen_de_niveles", arguments='{"grado": "primero"}'),
        text_turn("¿Te refieres a primero de primaria o a primero de secundaria?"),
        text_turn("Primero de secundaria tiene niveles en C."),
    )

    await ask(client, me, thread, "¿Cómo le fue a primero?")
    await ask(client, me, thread, "De secundaria")

    assert fake_llm.tools[-1] == mounted("niveles_de_logro", "trabajo_docente")


async def test_a_closing_offer_does_not_carry_the_earlier_tools_to_a_new_topic(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    router = FakeRouter()
    client = await routed_client(chat_client_for, fake_llm, router)
    me = await session(ANA)
    thread = await new_thread(client, me)
    router.script(decision("niveles_de_logro"), decision("trabajo_docente"))
    fake_llm.script(
        tool_turn(name="resumen_de_niveles"),
        text_turn("Hay niveles en C en el periodo. ¿Quieres ver los alumnos con C?"),
        text_turn("La participación docente está al día."),
    )

    await ask(client, me, thread, "¿Cómo vamos en niveles?")
    await ask(client, me, thread, "¿Cómo va la participación de los docentes?")

    # The answer was built on data and only offered next steps: the new topic gets its route.
    assert fake_llm.tools[-1] == mounted("trabajo_docente")


async def test_out_of_scope_is_answered_by_the_router_without_the_model(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM, admin: Admin
):
    router = FakeRouter()
    tracer = RecordingTracer()
    client = await routed_client(chat_client_for, fake_llm, router, tracer)
    me = await session(ANA)
    thread = await new_thread(client, me)
    router.script(decision("out_of_scope", mode="precise"))

    events = await ask(client, me, thread, "¿Qué hay de almuerzo hoy?")

    assert fake_llm.calls == []
    assert answer_of(events) == OUT_OF_SCOPE
    assert "Revisando qué puedo consultar…" in [e.get("texto") for e in events]
    assert await bank_row(admin, thread, "¿Qué hay de almuerzo hoy?") == {
        "status": "fuera_de_alcance",
        "tool_name": None,
    }
    recorded = tracer.questions[0]
    assert recorded.tools == [
        {
            "name": "fuera_de_alcance",
            "input": {"origen": "router"},
            "result": ({"respuesta": OUT_OF_SCOPE}, False),
        }
    ]
    assert recorded.routers[0]["result"]["short_circuit"] is True
    saved = await (
        await admin.execute(
            "select model, input_tokens, output_tokens, tool_calls from chat.messages"
            " where thread_id = %s and author = 'mawta'",
            (thread,),
        )
    ).fetchone()
    assert saved is not None
    assert (saved["model"], saved["input_tokens"], saved["output_tokens"]) == (
        "fake-router",
        900,
        15,
    )
    assert saved["tool_calls"][0]["input"] == {"origen": "router"}

    # The next question carries a well-formed history: the question and the fixed answer.
    router.script(decision("niveles_de_logro"))
    fake_llm.script(text_turn("Claro."))
    await ask(client, me, thread, "Ok, gracias")
    assert [m["role"] for m in fake_llm.calls[-1]] == ["user", "assistant", "user"]
    assert fake_llm.calls[-1][1]["content"] == OUT_OF_SCOPE


async def test_the_routers_tokens_are_saved_with_every_answer(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM, admin: Admin
):
    # Not only on the shortcut: chat.messages counts the router's call next to the agent's,
    # and keeps the chat's model.
    router = FakeRouter()
    client = await routed_client(chat_client_for, fake_llm, router)
    me = await session(ANA)
    thread = await new_thread(client, me)
    router.script(decision("niveles_de_logro"))
    fake_llm.script(tool_turn(name="resumen_de_niveles"), text_turn("Hay niveles en C."))

    await ask(client, me, thread, "¿Cómo vamos en niveles?")

    saved = await (
        await admin.execute(
            "select model, input_tokens, output_tokens from chat.messages"
            " where thread_id = %s and author = 'mawta'",
            (thread,),
        )
    ).fetchone()
    assert saved is not None
    # Router 900/15, then the agent's tool turn 100/10 and its answer 150/20.
    assert (saved["model"], saved["input_tokens"], saved["output_tokens"]) == (
        "fake-model",
        900 + 100 + 150,
        15 + 10 + 20,
    )


@pytest.mark.parametrize(
    ("question", "routes"),
    [
        # A school word: the agent decides, as without a router.
        ("Redáctame una carta para los padres sobre la kermesse del sábado.", ("out_of_scope",)),
        # out_of_scope with another route is no lone out_of_scope.
        ("¿Qué hay de almuerzo hoy?", ("out_of_scope", "niveles_de_logro")),
    ],
)
async def test_a_vetoed_out_of_scope_mounts_every_tool(
    chat_client_for: Any,
    session: Session,
    fake_llm: FakeLLM,
    question: str,
    routes: tuple[str, ...],
):
    router = FakeRouter()
    tracer = RecordingTracer()
    client = await routed_client(chat_client_for, fake_llm, router, tracer)
    me = await session(ANA)
    thread = await new_thread(client, me)
    router.script(decision(*routes, mode="draft"))
    fake_llm.script(text_turn("Estimadas familias: les escribimos el [fecha]."))

    events = await ask(client, me, thread, question)

    assert answer_of(events) == "Estimadas familias: les escribimos el [fecha]."
    assert fake_llm.tools == [EVERY_TOOL]
    assert fake_llm.systems == [tracer.questions[0].system]
    route = tracer.questions[0].routers[0]["result"]
    assert route["full_set"] == "out_of_scope_vetoed" and route["short_circuit"] is False


async def test_out_of_scope_after_a_question_of_the_assistant_is_vetoed(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    router = FakeRouter()
    client = await routed_client(chat_client_for, fake_llm, router)
    me = await session(ANA)
    thread = await new_thread(client, me)
    router.script(decision("niveles_de_logro"), decision("out_of_scope"))
    fake_llm.script(
        text_turn("Hay niveles en C. ¿Quieres ver los alumnos?"),
        text_turn("De acuerdo."),
    )

    await ask(client, me, thread, "¿Cómo vamos?")
    events = await ask(client, me, thread, "No, gracias")

    assert answer_of(events) == "De acuerdo."
    assert fake_llm.tools[-1] == EVERY_TOOL


@pytest.mark.parametrize(
    ("failure", "delay", "reason"),
    [
        (RuntimeError("the router is down"), 0.0, "error:RuntimeError"),
        (ValueError("the route is not a JSON object"), 0.0, "invalid"),
        (None, 1.0, "timeout"),
    ],
)
async def test_a_failing_router_mounts_every_tool_and_the_base_prompt(
    chat_client_for: Any,
    session: Session,
    fake_llm: FakeLLM,
    failure: Exception | None,
    delay: float,
    reason: str,
):
    router = FakeRouter(delay=delay)
    tracer = RecordingTracer()
    client = await routed_client(
        chat_client_for, fake_llm, router, tracer, chat_router_timeout=0.05
    )
    me = await session(ANA)
    thread = await new_thread(client, me)
    router.script(failure if failure is not None else decision("niveles_de_logro"))
    fake_llm.script(tool_turn(), text_turn("Tres secciones: 2do A, 3ro A y 5to B."))

    events = await ask(client, me, thread, "¿Qué secciones hay?")

    assert answer_of(events) == "Tres secciones: 2do A, 3ro A y 5to B."
    assert fake_llm.tools == [EVERY_TOOL, EVERY_TOOL]
    assert fake_llm.systems == [tracer.questions[0].system] * 2
    route = tracer.questions[0].routers[0]["result"]
    assert route["fallback"] == reason and route["full_set"] == "fallback"
    assert route["tools"] is None


async def test_each_question_is_routed_on_its_own(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    router = FakeRouter()
    tracer = RecordingTracer()
    client = await routed_client(chat_client_for, fake_llm, router, tracer)
    me = await session(ANA)
    thread = await new_thread(client, me)
    router.script(decision("niveles_de_logro"), RuntimeError("down"))
    fake_llm.script(text_turn("Hay niveles en C."), text_turn("Tres secciones."))

    await ask(client, me, thread, "¿Cómo vamos en niveles?")
    await ask(client, me, thread, "¿Qué secciones hay?")

    assert fake_llm.tools == [mounted("niveles_de_logro"), EVERY_TOOL]
    assert fake_llm.systems[1] == tracer.questions[1].system


async def test_sin_herramienta_with_scoped_tools_widens_them_instead_of_running(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM, admin: Admin
):
    router = FakeRouter()
    tracer = RecordingTracer()
    client = await routed_client(chat_client_for, fake_llm, router, tracer)
    me = await session(ANA)
    thread = await new_thread(client, me)
    router.script(decision("trabajo_docente"))
    fake_llm.script(
        tool_turn(name="sin_herramienta", arguments='{"tema": "niveles de logro"}'),
        tool_turn("call_2", name="resumen_de_niveles"),
        text_turn("En el Trimestre II hay niveles en C."),
    )

    await ask(client, me, thread, "¿Cómo van los niveles de logro?")

    assert fake_llm.tools == [mounted("trabajo_docente"), EVERY_TOOL, EVERY_TOOL]
    assert fake_llm.systems[1] == tracer.questions[0].system, "the full prompt"
    note = fake_llm.calls[1][-1]
    assert note["role"] == "tool" and "Not run: every tool is now available" in note["content"]
    assert await bank_row(admin, thread, "¿Cómo van los niveles de logro?") == {
        "status": "respondida",
        "tool_name": "resumen_de_niveles",
    }
    assert [t["name"] for t in tracer.questions[0].tools] == [
        "sin_herramienta",
        "resumen_de_niveles",
    ]


async def test_sin_herramienta_runs_when_the_router_said_the_data_is_missing(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM, admin: Admin
):
    router = FakeRouter()
    client = await routed_client(chat_client_for, fake_llm, router)
    me = await session(ANA)
    thread = await new_thread(client, me)
    router.script(decision("missing_data", mode="precise"))
    fake_llm.script(
        tool_turn(name="sin_herramienta", arguments='{"tema": "pagos de pensiones"}'),
        text_turn("Mawta todavía no registra pagos de pensiones."),
    )

    await ask(client, me, thread, "¿Qué familias deben pensiones?")

    assert fake_llm.tools == [mounted(), mounted()]
    assert await bank_row(admin, thread, "¿Qué familias deben pensiones?") == {
        "status": "necesita_tool",
        "tool_name": "pagos de pensiones",
    }


async def test_with_the_router_off_it_is_never_called(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    router = FakeRouter()
    client = await chat_client_for(fake_llm, chat_router=router)
    me = await session(ANA)
    thread = await new_thread(client, me)
    router.script(decision("niveles_de_logro"))
    fake_llm.script(text_turn("Hay niveles en C."))

    await ask(client, me, thread, "¿Cómo vamos?")

    assert router.calls == []
    assert fake_llm.tools == [EVERY_TOOL]


async def test_the_model_router_drives_the_graph_and_fails_open_on_a_bad_answer(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    model = Fake(
        [
            FakeReply(
                {"routes": ["alumno"], "response_mode": "broad", "asks_suggestions": False},
                usage=Usage(input_tokens=1700, output_tokens=18),
            ),
            FakeReply({"routes": ["no_such_route"], "response_mode": "broad"}),
        ]
    )
    tracer = RecordingTracer()
    client = await chat_client_for(
        fake_llm, chat_tracer=tracer, chat_router=ModelRouter(model), chat_router_enabled=True
    )
    me = await session(ANA)
    thread = await new_thread(client, me)
    fake_llm.script(text_turn("Necesito el nombre completo."), text_turn("Tres secciones."))

    await ask(client, me, thread, "¿Cómo va Brenda?")
    await ask(client, me, thread, "¿Qué secciones hay?")

    assert fake_llm.tools == [mounted("alumno"), EVERY_TOOL]
    first, second = (q.routers[0]["result"] for q in tracer.questions)
    assert (first["model"], first["input_tokens"], first["output_tokens"]) == (
        "fake-model",
        1700,
        18,
    )
    assert second["fallback"] == "invalid"
    assert "Director: ¿Cómo va Brenda?" in model.calls[1].prompt
