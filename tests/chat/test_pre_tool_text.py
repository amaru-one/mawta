"""Text a model writes in the same turn as a tool call never reaches the director, the saved answer
or the next model turn: it is written before any data, and some models fill it with invented
figures (then apologise for them after the tool result). A turn's text is held until the turn
ends, and released only when the turn calls no tool."""

from typing import Any

import httpx

from chat.graph import EMPTY_ANSWER, hold_turn_text
from chat.llm import ModelTurn
from chat.tools.scope import OUT_OF_SCOPE
from tests.chat.conftest import ANA, FakeLLM, Session, text_turn, tool_turn
from tests.chat.test_ask import ask
from tests.chat.test_question_bank import bank_row
from tests.conftest import Admin

INVENTED = "El colegio tiene 900 alumnos con AD en el Trimestre II. Déjame confirmarlo."
ANSWER = "Tu colegio tiene tres secciones: 2do A, 3ro A y 5to B."


def text_and_tool_turn(text: str, name: str = "datos_del_colegio") -> ModelTurn:
    """A turn that writes text and also calls a tool: FakeLLM streams the text first, as a model
    would."""
    turn = tool_turn(name=name)
    return ModelTurn(
        message={**turn.message, "content": text},
        stop_reason=turn.stop_reason,
        model=turn.model,
        input_tokens=turn.input_tokens,
        output_tokens=turn.output_tokens,
    )


def streamed(events: list[dict[str, Any]]) -> str:
    return "".join(e["delta"] for e in events if e["tipo"] == "texto")


def test_a_turn_with_tool_calls_drops_its_text_and_emits_nothing():
    shown: list[str] = []
    turn = hold_turn_text(text_and_tool_turn(INVENTED), INVENTED, shown.append)
    assert shown == []
    assert turn.message["content"] is None
    assert turn.message["tool_calls"][0]["function"]["name"] == "datos_del_colegio"


def test_a_turn_without_tool_calls_releases_its_text_whole():
    shown: list[str] = []
    turn = hold_turn_text(text_turn(ANSWER), ANSWER, shown.append)
    assert shown == [ANSWER]
    assert turn.message["content"] == ANSWER


def test_an_empty_turn_emits_nothing():
    shown: list[str] = []
    hold_turn_text(text_turn("  \n"), "  \n", shown.append)
    assert shown == []


async def test_text_next_to_a_tool_call_never_reaches_the_director_nor_the_model(
    client: httpx.AsyncClient, session: Session, fake_llm: FakeLLM, admin: Admin
):
    me = await session(ANA)
    thread = (await client.post("/threads", headers=me)).json()
    fake_llm.script(text_and_tool_turn(INVENTED), text_turn(ANSWER))

    events = await ask(client, me, thread["id"], "¿Qué secciones tiene mi colegio?")

    assert streamed(events) == ANSWER
    assert not any("900" in str(e) for e in events)
    assert events[-1]["tipo"] == "fin"
    # The second model call reads the call without its text, then the tool's result.
    after_tools = fake_llm.calls[1]
    assert [m["role"] for m in after_tools] == ["user", "assistant", "tool"]
    assert after_tools[1]["content"] is None
    assert after_tools[1]["tool_calls"][0]["function"]["name"] == "datos_del_colegio"

    messages = (await client.get(f"/threads/{thread['id']}/messages", headers=me)).json()
    assert [b for b in messages[1]["blocks"] if b["tipo"] == "texto"] == [
        {"tipo": "texto", "md": ANSWER}
    ]
    assert await bank_row(admin, thread["id"], "¿Qué secciones tiene mi colegio?") == {
        "status": "respondida",
        "tool_name": "datos_del_colegio",
    }


async def test_the_next_question_replays_the_tool_turn_without_its_text(
    client: httpx.AsyncClient, session: Session, fake_llm: FakeLLM
):
    me = await session(ANA)
    thread = (await client.post("/threads", headers=me)).json()
    fake_llm.script(
        text_and_tool_turn(INVENTED), text_turn(ANSWER), text_turn("Es de turno mañana.")
    )

    await ask(client, me, thread["id"], "¿Qué secciones hay?")
    await ask(client, me, thread["id"], "¿De qué turno es?")

    sent = fake_llm.calls[-1]
    assert [m["role"] for m in sent] == ["user", "assistant", "tool", "assistant", "user"]
    assert sent[1]["content"] is None and sent[1]["tool_calls"]
    assert sent[3]["content"] == ANSWER
    assert not any("900" in str(m.get("content")) for m in sent)


async def test_a_text_only_answer_is_streamed_once_and_saved(
    client: httpx.AsyncClient, session: Session, fake_llm: FakeLLM
):
    me = await session(ANA)
    thread = (await client.post("/threads", headers=me)).json()
    fake_llm.script(text_turn(ANSWER))

    events = await ask(client, me, thread["id"], "¿Qué secciones hay?")

    assert [e["delta"] for e in events if e["tipo"] == "texto"] == [ANSWER]
    messages = (await client.get(f"/threads/{thread['id']}/messages", headers=me)).json()
    assert messages[1]["blocks"] == [{"tipo": "texto", "md": ANSWER}]


async def test_an_empty_answer_after_a_tool_turn_with_text_saves_none_of_that_text(
    client: httpx.AsyncClient, session: Session, fake_llm: FakeLLM
):
    me = await session(ANA)
    thread = (await client.post("/threads", headers=me)).json()
    fake_llm.script(text_and_tool_turn(INVENTED), text_turn(""))

    events = await ask(client, me, thread["id"], "¿Qué secciones hay?")

    assert streamed(events) == ""
    assert [e["tipo"] for e in events][-2:] == ["error", "fin"]
    messages = (await client.get(f"/threads/{thread['id']}/messages", headers=me)).json()
    assert messages[1]["blocks"] == [
        {"tipo": "error", "codigo": "respuesta_vacia", "mensaje": EMPTY_ANSWER}
    ]


async def test_a_written_scope_call_still_gets_the_fixed_phrase(
    client: httpx.AsyncClient, session: Session, fake_llm: FakeLLM, admin: Admin
):
    me = await session(ANA)
    thread = (await client.post("/threads", headers=me)).json()
    fake_llm.script(text_turn("`fuera_de_alcance`"))

    events = await ask(client, me, thread["id"], "¿Qué hay de almuerzo?")

    assert streamed(events) == OUT_OF_SCOPE
    assert await bank_row(admin, thread["id"], "¿Qué hay de almuerzo?") == {
        "status": "fuera_de_alcance",
        "tool_name": None,
    }
