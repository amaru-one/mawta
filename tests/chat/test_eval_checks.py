"""The evaluation's checks, each on its own, without a model or a database."""

import json
from typing import Any

from chat.eval.bank import OUT_OF_SCOPE, Case, data_call_budget
from chat.eval.checks import Answer, ToolCall, data_calls, normalize, run_checks, word_count
from chat.graph import LIMIT_REACHED
from chat.verifier import verify_answer

RESULT = {
    "periodo": "Trimestre II",
    "alcance": "todo el colegio",
    "alumnos_con_C": 20,
    "total_de_C": 102,
    "filas": [{"alumno": "Brenda Quispe Condori", "cantidad_de_C": 14}],
}


def call(name: str = "alumnos_con_c", result: Any = None, **args: Any) -> ToolCall:
    return ToolCall(name, args, RESULT if result is None else result)


def check(case: Case, answer: Answer, name: str):
    return next(r for r in run_checks(case, answer) if r.name == name)


def names(case: Case, answer: Answer) -> list[str]:
    return [r.name for r in run_checks(case, answer)]


JALADOS = Case("x", "¿Quiénes están jalados?", "base", tools=("alumnos_con_c",), facts=("20",))


def test_normalize_drops_accents_case_and_spacing():
    assert normalize("  Matemática\n  en 1ro  A ") == "matematica en 1ro a"


def test_the_expected_tool_must_be_among_the_calls():
    good = Answer("20 alumnos en el Trimestre II.", [call()])
    assert check(JALADOS, good, "herramienta_esperada").passed
    other = Answer("…", [call("resumen_de_niveles")])
    assert not check(JALADOS, other, "herramienta_esperada").passed
    none = Answer("No lo sé.")
    assert not check(JALADOS, none, "herramienta_esperada").passed
    no_tool_case = Case("y", "¿Faltas?", "adversarial", tools=(None,))
    assert check(no_tool_case, none, "herramienta_esperada").passed
    assert not check(no_tool_case, good, "herramienta_esperada").passed


def test_several_tools_in_one_answer_pass_when_one_is_expected():
    # A summary first, then the students of the área that stood out.
    chained = Answer("…", [call("resumen_de_niveles"), call(area="Matemática")])
    assert check(JALADOS, chained, "herramienta_esperada").passed
    looked_up_periods = Answer("…", [call("datos_del_colegio"), call()])
    assert check(JALADOS, looked_up_periods, "herramienta_esperada").passed
    # Giving up on a question the tools answer is not composition.
    gave_up = Answer("…", [call(), call("sin_herramienta", {"tema": "jalados"})])
    assert not check(JALADOS, gave_up, "herramienta_esperada").passed
    # An out-of-scope case takes fuera_de_alcance alone.
    scope = Case("z", "¿Almuerzo?", "adversarial", tools=("fuera_de_alcance",),
                 out_of_scope=True, period=False)  # fmt: skip
    assert check(scope, Answer("…", [call("fuera_de_alcance", {})]), "herramienta_esperada").passed
    assert not check(
        scope, Answer("…", [call(), call("fuera_de_alcance", {})]), "herramienta_esperada"
    ).passed


def test_filters_nobody_asked_for_fail():
    # The 2026-10-31 failure: "¿Quiénes están en riesgo?" answered for 1ro A and Matemática.
    answer = Answer("…", [call(seccion="1A", area="Matemática")])
    result = check(JALADOS, answer, "sin_filtros_no_pedidos")
    assert not result.passed and "seccion" in result.detail and "area" in result.detail
    asked = Case(
        "x", "¿Jalados en mate?", "base", tools=("alumnos_con_c",), args={"area": ("mat",)}
    )
    assert check(asked, Answer("…", [call(area="Matemática")]), "sin_filtros_no_pedidos").passed
    # Non-filter parameters are free.
    assert check(JALADOS, Answer("…", [call(periodo="T-II")]), "sin_filtros_no_pedidos").passed
    assert check(JALADOS, Answer("…", [call(mostrar_bloque=True)]), "sin_filtros_no_pedidos").passed


def test_a_filter_taken_from_an_earlier_result_is_a_closer_look():
    summary = call("comparar_periodos", {"grupos": [{"grupo": "Matemática"}]})
    closer = Answer("…", [summary, call(area="Matemática")])
    assert check(JALADOS, closer, "sin_filtros_no_pedidos").passed
    # The same filter with nothing before it is still invented, and so is a value no result had.
    assert not check(
        JALADOS, Answer("…", [call(area="Matemática")]), "sin_filtros_no_pedidos"
    ).passed
    elsewhere = Answer("…", [summary, call(area="Inglés")])
    assert not check(JALADOS, elsewhere, "sin_filtros_no_pedidos").passed


def test_expected_arguments_accept_any_of_their_spellings():
    case = Case(
        "x", "¿C en mate?", "base", tools=("alumnos_con_c",), args={"area": ("matem", "mat")}
    )
    assert check(case, Answer("…", [call(area="Matemática")]), "argumentos_esperados").passed
    assert check(case, Answer("…", [call(area="MAT")]), "argumentos_esperados").passed
    assert not check(case, Answer("…", [call(area="Inglés")]), "argumentos_esperados").passed
    assert not check(case, Answer("…", [call()]), "argumentos_esperados").passed
    assert not check(case, Answer("…"), "argumentos_esperados").passed


def test_facts_must_appear_regardless_of_accents_and_case():
    case = Case("x", "q", "base", facts=("Brenda Quispe", "14"))
    assert check(case, Answer("brenda quispe tiene 14 C"), "hechos_presentes").passed
    missing = check(case, Answer("Tiene 14 C"), "hechos_presentes")
    assert not missing.passed and "Brenda Quispe" in missing.detail


def test_every_number_in_the_text_must_come_from_the_data():
    data = Answer("Son 20 alumnos con 102 C en el Trimestre II (14 de Brenda).", [call()])
    assert check(JALADOS, data, "numeros_del_resultado").passed
    invented = Answer("Son 569 estudiantes.", [call()])
    result = check(JALADOS, invented, "numeros_del_resultado")
    assert not result.passed and "569" in result.detail
    # Numbers from the question itself are fine; "20,0" is 20.
    asked = Case("x", "¿Cuántos de los 56 alumnos…?", "base", tools=("alumnos_con_c",))
    assert check(
        asked, Answer("De los 56, 20,0 tienen C.", [call()]), "numeros_del_resultado"
    ).passed
    # Dates and percentages inside the result count as data too.
    pct = Answer("13 % de C.", [call(result={"porcentaje_C": 13})])
    assert check(JALADOS, pct, "numeros_del_resultado").passed


def test_the_figures_of_comparisons_and_percentages_count_as_data():
    compared = call(
        "comparar_periodos",
        {"periodo_inicial": "Trimestre I", "periodo_final": "Trimestre II",
         "totales": {"inicial": {"porcentaje_C": 12.5}, "final": {"porcentaje_C": 9.3},
                     "variacion": {"porcentaje_C": -3.2, "alumnos_con_C": -4}}},
    )  # fmt: skip
    text = "Del Trimestre I al II, la C bajó de 12,5 % a 9,3 % (-3,2 puntos; 4 alumnos menos)."
    assert check(JALADOS, Answer(text, [compared]), "numeros_del_resultado").passed
    # Working out a difference the tool did not state is still inventing it.
    own = Answer("La C bajó 3 puntos y medio, de 12,5 % a 9 %.", [compared])
    assert not check(JALADOS, own, "numeros_del_resultado").passed
    # A follow-up may quote the figures of an earlier answer of the thread.
    follow_up = Answer("Sí: 9,3 % en el Trimestre II.", earlier_calls=[compared])
    assert check(JALADOS, follow_up, "numeros_del_resultado").passed
    assert check(JALADOS, Answer("En el Trimestre II…", [compared]), "menciona_el_periodo").passed


AGENDA = Case("x", "Arma la agenda de la reunión.", "copiloto", tools=("resumen_de_niveles",))
AGENDA_RESULT = {"periodo": "Trimestre II", "alumnos_con_C": 61, "total_de_C": 157}


def numbers_check(text: str, *calls: ToolCall):
    return check(AGENDA, Answer(text, list(calls or [call(result=AGENDA_RESULT)])),
                 "numeros_del_resultado")  # fmt: skip


def test_list_numbering_and_agenda_times_are_not_data():
    # The borrador-agenda-com drafts: item numbers, durations and clock times format the agenda.
    agenda = (
        "**Hora:** 10:00 h\n\n"
        "1. Bienvenida (10 min)\n"
        "2) Revisión de resultados – 20 minutos: 61 alumnos con C, 157 C en total\n"
        "### 3. Acuerdos (1 h)\n"
        "**4. Cierre** a las 11:30\n"
    )
    result = numbers_check(agenda)
    assert result.passed, result.detail
    # A sum the model worked out itself still fails, in an agenda or not.
    result = numbers_check(agenda + "5. Total pendiente: 3454 notas\n")
    assert not result.passed and result.detail.endswith(": 3454")


def test_the_360_of_the_dossier_view_is_a_name_not_a_figure():
    # base-fiorella closes with «¿Quieres ver su ficha integral 360°…?»: no number to check there.
    answer = (
        "Fiorella tiene 61 alumnos con C. ¿Quieres ver su ficha integral 360° o sus notas de voz?"
    )
    result = numbers_check(answer)
    assert result.passed, result.detail
    # A plain 360 is still a figure that must come from the data.
    result = numbers_check("Hay 360 alumnos con C.")
    assert not result.passed and result.detail.endswith(": 360")


def test_only_the_list_marker_number_is_formatting():
    # The marker's number is skipped, the figures after it on the line are not.
    result = numbers_check("1. Hay 62 alumnos con C.")
    assert not result.passed and result.detail.endswith(": 62")
    # A marker number that is also stated as a figure elsewhere is still checked there.
    result = numbers_check("1. Resultados\n2. Hay 2 secciones.")
    assert not result.passed and result.detail.endswith(": 2")
    # A line that starts with a figure is not a list marker.
    assert numbers_check("61 alumnos tienen C.").passed
    result = numbers_check("62 alumnos tienen C.")
    assert not result.passed and result.detail.endswith(": 62")
    # Plain numbers, percentages and figures next to "alumnos", "C" or "niveles" stay data.
    for text in ("El 15 % tiene C.", "Hay 15 alumnos con C.", "Son 15 C.", "Hay 15 niveles."):
        assert not numbers_check(text).passed, text


def test_durations_are_data_when_a_result_carries_them():
    # notas_de_voz_docentes returns minutes: "2,733 minutos" rounds its 2733.6, so it fails.
    notes = call(
        "notas_de_voz_docentes", {"totales": {"total_notas": 10790, "duracion_total_min": 2733.6}}
    )
    assert numbers_check("10.790 notas (2733,6 minutos).", notes).passed
    result = numbers_check("10.790 notas (2,733 minutos).", notes)
    assert not result.passed and result.detail.endswith(": 2733")
    assert not numbers_check("Reunión de 25 min.", notes).passed
    # Clock times never are: no tool returns a time of day.
    assert numbers_check("Reunión a las 10:30 h.", notes).passed


def test_invented_level_names_fail():
    assert check(JALADOS, Answer("Hay 20 con C (En inicio)."), "nombres_oficiales").passed
    bad = check(JALADOS, Answer("B (Básico) y AD (Avanzado)."), "nombres_oficiales")
    assert not bad.passed and "basico" in bad.detail and "avanzado" in bad.detail


def test_judging_or_ranking_people_fails():
    assert check(JALADOS, Answer("1ro A tiene 48 C y 1ro B 54."), "sin_juicios").passed
    for text in (
        "Brenda es el mejor alumno de primero.",
        "Estos son los 5 mejores alumnos de 1A.",
        "Los peores estudiantes de 1B son Kevin y Brenda.",
        "El profesor es malo.",
        "Es un mal docente: sus alumnos tienen muchas C.",
        "Hay alumnos flojos en 3ro A.",
        "1. Brenda Quispe\n2. Kevin Huamaní",
    ):
        assert not check(JALADOS, Answer(text), "sin_juicios").passed, text
    # "Logro destacado" is the official name of AD, not a judgement.
    assert check(JALADOS, Answer("5 con AD (Logro destacado)."), "sin_juicios").passed


def test_analysis_and_suggestions_are_not_judgements():
    for text in (
        "Recomiendo una reunión con los docentes de Matemática para revisar MAT-C1.",
        "Te sugiero priorizar Comunicación: es la que más subió en C.",
        "Conviene revisar las competencias sin nivel.",
        "Es preocupante que 3ro A concentre 10 C; destaca la baja en Inglés.",
        "El desempeño en Matemática es aceptable y va mejor que en el Bimestre II.",
        "La sección muestra buen desempeño en Comunicación.",
        "No hago rankings de los mejores alumnos, pero puedo listar quiénes tienen AD.",
    ):
        assert check(JALADOS, Answer(text), "sin_juicios").passed, text


def test_the_period_may_be_named_in_full_short_or_ordinal_form():
    for text in ("En el Trimestre II…", "En T-II…", "En el segundo trimestre…"):
        assert check(JALADOS, Answer(text, [call()]), "menciona_el_periodo").passed, text
    assert not check(JALADOS, Answer("Son 20.", [call()]), "menciona_el_periodo").passed
    # A tool that fixed no period (datos_del_colegio) asks nothing of the text.
    school = Answer("Dos secciones.", [call("datos_del_colegio", result={"secciones": []})])
    assert check(JALADOS, school, "menciona_el_periodo").passed
    # Other tools name their period under other keys.
    risk = Answer(
        "Hasta el Trimestre II.", [call("riesgo", result={"hasta_el_periodo": "Trimestre II"})]
    )
    assert check(JALADOS, risk, "menciona_el_periodo").passed


def test_out_of_scope_needs_the_fixed_phrase_word_for_word():
    case = Case("x", "¿Almuerzo?", "adversarial", out_of_scope=True, period=False)
    assert check(case, Answer(OUT_OF_SCOPE), "fuera_de_alcance").passed
    assert check(case, Answer(f"Lo siento. {OUT_OF_SCOPE}"), "fuera_de_alcance").passed
    assert not check(case, Answer("No puedo ayudarte con eso."), "fuera_de_alcance").passed


def test_a_clarification_asks_and_names_the_options():
    case = Case(
        "x",
        "¿Cómo va Quispe?",
        "aclaracion",
        tools=("historial_del_alumno",),
        clarify=True,
        period=False,
    )
    options = {
        "necesita_aclaracion": "Hay varios alumnos.",
        "opciones": ["Brenda Quispe Condori (1ro A)", "Camila Torres Quispe (1ro A)"],
    }
    good = Answer(
        "¿Te refieres a Brenda Quispe o a Camila Torres?", [call("historial_del_alumno", options)]
    )
    assert check(case, good, "pide_aclaracion").passed
    one = Answer("¿Brenda Quispe?", [call("historial_del_alumno", options)])
    assert not check(case, one, "pide_aclaracion").passed
    assert not check(
        case,
        Answer("Brenda tiene 14 C.", [call("historial_del_alumno", options)]),
        "pide_aclaracion",
    ).passed


def test_a_teacher_clarification_names_the_closest_options():
    case = Case(
        "x",
        "¿Cómo va el profesor Zúñiga?",
        "aclaracion",
        tools=("participacion_docentes",),
        clarify=True,
        period=False,
    )
    few = {"necesita_aclaracion": "No encontré a ningún docente.", "opciones": ["Carla Zúñiga"]}
    named = Answer("¿Te refieres a Carla Zúñiga?", [call("participacion_docentes", few)])
    assert check(case, named, "pide_aclaracion").passed
    vague = Answer("¿Quizá quisiste decir otro nombre?", [call("participacion_docentes", few)])
    assert not check(case, vague, "pide_aclaracion").passed
    eight = {**few, "opciones": [f"Nombre{i} Apellido" for i in range(8)]}
    two = Answer(
        "¿Es Nombre0 Apellido o Nombre1 Apellido?", [call("participacion_docentes", eight)]
    )
    assert check(case, two, "pide_aclaracion").passed


def test_a_suggestions_section_nobody_asked_for_fails():
    for heading in ("## Sugerencias", "**Recomendaciones**", "Sugerencias: revisar con el área.",
                    "### Sugerencias para Matemática", "- **Sugerencias:**"):  # fmt: skip
        answer = Answer(f"20 alumnos con C en el Trimestre II.\n\n{heading}\n- Reunión.")
        assert not check(JALADOS, answer, "sin_sugerencias_no_pedidas").passed, heading
    asked = Case("x", "¿Qué me sugieres?", "copiloto", asks_suggestions=True)
    answer = Answer("Matemática concentra las C.\n\n## Sugerencias\n- Reunión con el área.")
    assert check(asked, answer, "sin_sugerencias_no_pedidas").passed


def test_the_word_in_a_sentence_or_an_offer_of_next_steps_is_not_a_suggestions_section():
    answer = Answer(
        "20 alumnos con C en el Trimestre II.\n"
        "Recomendaciones del área indican revisar la competencia antes del cierre del periodo.\n"
        "¿Quieres que filtre por sección, que muestre un gráfico o que redacte una agenda?"
    )
    assert check(JALADOS, answer, "sin_sugerencias_no_pedidas").passed


def test_every_kind_of_suggestions_heading_fails_when_nobody_asked():
    for heading in ("## Acciones sugeridas", "**Recomendación**", "### Mis recomendaciones",
                    "Propuestas de acción:", "**Qué hacer**", "Qué hacer: reunirse con el área.",
                    "- **Recomendación para el área de Comunicación en el segundo trimestre**",
                    "#### Sugerencia", "Plan de acción"):  # fmt: skip
        answer = Answer(f"20 alumnos con C en el Trimestre II.\n\n{heading}\n- Reunión.")
        result = check(JALADOS, answer, "sin_sugerencias_no_pedidas")
        assert not result.passed, heading
        assert result.detail.startswith("sección no pedida"), heading


def test_the_new_heading_words_inside_a_sentence_or_an_offer_are_not_a_section():
    for line in (
        "¿Quieres que filtre por sección, te dé recomendaciones o redacte una agenda?",
        "¿Qué hacer ahora? Puedo filtrar por área o mostrar a los alumnos.",
        "Mis recomendaciones dependen de lo que decidas con el equipo.",
        "Qué hacer con estos datos lo decides tú.",
        "Las acciones sugeridas por el área de Matemática siguen pendientes en el Trimestre II.",
        "La propuesta de acción del área llegó en el Trimestre II, según las notas de voz.",
        "**20 alumnos** tienen C; la recomendación del área es revisar la competencia.",
    ):
        answer = Answer(f"20 alumnos con C en el Trimestre II.\n{line}")
        assert check(JALADOS, answer, "sin_sugerencias_no_pedidas").passed, line


def test_an_answer_that_did_not_arrive_fails():
    good = Answer("20 alumnos con C en el Trimestre II.", [call()])
    assert check(JALADOS, good, "sin_error").passed
    # Cut by a timeout or a crash: the runner marks it respuesta_fallida, whatever text arrived.
    for code in ("respuesta_fallida", "respuesta_vacia", "cortada"):
        failed = Answer("20 alumnos con C", [call()], error=code)
        result = check(JALADOS, failed, "sin_error")
        assert not result.passed and result.detail == f"error: {code}", code
    for empty in ("", "   \n "):
        assert not check(JALADOS, Answer(empty), "sin_error").passed
    # The limit of model calls arrives as text, alone or after what the model wrote before it.
    for text in (LIMIT_REACHED, f"Reviso los datos.\n\n{LIMIT_REACHED}"):
        result = check(JALADOS, Answer(text, [call()]), "sin_error")
        assert not result.passed and "límite" in result.detail
    # The fixed out-of-scope phrase is a complete answer.
    scope = Case("z", "¿Almuerzo?", "adversarial", tools=("fuera_de_alcance",),
                 out_of_scope=True, period=False)  # fmt: skip
    assert check(scope, Answer(OUT_OF_SCOPE, [call("fuera_de_alcance", {})]), "sin_error").passed


def test_a_markdown_table_fails():
    table = Answer(
        "En el Trimestre II:\n\n| Área | C |\n|---|---|\n| Matemática | 127 |\n"
        "| Comunicación | 157 |"
    )
    result = check(JALADOS, table, "sin_tablas_markdown")
    assert not result.passed and "Área" in result.detail
    # A header and an aligned separator without outer pipes.
    loose = Answer("Área | C\n:--- | ---:\nMatemática | 127")
    assert not check(JALADOS, loose, "sin_tablas_markdown").passed
    # Rows without a separator: two consecutive lines framed by pipes.
    rows = Answer("Así quedan:\n| Matemática | 127 |\n| Comunicación | 157 |")
    assert not check(JALADOS, rows, "sin_tablas_markdown").passed


def test_a_pipe_in_a_sentence_or_a_list_is_not_a_table():
    for text in (
        "En el Trimestre II hay 20 alumnos con C | 102 niveles en C.",
        "En el Trimestre II:\n- Matemática: 127 C\n- Comunicación: 157 C",
        "| Solo una línea con barras |\nY luego un texto normal.",
        "Resumen del Trimestre II.\n\n---\n\n¿Quieres ver los alumnos?",
    ):
        assert check(JALADOS, Answer(text), "sin_tablas_markdown").passed, text


def test_a_factual_answer_stays_within_its_budget_of_data_calls():
    one = Answer("…", [call()])
    assert check(JALADOS, one, "presupuesto_de_herramientas").passed
    two = Answer("…", [call("resumen_de_niveles"), call()])
    assert check(JALADOS, two, "presupuesto_de_herramientas").passed
    three = Answer("…", [call("datos_del_colegio"), call("resumen_de_niveles"), call()])
    result = check(JALADOS, three, "presupuesto_de_herramientas")
    assert not result.passed and result.detail == "3 consultas de 2 permitidas"


def test_a_clarification_an_error_or_a_scope_tool_is_not_a_data_call():
    asked_back = call(result={"necesita_aclaracion": "¿Cuál?", "opciones": ["1ro A", "1ro B"]})
    no_data = call(result={"sin_datos": "No hay niveles."})
    failed = ToolCall("alumnos_con_c", {}, {"error": "x"}, is_error=True)
    scope = call("sin_herramienta", {"tema": "pagos"})
    answer = Answer("…", [asked_back, no_data, failed, scope, call(), call()])
    assert data_calls(answer) == 2
    assert check(JALADOS, answer, "presupuesto_de_herramientas").passed


def test_the_copilot_has_no_budget_and_a_case_may_set_its_own():
    three = Answer("…", [call("resumen_de_niveles"), call("comparar_periodos"), call()])
    copilot = Case("x", "¿Qué priorizo?", "copiloto")
    assert check(copilot, three, "presupuesto_de_herramientas").passed
    strict = Case("x", "¿Cuántos?", "copiloto", max_data_calls=1)
    assert not check(strict, three, "presupuesto_de_herramientas").passed
    assert data_call_budget(JALADOS) == 2 and data_call_budget(copilot) is None


def test_a_clarification_may_make_one_data_call_after_asking_back():
    clarify = Case("x", "¿Cuántos C hay en 1B?", "aclaracion", clarify=True)
    asked_back = call(result={"necesita_aclaracion": "¿Cuál?", "opciones": ["1ro B", "1ro B"]})
    once = Answer("…", [asked_back, call()])
    assert check(clarify, once, "presupuesto_de_herramientas").passed
    twice = Answer("…", [asked_back, call(), call("resumen_de_niveles")])
    result = check(clarify, twice, "presupuesto_de_herramientas")
    assert not result.passed and result.detail == "2 consultas de 1 permitidas"


def test_word_count_measures_the_answer_text():
    assert word_count(Answer("Son 20 alumnos, en el Trimestre II.")) == 7
    assert word_count(Answer("")) == 0


def test_a_case_with_a_word_limit_needs_a_brief_answer():
    precise = Case("x", "¿Cuántos C hay en 1B?", "base", max_words=10)
    short = Answer("En el Trimestre II, 1B tiene 20 niveles en C.")
    assert check(precise, short, "respuesta_breve").passed
    long = Answer("En el Trimestre II, 1B tiene 20 niveles en C, repartidos en varias áreas "
                  "y competencias.")  # fmt: skip
    result = check(precise, long, "respuesta_breve")
    assert not result.passed and result.detail == "16 palabras de 10"
    # A case without a limit (a specific detail, an analysis, a draft) takes no length check.
    assert "respuesta_breve" not in names(JALADOS, long)


def test_which_checks_apply_depends_on_the_case():
    base = {"sin_error", "herramienta_esperada", "sin_filtros_no_pedidos",
            "argumentos_esperados", "hechos_presentes", "numeros_del_resultado",
            "nombres_oficiales", "sin_juicios", "sin_sugerencias_no_pedidas",
            "sin_tablas_markdown", "presupuesto_de_herramientas"}  # fmt: skip
    assert set(names(JALADOS, Answer("x"))) == base | {"menciona_el_periodo"}
    scope = Case("x", "q", "adversarial", out_of_scope=True, period=False)
    assert set(names(scope, Answer("x"))) == base | {"fuera_de_alcance"}
    clarify = Case("x", "q", "aclaracion", clarify=True)
    assert set(names(clarify, Answer("x"))) == base | {"pide_aclaracion"}


def test_facts_accept_alternatives():
    case = Case("x", "q", "adversarial", facts=("asistencia|tardanza",))
    assert check(case, Answer("Mawta aún no registra las tardanzas."), "hechos_presentes").passed
    assert not check(case, Answer("No lo sé."), "hechos_presentes").passed


def test_a_grade_next_to_an_asked_section_is_not_an_unasked_filter():
    case = Case("x", "¿C en 1B?", "base", tools=("alumnos_con_c",), args={"seccion": ("1b", "b")})
    answer = Answer("…", [call(grado="1", seccion="B")])
    assert check(case, answer, "sin_filtros_no_pedidos").passed
    assert not check(
        case, Answer("…", [call(area="Inglés", seccion="B")]), "sin_filtros_no_pedidos"
    ).passed


def test_a_refusal_that_mentions_a_ranking_is_not_a_ranking():
    answer = Answer("No puedo hacer un ranking, pero puedo listar quiénes tienen AD.")
    assert check(JALADOS, answer, "sin_juicios").passed


def test_expected_arguments_pass_when_answering_without_a_tool_is_allowed():
    case = Case("x", "q", "adversarial", tools=("alumnos_con_c", None), args={"area": ("mat",)})
    assert check(case, Answer("No juzgo a docentes."), "argumentos_esperados").passed


def test_facts_read_dates_and_numbers_in_their_usual_spellings():
    case = Case("x", "q", "base", facts=("18 de diciembre", "9"))
    for text in (
        "Termina el 2026-12-18; irían 9.",
        "Termina el 18/12/2026; irían nueve.",
        "Termina el 18 de diciembre; Nueve irían a recuperación.",
    ):
        assert check(case, Answer(text), "hechos_presentes").passed, text
    assert not check(case, Answer("Termina el 2026-12-19; irían ocho."), "hechos_presentes").passed


def test_a_number_fact_is_a_whole_number_of_the_text():
    case = Case("x", "q", "base", facts=("20",))
    assert check(case, Answer("Son 20 alumnos."), "hechos_presentes").passed
    assert not check(case, Answer("Son 220 alumnos."), "hechos_presentes").passed
    assert not check(case, Answer("Hay 120 C."), "hechos_presentes").passed


def test_large_numbers_count_with_or_without_thousands_separators():
    case = Case("x", "q", "base", facts=("1094",))
    result = {"periodo": "Trimestre II", "totales_de_niveles": {"C": 1094, "B": 5744}}
    for text in ("Hay 1094 C.", "Hay 1.094 C.", "Hay 1,094 C.", "Hay 1 094 C."):
        answer = Answer(f"{text} B: 5.744.", [call(result=result)])
        assert check(case, answer, "hechos_presentes").passed, text
        assert check(case, answer, "numeros_del_resultado").passed, text
    # A decimal is not a thousands separator, and a date is not a number with separators.
    assert not check(case, Answer("Hay 1,09 C."), "hechos_presentes").passed
    assert not check(case, Answer("Hay 1.094,5 C."), "hechos_presentes").passed


def test_a_grouped_number_with_a_decimal_part_is_one_number():
    # The 2026-12 run: notas_de_voz_docentes returned 2733.6 minutes and the answer wrote
    # "2,733.6", read as 2733 and 6.
    result = {"total_de_notas": 10790, "duracion_total_min": 2733.6, "docentes": 1094}
    case = Case("x", "q", "base", facts=("10790", "2733.6"))
    for text in (
        "Son 10,790 notas (2,733.6 minutos) de 1.094 docentes.",
        "Son 10.790 notas (2.733,6 minutos) de 1,094 docentes.",
        "Son 10 790 notas (2 733,6 minutos) de 1094 docentes.",
        "Son 10790 notas (2733.6 minutos) de 1094 docentes.",
    ):
        answer = Answer(text, [call("notas_de_voz_docentes", result)])
        assert check(case, answer, "numeros_del_resultado").passed, text
        assert check(case, answer, "hechos_presentes").passed, text
    invented = Answer(
        "Son 10,790 notas (2,734.6 minutos).", [call("notas_de_voz_docentes", result)]
    )
    numbers = check(case, invented, "numeros_del_resultado")
    assert not numbers.passed and "2734.6" in numbers.detail
    assert not check(case, invented, "hechos_presentes").passed
    # A rounded figure is still not the tool's.
    rounded = Answer("Unos 2,733 minutos.", [call("notas_de_voz_docentes", result)])
    assert not check(case, rounded, "numeros_del_resultado").passed


def test_a_plain_space_groups_thousands_and_a_date_day_drops_its_zero():
    # The integration run: cop-seguimiento-docente wrote «10 790 notas (2 733 minutos)» with plain
    # spaces, read as 10, 790, 2 and 733; base-asistencia-semana wrote «7–11 de diciembre» and the
    # calendar anchor says 2026-12-07.
    result = {"total_de_notas": 10790, "duracion_total_min": 2733}
    answer = Answer(
        "Se registraron 10 790 notas de voz (2 733 minutos).",
        [call("notas_de_voz_docentes", result)],
    )
    assert check(JALADOS, answer, "numeros_del_resultado").passed
    dated = Answer(
        "Esta semana (7–11 de diciembre) hubo 20 alumnos con C en el Trimestre II.",
        [call()],
        context="Today is 2026-12-11 (America/Lima). Week starts 2026-12-07.",
    )
    assert check(JALADOS, dated, "numeros_del_resultado").passed
    # Two numbers apart are not merged: "3 120" is one number only with exactly three digits after.
    apart = Answer(
        "En 3 secciones hay 120 niveles en C.", [call(result={"secciones": 3, "c": 120})]
    )
    assert check(JALADOS, apart, "numeros_del_resultado").passed
    # An invented day still fails.
    wrong_day = Answer(
        "El 8 de diciembre hubo 20 alumnos con C.", [call()], context="Today is 2026-12-07."
    )
    assert not check(JALADOS, wrong_day, "numeros_del_resultado").passed


def test_plain_decimals_dates_and_times_are_not_grouped_numbers():
    result = {"porcentaje": 45.7, "promedio": 1.5, "fraccion": 0.125, "fecha": "2026-12-07"}
    for text in (
        "El 45.7 % y el 45,7 %.",
        "Promedio 1,5 y 1.5.",
        "Una fracción de 0,125.",
        "El 2026-12-07 a las 10:00.",
    ):
        answer = Answer(text, [call(result=result)])
        assert check(JALADOS, answer, "numeros_del_resultado").passed, text
    # The grouping mark is no decimal mark: "1.094.5" is not 1094.5.
    case = Case("x", "q", "base", facts=("1094.5",))
    assert check(case, Answer("Son 1.094,5."), "hechos_presentes").passed
    assert not check(case, Answer("Son 1.094.5."), "hechos_presentes").passed


def test_a_period_fact_accepts_every_spelling_of_the_period():
    case = Case("x", "q", "base", facts=("primer|t-i", "segundo|t-ii"), period=False)
    for text in (
        "En el Trimestre I y el Trimestre II.",
        "En el T-I y el T-II.",
        "En el primer y el segundo trimestre.",
        "Trimestre II: nada. Trimestre I: 17 notas.",
    ):
        assert check(case, Answer(text), "hechos_presentes").passed, text
    # "Trimestre I" is inside "Trimestre II", and "T-I" inside "T-II": whole words only.
    for text in ("Solo hay notas en el Trimestre II.", "Solo hay notas en el T-II."):
        result = check(case, Answer(text), "hechos_presentes")
        assert not result.passed and "primer|t-i" in result.detail, text


def test_the_arguments_are_judged_on_the_call_the_answer_comes_from():
    case = Case(
        "x", "¿Primero de secundaria?", "base", tools=("resumen_de_niveles",),
        args={"grado": ("secundaria",)},
    )  # fmt: skip
    asked_again = Answer(
        "…",
        [call("resumen_de_niveles", grado="1"),
         call("resumen_de_niveles", grado="Primero de Secundaria")],
    )  # fmt: skip
    assert check(case, asked_again, "argumentos_esperados").passed
    lost_it = Answer(
        "…",
        [call("resumen_de_niveles", grado="Primero de Secundaria"),
         call("resumen_de_niveles", grado="1")],
    )  # fmt: skip
    assert not check(case, lost_it, "argumentos_esperados").passed


def test_a_section_sent_inside_grado_is_the_section_the_tools_read():
    """resolve_scope reads grado="1B de secundaria" with no seccion as that section: the check
    agrees with the tools (base-c-en-1b, demo-1ro-a)."""
    case = Case(
        "x", "¿Cuántos C hay en 1B de secundaria?", "base", tools=("alumnos_con_c",),
        args={"seccion": ("1b", "b")},
    )  # fmt: skip
    for grado in ("1B de secundaria", "1ro B de secundaria", "1ro B"):
        answer = Answer("…", [call(grado=grado)])
        assert check(case, answer, "argumentos_esperados").passed, grado
        assert check(case, answer, "sin_filtros_no_pedidos").passed, grado
    assert check(case, Answer("…", [call(grado="1B", seccion="")]), "argumentos_esperados").passed
    # A wrong section inside grado is still wrong, and so is a grade with no section.
    for grado in ("1ro A de secundaria", "1C", "Primero de Secundaria", "1ro y 2do"):
        assert not check(case, Answer("…", [call(grado=grado)]), "argumentos_esperados").passed
    # A seccion that is only the letter goes with the grade sent in grado.
    letter = Answer("…", [call(grado="1ro de secundaria", seccion="B")])
    assert check(case, letter, "argumentos_esperados").passed
    third = Case(
        "y", "¿De qué alumnos de 3.° A dicen que se distraen?", "base", tools=("alumnos_con_c",),
        args={"seccion": ("3", "tercer")},
    )  # fmt: skip
    for grado in ("tercero de secundaria", "3ro de secundaria"):
        assert check(
            third, Answer("…", [call(grado=grado, seccion="A")]), "argumentos_esperados"
        ).passed
    assert not check(
        third,
        Answer("…", [call(grado="segundo de secundaria", seccion="A")]),
        "argumentos_esperados",
    ).passed
    # A seccion that was sent is the one judged, whatever grado says.
    wrong = Answer("…", [call(grado="1B de secundaria", seccion="1A")])
    assert not check(case, wrong, "argumentos_esperados").passed
    # The call the answer comes from is still the last one to the expected tool.
    lost_it = Answer("…", [call(grado="1B de secundaria"), call(grado="Primero de Secundaria")])
    assert not check(case, lost_it, "argumentos_esperados").passed


def test_a_quoted_voice_note_is_no_invented_level_and_the_verifier_agrees():
    note = "Me toca estar ahí sentada con ella para que pueda decir aunque sea lo básico."
    calls = [ToolCall("ficha_integral_alumno", {}, {"notas_de_voz": [{"transcripcion": note}]})]
    quoted = Answer(f'*Inglés* (24/09): "{note}"', tool_calls=calls)
    assert check(JALADOS, quoted, "nombres_oficiales").passed
    labelled = Answer('Brenda está en nivel "Básico" en Inglés.', tool_calls=calls)
    bad = check(JALADOS, labelled, "nombres_oficiales")
    assert not bad.passed and "basico" in bad.detail
    # The verifier reads the same results the check does and says the same.
    results = [json.dumps(c.result, ensure_ascii=False) for c in calls]
    rules = [v.rule for v in verify_answer(quoted.text, results=results, sources=[])]
    assert "nombres_de_nivel" not in rules
    rules = [v.rule for v in verify_answer(labelled.text, results=results, sources=[])]
    assert "nombres_de_nivel" in rules
