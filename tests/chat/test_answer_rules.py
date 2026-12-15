"""The hard rules of an answer's text (chat/answer_rules.py), on their own: the same verdicts the
evaluation's checks give, since the checks are thin wrappers around them."""

import json

from chat.answer_rules import (
    canonical,
    director_requested_full_list,
    director_requested_visual,
    invented_level_words,
    invented_numbers,
    judgements,
    markdown_table,
    normalize,
    numbered_people,
    numbers_in,
    promises_visual_block,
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


def test_grade_ordinals_and_norm_numbers_are_names_not_figures():
    # A clarification with no tool data: the example sections are names.
    asked = "¿De qué sección? Por ejemplo, 1ro A de secundaria o 2do B de primaria."
    assert _invented(asked, {}) == []
    for name in (
        "5to", "1er grado", "1era sección", "3.° A", "3.º A", "4° B", "6º", "2DO C",
        "3.ª A", "1ª", "2.ª B",
    ):  # fmt: skip
        assert _invented(f"En {name} no hay datos.", {}) == [], name
    for norm in (
        "RVM 048-2024", "RVM N.° 094-2020-MINEDU", "RM 281-2016-MINEDU", "DS Nº 011-2012",
        "RVM N.º 094-2020-MINEDU", "R.V.M. N.° 048-2024", "R.M. N.º 281-2016-MINEDU",
        "R.S.G. 123-2019", "D.S. N.° 011-2012",
    ):  # fmt: skip
        assert _invented(f"Según la {norm}, la escala es AD, A, B y C.", {}) == [], norm


def test_figures_next_to_grades_and_norms_are_still_checked():
    assert _invented("En 1ro A hay 12 alumnos con C.", {}) == ["12"]
    assert _invented("El logro subió a 85 %.", {}) == ["85"]
    assert _invented("En 2024 subió a 85.", {}) == ["85", "2024"]
    assert _invented("Según la RVM 048-2024, en 2025 hubo 14.5 de promedio.", {}) == [
        "14.5",
        "2025",
    ]
    # Out of the grades' range, without an ordinal ending, or a degree: still figures.
    assert _invented("7mo grado, 3 secciones y un giro de 90°.", {}) == ["3", "7", "90"]
    assert _invented("El 3ro tiene 30 % de C.", {}) == ["30"]
    assert _invented("En 2024 hubo 7ª reunión y 9.ª visita.", {}) == ["7", "9", "2024"]
    # A dotted acronym names a norm only with its number: the year after it is still a figure.
    assert _invented("Según la R.V.M., en 2024 subió.", {}) == ["2024"]
    assert _invented("La R.V.M. N.º 048-2024 rige desde 2025.", {}) == ["2025"]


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
    # In bold or italics, and surname first with a comma (acl-quispe).
    assert numbered_people("1. **Quispe Apaza, Yolanda Cristina** – 2do B de secundaria")
    assert numbered_people("2) *Ana Ruiz*")
    assert numbered_people("1. __Brenda Quispe__")
    assert not numbered_people("1. **Reunión con el área de Ciencias Sociales**")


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


def test_promises_visual_block_catches_affirmative_claims_and_ignores_offers():
    for promised in (
        "El gráfico está visible abajo con las dos líneas.",
        "Puedes verlo en el gráfico de abajo.",
        "Te muestro el gráfico con la evolución.",
        "En la tabla de abajo aparecen los alumnos.",
        "Abre el detalle con el enlace de abajo.",
        "El enlace que aparece abajo abre la lista completa.",
        "El gráfico está visible abajo. ¿Te gustaría ver el total general?",
        "En la I.E. San Felipe hay 18 C. El gráfico está visible abajo.",
    ):
        assert promises_visual_block(promised) is not None, promised

    for not_promised in (
        "¿Te gustaría ver un gráfico?",
        "¿Quieres que muestre el gráfico abajo o la lista completa?",
        "Para observar el avance puedo generar los siguientes tipos de gráficos.",
        "Si quieres, te muestro el gráfico por área.",
        "No hay datos suficientes para mostrar un gráfico.",
        "En el Bimestre III hay 18 niveles en C.",
        "¿A qué sección te refieres? Dime el grado y la letra y te muestro el gráfico.",
        "Indícame el área que prefieres y te muestro el gráfico.",
        "Si me dices la sección, te muestro la tabla.",
        "Si quieres ver los datos de la I.E. San Felipe, te muestro el gráfico.",
    ):
        assert promises_visual_block(not_promised) is None, not_promised


def test_director_visual_and_full_list_requests():
    assert director_requested_visual("Muéstrame un gráfico de barras de Matemática")
    assert director_requested_visual("Quiero verlo en una tabla")
    assert director_requested_visual("¿Puedes graficar la evolución en líneas o dona?")
    assert director_requested_visual("Muéstramelo en barras")
    assert director_requested_visual("Quiero verlo en dona")
    assert director_requested_visual("Muéstrame un cuadro comparativo")
    assert not director_requested_visual("¿Cuántos alumnos tienen C en 5to A?")
    assert not director_requested_visual("Resúmelo en dos líneas")
    assert not director_requested_visual("¿Qué línea de acción sugieres?")
    assert not director_requested_visual("¿Está en línea el reporte?")
    assert not director_requested_visual("¿Cuál es el cuadro general del colegio?")
    assert director_requested_full_list("Muéstrame la lista completa de alumnos con C")
    assert not director_requested_full_list("¿Quiénes tienen C en el colegio?")


# The voice note base-ficha-integral quoted in eval-lote2: the teacher's «lo básico» is no level.
_NOTE = {
    "notas_de_voz": [
        {
            "area": "Inglés",
            "fecha": "2026-09-24",
            "transcripcion": (
                "Brenda se pone nerviosa en el role-play. Me toca estar ahí sentada con ella "
                'para que pueda decir aunque sea lo básico. Dice "no sé" y se queda callada.'
            ),
        }
    ]
}
_RESULTS = [json.dumps(_NOTE, ensure_ascii=False)]


def test_a_quotation_of_a_tool_result_names_no_level():
    quoted = (
        '- *Inglés* (24/09): "Me toca estar ahí sentada con ella para que pueda decir aunque sea '
        'lo básico."'
    )
    assert invented_level_words(quoted, results=_RESULTS) == []
    # Without accents, in curly quotes or guillemets, cut with an ellipsis: still the note.
    for text in (
        "“Me toca estar ahi sentada con ella para que pueda decir aunque sea lo basico”",
        "«Me toca estar ahí sentada con ella… aunque sea lo básico»",
        '"Brenda se pone nerviosa en el role-play. [...] pueda decir aunque sea lo básico."',
    ):
        assert invented_level_words(text, results=_RESULTS) == [], text
    # The quotation is left out, the rest of the answer is not.
    both = quoted + "\nEn Inglés está en nivel básico."
    assert invented_level_words(both, results=_RESULTS) == ["basico"]


def test_an_invented_level_is_found_outside_a_quotation_or_in_a_short_quoted_label():
    for text in (
        "Brenda está en nivel básico en Inglés.",
        "Su rendimiento es satisfactorio.",
        'Tiene 15 C ("Insuficiente") y 7 B.',
        'Está en nivel "Básico" en Inglés.',
        'La mayoría está en "Satisfactorio".',
        # Short, even though the note holds these words.
        'Puede decir "lo básico" en Inglés.',
    ):
        assert invented_level_words(text, results=_RESULTS), text
    # A long quotation that no tool result holds is the model's words.
    invented = '"Brenda alcanza un nivel básico en la expresión oral en Inglés."'
    assert invented_level_words(invented, results=_RESULTS) == ["basico"]
    # And with no results, every quotation counts.
    note = '"Me toca estar ahí sentada con ella para que pueda decir aunque sea lo básico."'
    assert invented_level_words(note) == ["basico"]


def test_wrong_block_position_and_deterministic_fix():
    from chat.answer_rules import fix_block_position, wrong_block_position

    assert wrong_block_position("El detalle se muestra arriba.") == "se muestra arriba"
    assert fix_block_position("El detalle se muestra arriba.") == "El detalle se muestra abajo."
    assert (
        fix_block_position("Puedes ver el gráfico de arriba con el total.")
        == "Puedes ver el gráfico de abajo con el total."
    )
    assert (
        fix_block_position("Arriba aparece la tabla con las competencias.")
        == "Abajo aparece la tabla con las competencias."
    )
    # Unrelated uses of "arriba" must never be flagged or altered.
    for safe in (
        "El logro está arriba del 50 %.",
        "La tendencia apunta hacia arriba en Matemática.",
        "El gráfico se muestra abajo.",
    ):
        assert wrong_block_position(safe) is None, safe
        assert fix_block_position(safe) == safe


def test_director_requested_table_and_as_table_projection():
    from chat.answer_rules import director_requested_table
    from chat.tools import blocks

    assert director_requested_table("Muéstrame en tabla los niveles de logro por área")
    assert director_requested_table("Dame una tabla comparando Trimestre I y Trimestre II")
    assert not director_requested_table("Muéstrame un gráfico de niveles de logro")
    assert not director_requested_table("Muéstrame un gráfico de barras y su tabla")
    assert not director_requested_table("¿Cuántos alumnos tienen C en 5to A?")

    stacked = blocks.stacked_bars(
        "Niveles por área",
        [("Matemática", [5, 10, 8, 2]), ("Comunicación", [4, 12, 6, 3])],
        "Nota.",
        total=("Total", [9, 22, 14, 5]),
    )
    as_tbl = blocks.as_table(stacked)
    assert as_tbl["tipo"] == "tabla"
    assert as_tbl["columnas"] == ["Grupo", "AD", "A", "B", "C", "Total"]
    assert as_tbl["filas"][-1] == ["Total", 9, 22, 14, 5, 50]

    lines = blocks.trend_lines(
        "Evolución",
        ["T-I", "T-II"],
        [{"etiqueta": "A+AD", "valores": [50.0, 40.0], "tono": "ad"}],
        "Nota.",
        categorias=["AD", "A", "B", "C"],
        por_periodo_niveles=[
            {"periodo": "T-I", "valores": [5, 20, 20, 5], "porcentajes": [10.0, 40.0, 40.0, 10.0]},
            {"periodo": "T-II", "valores": [4, 16, 25, 5], "porcentajes": [8.0, 32.0, 50.0, 10.0]},
        ],
    )
    lines_tbl = blocks.as_table(lines)
    assert lines_tbl["tipo"] == "tabla"
    assert lines_tbl["columnas"] == ["Nivel (%)", "T-I", "T-II"]
    assert [r[0] for r in lines_tbl["filas"]] == ["AD", "A", "B", "C"]
