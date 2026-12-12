"""The evaluation pipeline end to end on the test school with the scripted model: the graph runs,
the checks judge, the summary counts. No Langfuse, no demo checkout."""

import re
from typing import Any

from chat.eval import runner
from chat.eval.bank import OUT_OF_SCOPE, PRECISE_WORDS, Case
from chat.eval.checks import Answer, run_checks
from tests.chat.conftest import FakeLLM, FakeRouter, decision, text_turn, tool_turn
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
    assert first["verifier"] is None and "Verificador:" not in text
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


PRECISE = Case(
    "test-periodo",
    "¿En qué periodo estamos?",
    "base",
    tools=("datos_del_colegio",),
    period=False,
    max_words=PRECISE_WORDS,
)


async def test_with_the_router_each_run_records_its_route_and_the_summary_its_figures(
    databases: Databases, tmp_path: Any
):
    fake = FakeLLM()
    router = FakeRouter()
    router.script(
        # Right tools, right mode.
        decision("niveles_de_logro", mode="precise", input_tokens=1000, output_tokens=20),
        # The shortcut, on an out-of-scope case.
        decision("out_of_scope", mode="precise", input_tokens=1100, output_tokens=10),
        # A failed router: every tool.
        RuntimeError("down"),
    )
    fake.script(
        tool_turn(),
        text_turn("Estamos en el Trimestre II."),
        tool_turn(),
        text_turn("Estamos en el Trimestre II."),
    )
    settings = make_settings(databases, tmp_path, chat_router_enabled=True)

    runs = await runner.run_bank(
        settings,
        [PRECISE, OUT, PRECISE],
        repeat=1,
        run_name="test",
        langfuse=False,
        llm=fake,
        router=router,
        log_line=lambda _line: None,
    )

    routed, short, failed = (r.as_dict() for r in runs)
    assert routed["router"]["routes"] == ["niveles_de_logro"]
    assert routed["router"]["hit"] is True and routed["router"]["mode_expected"] == "precise"
    assert routed["router"]["false_out_of_scope"] is False
    assert routed["router"]["suggestions_expected"] is False
    # Two agent calls and the router's: 100 + 150 + 1000 input tokens.
    assert (routed["llamadas_modelo"], routed["tokens_entrada"], routed["tokens_salida"]) == (
        3,
        1250,
        50,
    )
    assert short["passed"] and short["answer"] == OUT_OF_SCOPE
    assert short["router"]["short_circuit"] is True and short["router"]["hit"] is True
    assert (short["llamadas_modelo"], short["tokens_entrada"]) == (1, 1100)
    assert failed["router"]["fallback"] == "error:RuntimeError"
    assert failed["router"]["tools"] is None and failed["router"]["hit"] is True
    # A failed router returned no usage: only the agent's two calls count, the same as the
    # tokens production saves in chat.messages.
    assert failed["llamadas_modelo"] == 2

    text = runner.summary(runs)
    assert re.search(r"Latencia: p50 \d+ ms, p90 \d+ ms, máx \d+ ms", text)
    # Calls per answer 3, 1 and 2 (the failed router counts none): median 2.
    assert "Por respuesta (mediana): 1100 tokens de entrada, 2 llamadas al modelo" in text
    assert "Router:" in text
    assert re.search(r"aciertos \(herramientas esperadas montadas\)\s+3/3 \(100\.0 %\)", text)
    assert re.search(r"fallbacks\s+1/3 \(33\.3 %\)\s+\(error:RuntimeError×1\)", text)
    assert re.search(r"fuera de alcance: atajos correctos\s+1/1; falsos out_of_scope 0", text)
    assert re.search(r"modo de respuesta\s+1/2 \(50\.0 %\)", text)
    assert re.search(r"latencia del router\s+p50 \d+ ms, p90 \d+ ms", text)


async def test_without_the_router_there_are_no_router_figures(databases: Databases, tmp_path: Any):
    fake = FakeLLM()
    fake.script(tool_turn(), text_turn("Estamos en el Trimestre II."))
    runs = await runner.run_bank(
        make_settings(databases, tmp_path),
        [PRECISE],
        repeat=1,
        run_name="test",
        langfuse=False,
        llm=fake,
        router=FakeRouter(),
        log_line=lambda _line: None,
    )
    assert runs[0].as_dict()["router"] is None
    assert "Router:" not in runner.summary(runs)


async def test_with_the_verifier_each_run_records_its_verdict_and_the_summary_its_figures(
    databases: Databases, tmp_path: Any
):
    fake = FakeLLM()
    fixed = "Tu colegio tiene tres secciones: 2do A, 3ro A y 5to B."
    fake.script(
        # Repetition 1: a clean answer passes.
        tool_turn(),
        text_turn(fixed),
        tool_turn(name="fuera_de_alcance"),
        # Repetition 2: an invented number, repaired.
        tool_turn(),
        text_turn("Tu colegio tiene 4817 alumnos en tres secciones: 2do A, 3ro A y 5to B."),
        text_turn(fixed),
        tool_turn(name="fuera_de_alcance"),
        # Repetition 3: a number and a table, and a repair that still invents one.
        tool_turn(),
        text_turn("Son 4817 alumnos.\n\n| Sección |\n|---|\n| 5to B |"),
        text_turn("Son 5123 alumnos en 5to B."),
        tool_turn(name="fuera_de_alcance"),
    )

    runs = await runner.run_bank(
        make_settings(databases, tmp_path),
        [SECTIONS, OUT],
        repeat=3,
        run_name="test",
        langfuse=False,
        llm=fake,
        verify=True,
        log_line=lambda _line: None,
    )

    clean, out, repaired, _, unresolved, _ = (r.as_dict() for r in runs)
    assert clean["verifier"] == {
        "outcome": "passed",
        "attempts": 0,
        "violations": [],
        "final_violations": [],
        "reason": None,
    }
    assert out["verifier"] is None, "the out-of-scope answer never reaches the verifier"
    assert repaired["verifier"] == {
        "outcome": "repaired",
        "attempts": 1,
        "violations": [{"rule": "numeros", "items": ["4817"]}],
        "final_violations": [],
        "reason": None,
    }
    assert repaired["passed"] and repaired["answer"] == fixed
    assert repaired["llamadas_modelo"] == 3, "the repair is one more call"
    assert unresolved["verifier"]["outcome"] == "unresolved"
    assert unresolved["verifier"]["reason"] == "sigue_fallando"
    assert [v["rule"] for v in unresolved["verifier"]["violations"]] == ["numeros", "tabla"]
    assert unresolved["verifier"]["final_violations"] == [{"rule": "numeros", "items": ["5123"]}]
    assert "numeros_del_resultado" in unresolved["failures"]

    text = runner.summary(runs)
    assert "Verificador:" in text
    assert re.search(r"respuestas verificadas\s+3\n", text)
    assert re.search(r"pasan sin reparar\s+1/3 \(33\.3 %\)", text)
    assert re.search(r"reparadas \(una llamada más\)\s+2/3 \(66\.7 %\)", text)
    assert re.search(r"resueltas\s+1/2", text)
    assert re.search(
        r"no resueltas \(se emiten igual\)\s+1/3 \(33\.3 %\)\s+\(sigue_fallando×1\)", text
    )
    assert re.search(r"sin presupuesto para reparar\s+0", text)
    assert re.search(r"violaciones \(primer borrador\)\s+numeros×2, tabla×1", text)


def test_percentiles_are_nearest_rank():
    values = [10, 20, 30, 40, 50, 60, 70, 80, 90, 100]
    assert runner.percentile(values, 50) == 50
    assert runner.percentile(values, 90) == 90
    assert runner.percentile([7], 90) == 7
    assert runner.percentile([], 50) == 0
