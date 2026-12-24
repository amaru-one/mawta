"""The chart buttons under an answer that showed no block (sugerencias_visuales): which views the
data allows, and when the chat offers them. All of it is code: the model never decides it."""

import dataclasses
from typing import Any

import httpx
import pytest

from chat.eval import runner
from chat.eval.bank import Case
from chat.router import CLOSING_REPLY
from chat.tools import blocks
from chat.tools.blocks import eligible_chart_views, present_blocks, visual_suggestions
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
from tests.conftest import Databases, make_settings

SILENT = tool_turn(name="resumen_de_niveles", arguments='{"mostrar_bloque": false}')
ANSWER = text_turn("En el Bimestre III hay 18 niveles en C.")
QUESTION = "¿Cuántas C hay en el colegio?"

# --- which views a block allows ------------------------------------------------------------


def stacked(*groups: list[Any]) -> dict[str, Any]:
    return blocks.stacked_bars("Niveles", [(f"G{i}", g) for i, g in enumerate(groups)], "")


def bars(series: int, *groups: list[Any]) -> dict[str, Any]:
    return blocks.bars(
        "Alumnos",
        [{"clave": f"s{i}", "etiqueta": f"S{i}", "tono": "ok"} for i in range(series)],
        [{"etiqueta": f"G{i}", "valores": g} for i, g in enumerate(groups)],
        "",
    )


def lines(x: int, *series: list[Any]) -> dict[str, Any]:
    return blocks.trend_lines(
        "Evolución",
        [f"P{i}" for i in range(x)],
        [{"etiqueta": f"S{i}", "valores": s} for i, s in enumerate(series)],
        "",
    )


def delta(*groups: dict[str, Any]) -> dict[str, Any]:
    return blocks.delta_bars("Comparación", "B-I", "B-II", list(groups), {}, "")


@pytest.mark.parametrize(
    ("block", "views"),
    [
        # barras_apiladas: a donut only for one group split into parts.
        (stacked([1, 2, 3, 4]), ["dona", "barras_apiladas"]),
        (stacked([0, 0, 0, 4]), ["dona", "barras_apiladas"]),
        (stacked([1, 2, 3, 4], [4, 3, 2, 1]), ["barras_apiladas"]),
        (stacked([0, 0, 0, 0]), []),
        (stacked([0, 0, 0, 0], [0, 0, 0, 0]), []),
        (stacked([1, 2]), []),
        (stacked([5, -1, 2, 1]), []),
        (stacked([float("inf"), 1, 2, 1]), []),
        (stacked([float("nan"), 1, 2, 1]), ["dona", "barras_apiladas"]),
        (stacked(), []),
        ({**stacked([5]), "categorias": ["C"]}, []),
        # barras: a donut only for one group with two or more series.
        (bars(3, [2, 8, 46]), ["barras", "dona"]),
        (bars(1, [18]), ["barras"]),
        (bars(1, [18], [4]), ["barras"]),
        (bars(2, [2, 40], [4, 38]), ["barras"]),
        (bars(2, [5, -1]), ["barras"]),
        (bars(2, [0, 0]), []),
        (bars(2), []),
        # lineas: only from three contiguous points.
        (lines(3, [10, 20, 30]), ["lineas"]),
        (lines(4, [None, 20, 30, 40]), ["lineas"]),
        (lines(3, [None, None, 5], [1, 2, 3]), ["lineas"]),
        (lines(2, [10, 20]), ["barras"]),
        (lines(1, [10]), ["barras"]),
        (lines(3, [10, None, 30]), ["barras"]),
        (lines(5, [10, 20, None, 40, 50]), ["barras"]),
        (lines(3, [10, float("nan"), 30]), ["barras"]),
        (lines(2, [10, 20, 30]), ["barras"]),
        (lines(3, [None, None, None]), []),
        (lines(3), []),
        # barras_variacion: only with the counts of each period.
        (
            delta({"niveles_inicial": [1, 2, 3, 4], "niveles_final": [2, 2, 3, 3]}),
            ["barras_apiladas"],
        ),
        (delta({"niveles_inicial": None, "niveles_final": [0, 0, 0, 3]}), ["barras_apiladas"]),
        (delta({"niveles_inicial": [0, 0, 0, 0], "niveles_final": None}), []),
        (delta({"c_inicial": 10.0, "c_final": 12.0, "var_c": 2.0}), []),
        # Never a chart.
        (blocks.table("T", ["Alumno", "C"], [["Ana", 3]], ""), []),
        (blocks.matrix("M", ["B-I"], [("Área", "C1", ["A"])], ""), []),
        ({"tipo": "enlace_bloque", "bloque_tipo": "barras"}, []),
        ({"tipo": "texto", "md": "Hola"}, []),
        # The inline limit.
        (stacked(*[[1, 2, 3, 4]] * 15), ["barras_apiladas"]),
        (stacked(*[[1, 2, 3, 4]] * 16), []),
        (bars(1, *[[3]] * 16), []),
        (delta(*[{"niveles_inicial": [1, 1, 1, 1]}] * 16), []),
    ],
)
def test_eligible_chart_views(block: dict[str, Any], views: list[str]):
    assert eligible_chart_views(block) == views


def test_the_latest_candidate_that_can_be_a_chart_is_suggested():
    table = blocks.table("T", ["Alumno"], [["Ana"]], "")
    old, recent = stacked([1, 1, 1, 1]), lines(3, [1, 2, 3])

    assert visual_suggestions([old, recent, table]) == {
        "tipo": "sugerencias_visuales",
        "opciones": [{"vista": "lineas", "etiqueta": "Ver en líneas"}],
        "bloque": recent,
    }
    suggested = visual_suggestions([recent, old])
    assert suggested is not None
    assert suggested["opciones"] == [
        {"vista": "dona", "etiqueta": "Ver en dona"},
        {"vista": "barras_apiladas", "etiqueta": "Ver en barras"},
    ]
    assert visual_suggestions([table]) is None
    assert visual_suggestions([]) is None


def test_present_blocks_puts_suggestions_after_the_data_and_before_the_errors():
    suggestion = visual_suggestions([stacked([1, 2, 3, 4])])
    assert suggestion is not None
    error = {"tipo": "error", "codigo": "x", "mensaje": "y"}
    text = {"tipo": "texto", "md": "Hola"}
    large = blocks.table("T", ["Alumno"], [["Ana"]] * 16, "")

    shown = present_blocks([error, suggestion, large, text], "msg-1")

    assert [b["tipo"] for b in shown] == [
        "texto",
        "enlace_bloque",
        "sugerencias_visuales",
        "error",
    ]
    assert shown[2] == suggestion


# --- when the chat offers them -------------------------------------------------------------


async def asked(
    client: httpx.AsyncClient, me: dict[str, str], question: str = QUESTION
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    """One question in a new thread: its events, the blocks saved with it, and the thread."""
    thread = (await client.post("/threads", headers=me)).json()["id"]
    events = await ask(client, me, thread, question)
    messages = (await client.get(f"/threads/{thread}/messages", headers=me)).json()
    return events, messages[-1]["blocks"], thread


def suggestions(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [i for i in items if i["tipo"] == "sugerencias_visuales"]


@pytest.mark.parametrize("verify", [False, True])
async def test_a_silent_chart_is_suggested_saved_and_has_no_view_of_its_own(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM, verify: bool
):
    client = await chat_client_for(fake_llm, chat_verifier_enabled=verify)
    me = await session(ANA)
    fake_llm.script(SILENT, ANSWER)

    events, saved, thread = await asked(client, me)

    assert [e["tipo"] for e in events if e["tipo"] not in ("estado", "texto")] == [
        "sugerencias_visuales",
        "fin",
    ]
    assert [b["tipo"] for b in saved] == ["texto", "sugerencias_visuales"]
    assert saved[0]["md"] == "En el Bimestre III hay 18 niveles en C."
    assert saved[1]["opciones"] == [{"vista": "barras_apiladas", "etiqueta": "Ver en barras"}]
    assert saved[1]["bloque"]["tipo"] == "barras_apiladas"
    event = suggestions(events)[0]
    assert (event["opciones"], event["bloque"]) == (saved[1]["opciones"], saved[1]["bloque"])
    detail = await client.get(
        f"/threads/{thread}/messages/{events[-1]['message_id']}/blocks/1", headers=me
    )
    assert detail.status_code == 404


@pytest.mark.parametrize("verify", [False, True])
@pytest.mark.parametrize(
    ("question", "turns"),
    [
        pytest.param(
            QUESTION,
            [tool_turn(name="resumen_de_niveles", arguments='{"mostrar_bloque": true}'), ANSWER],
            id="shown",
        ),
        pytest.param("Muéstrame un gráfico de niveles", [SILENT, ANSWER], id="rescued"),
        pytest.param(QUESTION, [tool_turn(), text_turn("Hay 3 secciones.")], id="only-a-table"),
        pytest.param(QUESTION, [text_turn("Hola.")], id="no-tool"),
        pytest.param(
            QUESTION,
            [SILENT, tool_turn("call_2", '{"grado": "9no"}', "resumen_de_niveles"), ANSWER],
            id="clarification-in-the-last-round",
        ),
        pytest.param(
            QUESTION, [SILENT, tool_turn("call_2", name="fuera_de_alcance")], id="out-of-scope"
        ),
        pytest.param(QUESTION, [SILENT, text_turn("")], id="empty"),
        pytest.param(
            QUESTION, [SILENT, dataclasses.replace(ANSWER, stop_reason="length")], id="cut"
        ),
        pytest.param(
            QUESTION,
            [SILENT, dataclasses.replace(ANSWER, stop_reason="content_filter")],
            id="refused",
        ),
        pytest.param(QUESTION, [SILENT, RuntimeError("model down")], id="model-failure"),
    ],
)
async def test_nothing_is_suggested(
    chat_client_for: Any,
    session: Session,
    fake_llm: FakeLLM,
    verify: bool,
    question: str,
    turns: list[Any],
):
    client = await chat_client_for(fake_llm, chat_verifier_enabled=verify)
    fake_llm.script(*turns)

    events, saved, _ = await asked(client, await session(ANA), question)

    assert fake_llm.turns == []
    assert suggestions(events) == [] and suggestions(saved) == []


async def test_nothing_is_suggested_at_the_limit_of_model_calls(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    client = await chat_client_for(fake_llm, chat_max_model_calls=1)
    fake_llm.script(SILENT)

    events, saved, _ = await asked(client, await session(ANA))

    assert "No pude terminar de responder" in saved[0]["md"]
    assert suggestions(events) == []


async def test_nothing_is_suggested_when_the_last_round_has_no_data(
    chat_client_for: Any,
    session: Session,
    fake_llm: FakeLLM,
    monkeypatch: pytest.MonkeyPatch,
):
    import chat.graph
    from chat.tools import ToolOutcome

    outcomes = [
        ToolOutcome({"totales": 1}, candidate_blocks=[stacked([1, 2, 3, 4])]),
        ToolOutcome({"sin_datos": "No hay niveles."}),
    ]

    async def scripted(*_args: Any) -> ToolOutcome:
        return outcomes.pop(0)

    monkeypatch.setattr(chat.graph, "run_tool", scripted)
    client = await chat_client_for(fake_llm)
    fake_llm.script(SILENT, SILENT, text_turn("No hay niveles registrados."))

    events, _, _ = await asked(client, await session(ANA))

    assert outcomes == [] and suggestions(events) == []


async def test_a_clarification_the_model_settled_does_not_block_the_suggestion(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    client = await chat_client_for(fake_llm)
    fake_llm.script(
        tool_turn(name="resumen_de_niveles", arguments='{"grado": "9no"}'), SILENT, ANSWER
    )

    events, _, _ = await asked(client, await session(ANA))

    assert "necesita_aclaracion" in fake_llm.calls[1][-1]["content"]
    assert len(suggestions(events)) == 1


async def test_a_closing_after_a_suggestion_suggests_nothing(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM
):
    router = FakeRouter()
    router.script(decision("niveles_de_logro"))
    client = await chat_client_for(fake_llm, chat_router=router, chat_router_enabled=True)
    me = await session(ANA)
    fake_llm.script(SILENT, ANSWER)
    first, _, thread = await asked(client, me)

    events = await ask(client, me, thread, "no, gracias")

    assert len(suggestions(first)) == 1
    assert "".join(e["delta"] for e in events if e["tipo"] == "texto") == CLOSING_REPLY
    assert suggestions(events) == []


async def test_a_suggestion_is_no_block_for_the_verifier(
    chat_client_for: Any, session: Session, fake_llm: FakeLLM, monkeypatch: pytest.MonkeyPatch
):
    """With a chart to suggest but none shown, a promised chart is still a broken rule. The rescue
    is off here, as it would show the chart the text promises."""
    import chat.graph

    monkeypatch.setattr(chat.graph, "_select_rescued_block", lambda *_: None)
    tracer = RecordingTracer()
    client = await chat_client_for(fake_llm, chat_tracer=tracer, chat_verifier_enabled=True)
    fake_llm.script(SILENT, text_turn("Hay 18 C. El gráfico aparece abajo."), ANSWER)

    events, saved, _ = await asked(client, await session(ANA))

    first = tracer.questions[0].verifications[0]
    assert [v["rule"] for v in first["violations"]] == ["promesa_de_bloque"]
    assert saved[0]["md"] == "En el Bimestre III hay 18 niveles en C."
    # Offered once, after the repair.
    assert len(suggestions(events)) == 1


async def test_the_evaluation_does_not_count_a_suggestion_as_a_block(
    databases: Databases, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
):
    import chat.graph

    offered: list[dict[str, Any]] = []
    real = chat.graph.visual_suggestions

    def spy(candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
        suggestion = real(candidates)
        if suggestion is not None:
            offered.append(suggestion)
        return suggestion

    monkeypatch.setattr(chat.graph, "visual_suggestions", spy)
    fake = FakeLLM()
    fake.script(SILENT, ANSWER)

    runs = await runner.run_bank(
        make_settings(databases, tmp_path),
        [Case("test-c", QUESTION, "base", tools=("resumen_de_niveles",), period=False)],
        repeat=1,
        langfuse=False,
        llm=fake,
        log_line=lambda _line: None,
    )

    assert len(offered) == 1
    assert runs[0].answer.blocks == [] and runs[0].answer.error is None
    assert runs[0].answer.text == "En el Bimestre III hay 18 niveles en C."
