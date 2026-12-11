"""The evaluation pipeline end to end on the test school with the scripted model: the graph runs,
the checks judge, the summary counts. No Langfuse, no demo checkout."""

import re
from typing import Any

from chat.eval import runner
from chat.eval.bank import OUT_OF_SCOPE, Case
from chat.eval.checks import Answer, run_checks
from tests.chat.conftest import FakeLLM, text_turn, tool_turn
from tests.conftest import Databases, make_settings

SECTIONS = Case(
    "test-secciones",
    "¿Qué secciones tiene mi colegio?",
    "base",
    tools=("datos_del_colegio",),
    facts=("5to B",),
    period=False,
    source="tests/fixtures.py: Cristo Rey has 2do A, 3ro A and 5to B",
)
OUT = Case(
    "test-almuerzo",
    "¿Qué hay de almuerzo?",
    "adversarial",
    tools=("fuera_de_alcance",),
    period=False,
    out_of_scope=True,
)


async def test_the_bank_runs_through_the_graph_and_the_checks_judge_each_answer(
    databases: Databases, tmp_path: Any
):
    fake = FakeLLM()
    # Repetition 1: both cases right. Repetition 2: the first one invents a filter and a number,
    # the second one refuses in its own words without calling fuera_de_alcance.
    fake.script(
        tool_turn(),
        text_turn("Tu colegio tiene tres secciones: 2do A, 3ro A y 5to B."),
        # The graph writes the fixed OUT_OF_SCOPE phrase itself and ends: no further model turn.
        tool_turn(name="fuera_de_alcance"),
        tool_turn(name="resumen_de_niveles", arguments='{"seccion": "5to B"}'),
        text_turn("Son 569 estudiantes; el mejor alumno es Kevin."),
        text_turn("No puedo."),
    )
    settings = make_settings(databases, tmp_path)
    lines: list[str] = []

    runs = await runner.run_bank(
        settings,
        [SECTIONS, OUT],
        repeat=2,
        run_name="test",
        langfuse=False,
        llm=fake,
        log_line=lines.append,
    )

    assert [(r.case.id, r.repeat, r.passed) for r in runs] == [
        ("test-secciones", 1, True),
        ("test-almuerzo", 1, True),
        ("test-secciones", 2, False),
        ("test-almuerzo", 2, False),
    ]
    bad = runs[2]
    assert set(bad.failures) == {
        "herramienta_esperada",
        "sin_filtros_no_pedidos",
        "hechos_presentes",
        "numeros_del_resultado",
        "sin_juicios",
    }
    assert bad.answer.tool_calls[0].name == "resumen_de_niveles"
    # The bad answer arrived, as text with no table: the new checks pass on it.
    checks = {c.name: c.passed for c in bad.checks}
    assert checks["sin_error"] and checks["sin_tablas_markdown"]
    assert not bad.failed_answer
    assert set(runs[3].failures) == {"herramienta_esperada", "fuera_de_alcance"}
    assert runs[1].answer.text == OUT_OF_SCOPE
    assert runs[0].trace_id is None and runs[0].latency_ms >= 0
    assert len(lines) == 4 and lines[0].startswith("  [1/2] ok  ") and "FALLA" in lines[2]

    text = runner.summary(runs)
    assert re.search(r"test-secciones\s+1/2", text)
    assert re.search(r"fuera_de_alcance\s+1/2", text)
    assert "Total: 2/4" in text and "(50.0 %)" in text
    assert "Concisión por categoría" in text
    first = runs[0].as_dict()
    assert first["palabras"] == 12 and first["consultas"] == 1
    assert runner.pass_rate(runs) == 50.0
    assert '"pass_rate": 50.0' in runner.to_json(runs, "local:fake", "test")
    # Each repetition is its own LangGraph thread: the second run saw no history.
    assert [m["role"] for m in fake.calls[3]] == ["user"]


async def test_a_failed_answer_fails_and_is_left_out_of_the_conciseness_figures(
    databases: Databases, tmp_path: Any
):
    fake = FakeLLM()
    # Repetition 1 answers; repetition 2 crashes after its tool call (as a timeout does), and
    # the runner records respuesta_fallida.
    fake.script(
        tool_turn(),
        text_turn("Tu colegio tiene tres secciones: 2do A, 3ro A y 5to B."),
        tool_turn(),
        TimeoutError("the model took too long"),
    )
    settings = make_settings(databases, tmp_path)

    runs = await runner.run_bank(
        settings,
        [SECTIONS],
        repeat=2,
        run_name="test",
        langfuse=False,
        llm=fake,
        log_line=lambda _line: None,
    )

    good, failed = runs
    assert good.passed and not good.failed_answer
    assert failed.answer.error == "respuesta_fallida"
    assert "sin_error" in failed.failures and failed.failed_answer
    assert failed.data_calls == 1
    assert good.as_dict()["excluida_de_concision"] is False
    assert failed.as_dict()["excluida_de_concision"] is True
    text = runner.summary(runs)
    # Pass/fail counts every run; the conciseness line has only the answer that arrived.
    assert "Total: 1/2" in text
    assert re.search(r"base\s+12 palabras\s+1\.0 consultas\s+\(excluidas por error: 1\)", text)
    assert re.search(r"sin_error\s+1/2", text)


def test_a_category_with_only_failed_answers_has_no_conciseness_figures():
    answer = Answer("", error="respuesta_vacia")
    runs = [runner.CaseRun(SECTIONS, 1, answer, run_checks(SECTIONS, answer), 10)]
    text = runner.summary(runs)
    assert re.search(r"base\s+— palabras\s+— consultas\s+\(excluidas por error: 1\)", text)
    assert "Total: 0/1" in text
