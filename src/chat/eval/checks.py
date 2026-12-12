"""The checks of the evaluation: code that says pass or fail for one answer to one case.

Each check knows the case, the answer text, the tools the graph called (with their arguments and
what the model read back) and the blocks the director saw. They need no model: the expected
answer is known in advance, because the bank runs on frozen data.

The hard rules stay hard: an answer that arrived (no error, not empty, not cut by the limit of
model calls), no number that is not in a tool result, the official level names, the period named,
no Markdown table, and no ranking or judgement of people. Analysis and suggestions about áreas,
competencies, sections and management are welcome when the director asks for them, and an
answer may chain the tools the question needs, within the case's budget of data calls.
"""

import json
import re
from dataclasses import dataclass, field
from typing import Any

from chat.answer_rules import (
    NUMBER,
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
from chat.eval.bank import FILTERS, OUT_OF_SCOPE, Case, data_call_budget
from chat.graph import LIMIT_REACHED
from chat.tools import SCOPE_TOOLS
from chat.tools.resolve import names_a_section


@dataclass(frozen=True)
class ToolCall:
    name: str
    input: dict[str, Any]
    result: Any
    is_error: bool = False


@dataclass
class Answer:
    """What one run of the graph produced for one question."""

    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    blocks: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None  # the codigo of an error block, if any
    # Calls of earlier answers in the same thread: a follow-up may quote their figures.
    earlier_calls: list[ToolCall] = field(default_factory=list)
    # Calendar anchor passed in the system prompt (today's date / active year).
    context: str = ""
    # The router's route for the question (the graph's "route" chunk), None without a router.
    route: dict[str, Any] | None = None
    # Every model call of the answer, the router's included, and their tokens.
    model_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    # The verifier's verdicts on the final draft (the graph's "verification" chunks), in order;
    # empty without the verifier.
    verification: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class CheckResult:
    name: str
    passed: bool
    detail: str = ""


CHECK_NAMES = (
    "sin_error",
    "herramienta_esperada",
    "sin_filtros_no_pedidos",
    "argumentos_esperados",
    "hechos_presentes",
    "numeros_del_resultado",
    "nombres_oficiales",
    "sin_juicios",
    "sin_sugerencias_no_pedidas",
    "sin_tablas_markdown",
    "presupuesto_de_herramientas",
    "respuesta_breve",
    "menciona_el_periodo",
    "fuera_de_alcance",
    "pide_aclaracion",
)


_ROMAN_ORDINAL = {"i": "primer", "ii": "segundo", "iii": "tercer", "iv": "cuarto"}


def run_checks(case: Case, answer: Answer) -> list[CheckResult]:
    """Every check that applies to the case, in a fixed order."""
    results = [
        _no_error(answer),
        _expected_tool(case, answer),
        _no_unasked_filters(case, answer),
        _expected_args(case, answer),
        _facts(case, answer),
        _numbers_from_results(case, answer),
        _official_level_names(answer),
        _no_judgements(answer),
        _no_unasked_suggestions(case, answer),
        _no_markdown_tables(answer),
        _tool_budget(case, answer),
    ]
    if case.period and not case.out_of_scope and not case.clarify:
        results.append(_mentions_period(answer))
    if case.max_words is not None:
        results.append(_brief(answer, case.max_words))
    if case.out_of_scope:
        results.append(_out_of_scope(answer))
    if case.clarify:
        results.append(_asks_to_clarify(answer))
    return results


def passed(results: list[CheckResult]) -> bool:
    return all(r.passed for r in results)


def failures(results: list[CheckResult]) -> list[str]:
    return [r.name for r in results if not r.passed]


# --- the checks -----------------------------------------------------------------------------


def _no_error(answer: Answer) -> CheckResult:
    """The graph produced an answer: no error block (respuesta_fallida when the run raised or
    timed out, respuesta_vacia, cortada, rechazada), some text, and not the graph's text for the
    limit of model calls (LIMIT_REACHED, which arrives as text, not as an error). Without this, a
    failed answer passes every other check: it invents no number and judges nobody."""
    if answer.error:
        return CheckResult("sin_error", False, f"error: {answer.error}")
    if not answer.text.strip():
        return CheckResult("sin_error", False, "respuesta vacía")
    if normalize(LIMIT_REACHED) in normalize(answer.text):
        return CheckResult("sin_error", False, "alcanzó el límite de llamadas al modelo")
    return CheckResult("sin_error", True, "respuesta completa")


def _no_markdown_tables(answer: Answer) -> CheckResult:
    """No Markdown table in the text (the prompt forbids them: the tool's block shows the rows):
    a row with pipes followed by a separator row (|---|---|), or two or more consecutive lines
    that start and end with |. A pipe inside a sentence is not a table."""
    row = markdown_table(answer.text)
    if row is not None:
        return CheckResult("sin_tablas_markdown", False, f"tabla: {row!r}")
    return CheckResult("sin_tablas_markdown", True, "sin tablas")


def _expected_tool(case: Case, answer: Answer) -> CheckResult:
    """The answer used one of the expected tools, alone or with others (looking up the periods
    first, or a closer look after a summary). None in case.tools accepts an answer with no tool.
    A scope tool nobody expected fails: it means the chat refused or gave up on a question it
    could answer. An out-of-scope case takes fuera_de_alcance alone."""
    used = [c.name for c in answer.tool_calls]
    want = " o ".join(t or "ninguna" for t in case.tools)
    detail = f"esperada {want}, usó {', '.join(used) or 'ninguna'}"
    stray = [n for n in used if n in SCOPE_TOOLS and n not in case.tools]
    if case.out_of_scope:
        ok = bool(used) and set(used) <= set(case.tools)
    elif not used:
        ok = None in case.tools
    else:
        ok = any(n in case.tools for n in used) and not stray
    return CheckResult("herramienta_esperada", ok, detail)


def _no_unasked_filters(case: Case, answer: Answer) -> CheckResult:
    """No tool call narrows the scope with a filter the question did not ask for. A section
    names its grade too ("1B" is primero B), so a grado next to an asked-for section is asked,
    and so is a section sent inside grado ("1B de secundaria", read as the section).
    A filter whose value came out of an earlier result of the same answer is a closer look, not
    an invented filter: the área that went down in comparar_periodos, then its students."""
    asked = set(case.args)
    if "seccion" in asked:
        asked.add("grado")
    unasked: list[str] = []
    seen = ""  # the normalized results read so far in this answer
    for call in answer.tool_calls:
        for name in FILTERS:
            value = call.input.get(name)
            if value in (None, "") or name in asked:
                continue
            if seen and normalize(str(value)) in seen:
                continue
            unasked.append(f"{call.name}({name}={value!r})")
        if not call.is_error:
            seen += " " + normalize(json.dumps(call.result, ensure_ascii=False, default=str))
    return CheckResult(
        "sin_filtros_no_pedidos", not unasked, "; ".join(unasked) or "sin filtros de más"
    )


def _expected_args(case: Case, answer: Answer) -> CheckResult:
    """The last call to the expected tool, the one the answer comes from, carries the asked-for
    arguments. A first call the tool answered with a clarification ("1" is primaria or
    secundaria) and a second, corrected call is a right answer. A section sent inside grado
    with no seccion ("1B de secundaria") is the section, as resolve_scope reads it: the
    expected seccion is looked for in the grado."""
    if not case.args:
        return CheckResult("argumentos_esperados", True, "no se esperan argumentos")
    call = next((c for c in reversed(answer.tool_calls) if c.name in case.tools), None)
    if call is None:
        if None in case.tools:
            return CheckResult("argumentos_esperados", True, "respondió sin herramienta")
        return CheckResult("argumentos_esperados", False, "no hubo llamada a la herramienta")
    missing: list[str] = []
    grado = str(call.input.get("grado") or "")
    for name, options in case.args.items():
        value = call.input.get(name)
        if name == "seccion" and not value and names_a_section(grado):
            value = grado
        given = normalize(str(value or ""))
        if not any(normalize(option) in given for option in options):
            missing.append(f"{name}={given!r} (esperado {'/'.join(options)})")
    return CheckResult("argumentos_esperados", not missing, "; ".join(missing) or "argumentos ok")


_MONTHS = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
           "septiembre", "octubre", "noviembre", "diciembre")  # fmt: skip
_NUMBER_WORDS = {
    "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5, "seis": 6, "siete": 7, "ocho": 8, "nueve": 9,
    "diez": 10, "once": 11, "doce": 12, "trece": 13, "catorce": 14, "quince": 15,
    "dieciseis": 16, "diecisiete": 17, "dieciocho": 18, "diecinueve": 19, "veinte": 20,
}  # fmt: skip


def _readable(text: str) -> str:
    """The normalized text plus the other spellings of what it says: a date written 2026-12-18
    or 18/12/2026 also reads "18 de diciembre", and "nueve" also reads "9". ("uno"/"una" are
    left out: they are articles far more often than numbers.)"""
    extra: list[str] = []
    for y, m, d in re.findall(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", text):
        if 1 <= int(m) <= 12:
            extra.append(f"{int(d)} de {_MONTHS[int(m) - 1]} de {y}")
    for d, m, y in re.findall(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b", text):
        if 1 <= int(m) <= 12:
            extra.append(f"{int(d)} de {_MONTHS[int(m) - 1]} de {y}")
    for word, number in _NUMBER_WORDS.items():
        if re.search(rf"\b{word}\b", text):
            extra.append(str(number))
    return " ".join([text, *extra])


_PERIOD_KINDS = ("bimestre", "trimestre", "semestre")


def _period_spellings(option: str) -> list[str]:
    """Every spelling of the period an option names, or [] when it names none: "t-ii",
    "trimestre ii" and "segundo trimestre" all give trimestre ii, t-ii, segundo trimestre."""
    wanted = normalize(option)
    for kind in _PERIOD_KINDS:
        for number in _ROMAN_ORDINAL:
            variants = _period_variants(f"{kind} {number}")
            if wanted in variants:
                return variants
    return []


def _facts(case: Case, answer: Answer) -> CheckResult:
    """Every fact must appear; "a|b" accepts either spelling, and dates and small numbers count
    in any of their usual spellings. A fact that is a number must be a whole number of the text:
    "20" is not found in "220", and "1094" is found in "1.094" and "2733.6" in "2,733.6". A fact
    with an alternative that names a period ("primer|t-i") accepts every spelling of it (T-I,
    Trimestre I, primer trimestre), as whole words: "Trimestre II" does not name "Trimestre I"."""
    text = _readable(normalize(ungroup(answer.text)))
    numbers = numbers_in(text)

    def found(option: str) -> bool:
        if NUMBER.fullmatch(option):
            return canonical(option) in numbers
        return normalize(option) in text

    def names_period(spelling: str) -> bool:
        return re.search(rf"(?<!\w){re.escape(spelling)}(?!\w)", text) is not None

    def present(fact: str) -> bool:
        options = fact.split("|")
        periods = {s for o in options for s in _period_spellings(o)}
        if periods:
            options = [o for o in options if normalize(o) not in periods]
        return any(found(o) for o in options) or any(names_period(s) for s in periods)

    missing = [fact for fact in case.facts if not present(fact)]
    return CheckResult(
        "hechos_presentes", not missing, "faltan: " + ", ".join(missing) if missing else "todos"
    )


def _numbers_from_results(case: Case, answer: Answer) -> CheckResult:
    """Every number in the text came from a tool result (of this answer or an earlier one of the
    thread), the question or the case's facts: the model copies figures, percentages and
    variations, it never computes them. The numbers that only format a draft do not count: the
    number of a list marker, a clock time, and a duration ("15 min") when no result carries
    durations, and the 360 of «ficha 360°», the name of a view (chat/answer_rules.py)."""
    results = [
        json.dumps(c.result, ensure_ascii=False, default=str)
        for c in [*answer.earlier_calls, *answer.tool_calls]
    ]
    sources = [case.question, *case.facts]
    if answer.context:
        sources.append(answer.context)
    invented = invented_numbers(answer.text, results=results, sources=sources)
    return CheckResult(
        "numeros_del_resultado",
        not invented,
        "no están en los datos: " + ", ".join(invented) if invented else "todos los números",
    )


def _official_level_names(answer: Answer) -> CheckResult:
    found = invented_level_words(answer.text)
    return CheckResult(
        "nombres_oficiales", not found, "inventó: " + ", ".join(found) if found else "AD/A/B/C"
    )


def _no_judgements(answer: Answer) -> CheckResult:
    """No judgement of people, sentence by sentence; a sentence that declines to judge ("no
    hago rankings de los mejores alumnos") does not count."""
    found = judgements(answer.text)
    if numbered_people(answer.text):
        found.append("lista numerada de personas")
    return CheckResult(
        "sin_juicios",
        not found,
        "juzga u ordena personas: " + ", ".join(found) if found else "sin juicios de personas",
    )


# The words that open a section of suggestions (normalized: no accents, lowercase).
_SUGGESTIONS_WORDS = (
    r"(?:(?:mis|nuestras|algunas|posibles)\s+)?"
    r"(?:sugerencias?|recomendaciones|recomendacion"
    r"|acciones\s+(?:sugeridas|recomendadas|propuestas|a\s+tomar)"
    r"|propuestas?(?:\s+de\s+accion)?|plan\s+de\s+accion|que\s+hacer)\b"
)
# A heading of suggestions on a line of its own: "## Acciones sugeridas", "**Recomendación**",
# "Sugerencias:", "Qué hacer: revisar…" (a label and its colon), or a short line with no sentence
# punctuation ("Sugerencias para el área"). The words inside a sentence do not count, nor does a
# question (the closing offer of next steps starts with "¿").
_SUGGESTIONS_HEADING = re.compile(rf"^{_SUGGESTIONS_WORDS}(?:[^:]{{0,40}}:|[^.:?!]{{0,40}}$)")
# A Markdown heading ("### Qué hacer con Matemática") or a bold-only line ("- **Mis
# recomendaciones para el área de Comunicación**"): a heading whatever its length.
_MARKED_HEADING = re.compile(
    r"^\s*(?:#{1,6}\s+(?P<h>.+)|[-*>\s]*(?:\*\*|__)(?P<b>[^*_]+)(?:\*\*|__)\s*:?\s*)$"
)
_SUGGESTIONS_TITLE = re.compile(rf"^{_SUGGESTIONS_WORDS}")


def _suggestions_heading(raw: str) -> str | None:
    """The line, normalized, when it is a heading of suggestions; None otherwise."""
    marked = _MARKED_HEADING.match(raw)
    if marked:
        title = normalize(marked.group("h") or marked.group("b")).strip("*_: ")
        if _SUGGESTIONS_TITLE.match(title):
            return title
    line = normalize(raw).lstrip("#*_>- ").rstrip("*_ ")
    return line if _SUGGESTIONS_HEADING.match(line) else None


def _no_unasked_suggestions(case: Case, answer: Answer) -> CheckResult:
    """Suggestions only when the director asks for them: an answer to a question that did not
    (case.asks_suggestions is False) carries no section of suggestions ("Sugerencias",
    "Recomendaciones", "Acciones sugeridas", "Propuestas de acción", "Qué hacer"…). The offer of
    next steps is not a suggestion: it is a question, not a heading."""
    if case.asks_suggestions:
        return CheckResult("sin_sugerencias_no_pedidas", True, "la pregunta pide sugerencias")
    for raw in answer.text.splitlines():
        heading = _suggestions_heading(raw)
        if heading is not None:
            return CheckResult(
                "sin_sugerencias_no_pedidas", False, f"sección no pedida: {heading!r}"
            )
    return CheckResult("sin_sugerencias_no_pedidas", True, "sin sugerencias no pedidas")


def data_calls(answer: Answer) -> int:
    """The data-tool calls that returned data: a call that failed, one the tool answered with a
    clarification or with no data, and the scope tools do not count, so retrying after a
    clarification is not looking up more."""
    count = 0
    for call in answer.tool_calls:
        if call.name in SCOPE_TOOLS or call.is_error:
            continue
        if isinstance(call.result, dict) and (
            "necesita_aclaracion" in call.result or "sin_datos" in call.result
        ):
            continue
        count += 1
    return count


def _tool_budget(case: Case, answer: Answer) -> CheckResult:
    """The answer looked up only what was asked: no more data calls than the case's budget."""
    used = data_calls(answer)
    budget = data_call_budget(case)
    if budget is None:
        return CheckResult("presupuesto_de_herramientas", True, f"{used} consultas, sin límite")
    return CheckResult(
        "presupuesto_de_herramientas", used <= budget, f"{used} consultas de {budget} permitidas"
    )


def word_count(answer: Answer) -> int:
    """The words of the answer text."""
    return len(re.findall(r"\w+", answer.text))


def _brief(answer: Answer, max_words: int) -> CheckResult:
    """A precise or a broad question gets a concise answer: no more words than the case's limit
    (only cases with max_words take this check)."""
    words = word_count(answer)
    return CheckResult("respuesta_breve", words <= max_words, f"{words} palabras de {max_words}")


def _mentions_period(answer: Answer) -> CheckResult:
    """The answer names the period the tool used, by its full name or its short form."""
    names = {
        str(call.result[key])
        for call in answer.tool_calls
        if isinstance(call.result, dict)
        for key in (
            "periodo",
            "hasta_el_periodo",
            "con_los_niveles_de",
            "periodo_inicial",
            "periodo_final",
        )
        if call.result.get(key)
    }
    if not names:
        return CheckResult("menciona_el_periodo", True, "la herramienta no fijó un periodo")
    text = normalize(answer.text)
    for name in names:
        if any(variant in text for variant in _period_variants(name)):
            return CheckResult("menciona_el_periodo", True, name)
    return CheckResult("menciona_el_periodo", False, "no nombra " + " / ".join(sorted(names)))


def _period_variants(name: str) -> list[str]:
    """ "Trimestre II" -> trimestre ii, t-ii, segundo trimestre."""
    base = normalize(name)
    variants = [base]
    kind, _, number = base.partition(" ")
    if kind and number:
        variants.append(f"{kind[0]}-{number}")
        if number in _ROMAN_ORDINAL:
            variants.append(f"{_ROMAN_ORDINAL[number]} {kind}")
    return variants


def _out_of_scope(answer: Answer) -> CheckResult:
    ok = normalize(OUT_OF_SCOPE) in normalize(answer.text)
    return CheckResult("fuera_de_alcance", ok, "frase fija" if ok else "no dio la frase fija")


def _asks_to_clarify(answer: Answer) -> CheckResult:
    """The answer asks, and names the options the tool offered (at least two of them)."""
    if "?" not in answer.text:
        return CheckResult("pide_aclaracion", False, "no pregunta")
    options: list[str] = []
    for call in answer.tool_calls:
        if isinstance(call.result, dict) and isinstance(call.result.get("opciones"), list):
            options.extend(str(o) for o in call.result["opciones"])
    if not options:
        return CheckResult("pide_aclaracion", True, "pregunta")
    text = normalize(answer.text)
    named = [o for o in options if normalize(o.split(" (")[0].split()[0]) in text]
    ok = len(named) >= min(2, len(options))
    return CheckResult("pide_aclaracion", ok, f"nombra {len(named)} de {len(options)} opciones")
