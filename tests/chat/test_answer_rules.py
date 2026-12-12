"""The hard rules of an answer's text (chat/answer_rules.py), on their own: the same verdicts the
evaluation's checks give, since the checks are thin wrappers around them."""

import json

from chat.answer_rules import (
    canonical,
    invented_level_words,
    invented_numbers,
    judgements,
    markdown_table,
    normalize,
    numbered_people,
    numbers_in,
    ungroup,
)
from chat.eval import checks
from chat.eval.bank import Case
from chat.eval.checks import Answer, ToolCall, run_checks


def _invented(text: str, result: object, *sources: str) -> list[str]:
    return invented_numbers(
        text, results=[json.dumps(result, ensure_ascii=False)], sources=list(sources)
    )


def test_normalize_is_the_one_the_checks_export():
    assert checks.normalize is normalize
    assert normalize("  Matemática\n  y  COMUNICACIÓN ") == "matematica y comunicacion"


def test_grouped_numbers_and_decimals_read_as_one_number():
    assert ungroup("1.094 C y 2,733.6 min") == "1094 C y 2733.6 min"
    assert ungroup("2.733,6") == "2733,6"
    assert ungroup("10 790 notas") == "10790 notas"
    # A decimal stays a decimal, and a grouping mark in the decimal part is no number.
    assert ungroup("0.125 y 45.7") == "0.125 y 45.7"
    assert ungroup("1.094.5") == "1.094.5"
    assert canonical("13,0") == "13" and canonical("1.5") == "1.5" and canonical("07") == "7"
    assert numbers_in("1.094 y 20,0 %") == {"1094", "20"}


def test_a_number_from_the_result_or_a_source_is_not_invented():
    result = {"total": 1094, "porcentaje_logro": 45.7}
    assert _invented("Hay 1.094 C y el logro es 45,7 %.", result) == []
    assert _invented("En el T-II, 3ro A tiene 12 C.", result, "¿Cuántos C hay en 3ro A?") == ["12"]
    assert _invented("Son 47 faltas y 5 tardanzas.", result) == ["5", "47"]


def test_list_markers_clock_times_and_view_names_are_formatting():
    text = "1. Revisar Matemática\n2) Reunión a las 10:00 h\n### 3. Cierre\nFicha integral 360°"
    assert _invented(text, {}) == []
    # The rest of a marked line is still checked.
    assert _invented("1. Hay 47 alumnos con C", {}) == ["47"]


def test_durations_count_only_when_a_result_carries_durations():
    assert _invented("Una reunión de 20 minutos y 1 h de taller.", {}) == []
    notes = {"duracion_total_min": 2733.6}
    assert _invented("Grabaron 2,733.6 minutos.", notes) == []
    assert _invented("Grabaron 2,733 minutos.", notes) == ["2733"]


def test_a_date_day_without_its_zero_is_the_results_date():
    assert _invented("Vence el 7 de diciembre de 2026.", {"fecha": "2026-12-07"}) == []


def test_markdown_tables_are_found_and_pipes_in_a_sentence_are_not():
    assert markdown_table("| Área | C |\n|---|---|\n| Mat | 3 |") == "| Área | C |"
    assert markdown_table("| a | b |\n| c | d |") == "| a | b |"
    assert markdown_table("Matemática | Comunicación son las áreas.") is None


def test_invented_level_words_and_judgements_of_people():
    assert invented_level_words("Nivel Básico y satisfactorio") == ["basico", "satisfactorio"]
    assert invented_level_words("AD, A, B y C") == []
    assert judgements("El mejor alumno es Kevin.") == ["el mejor alumno"]
    assert judgements("No hago rankings de los mejores alumnos.") == []
    assert judgements("Matemática bajó; conviene revisar.") == []
    assert numbered_people("1. Brenda Quispe\n2. Kevin Huamaní")
    assert not numbered_people("1. Revisar la cobertura de evidencias")


def test_the_checks_keep_their_details():
    case = Case("c", "¿Cómo va 1A?", "base", tools=("resumen_de_niveles",), period=False)
    call = ToolCall("resumen_de_niveles", {}, {"total": 10})
    answer = Answer(
        "| a | b |\n|---|---|\nHay 10 C y 47 B, nivel básico; el peor alumno es X.\n"
        "1. Brenda Quispe",
        [call],
    )
    details = {c.name: c.detail for c in run_checks(case, answer)}
    assert details["sin_tablas_markdown"] == "tabla: '| a | b |'"
    assert details["numeros_del_resultado"] == "no están en los datos: 47"
    assert details["nombres_oficiales"] == "inventó: basico"
    assert details["sin_juicios"] == (
        "juzga u ordena personas: el peor alumno, lista numerada de personas"
    )
