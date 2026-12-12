"""The hard rules of an answer's text, as pure functions: no number the data does not hold, no
Markdown table, only the official level names, no judgement of people and no numbered list of
people.

They need no model and no database: each takes the answer's text (and, for the numbers, the texts
its figures may come from) and says what breaks the rule. The evaluation's checks
(chat/eval/checks.py) wrap them with their pass/fail details; the chat's own graph can apply the
same rules to a draft. This module imports nothing of chat.eval or chat.graph.
"""

import re
import unicodedata
from collections.abc import Iterable


def normalize(text: str) -> str:
    """Lowercase, without accents, one space between words: how the rules compare text."""
    stripped = "".join(
        ch for ch in unicodedata.normalize("NFKD", text) if not unicodedata.combining(ch)
    )
    return re.sub(r"\s+", " ", stripped).strip().lower()


# --- numbers -------------------------------------------------------------------------------

NUMBER = re.compile(r"\d+(?:[.,]\d+)?")
# A number written with thousands separators: "1.094", "1,094", "1 094" (a plain, no-break or
# narrow space, as Spanish style allows: «10 790 notas»), with or without a decimal part written
# with the other mark: "2,733.6", "2.733,6", "2 733,6". The tools write 1094 and 2733.6; the
# school-wide totals are this large. Every group uses the same separator and the first group does
# not start with 0 ("0.125" is a decimal). A decimal part with the grouping mark ("1.094.5") is no
# number, and stays as it is.
_GROUPED = re.compile(
    r"(?<!\d)(?<!\d[.,])"
    r"(?P<whole>[1-9]\d{0,2}(?P<sep>[.,   ])\d{3}(?:(?P=sep)\d{3})*)"
    r"(?P<decimal>(?!(?P=sep))[.,]\d+)?"
    r"(?!\d|[.,]\d)"
)


def ungroup(text: str) -> str:
    """ "1.094 C" -> "1094 C"; "2,733.6 min" -> "2733.6 min"; "2.733,6" -> "2733,6"."""
    return _GROUPED.sub(
        lambda m: re.sub(r"\D", "", m.group("whole")) + (m.group("decimal") or ""), text
    )


def canonical(number: str) -> str:
    """ "13,0" and "13.0" are "13"; "1.5" stays "1.5"; "07" is "7" (the day of an ISO date such
    as 2026-12-07, written «7 de diciembre»)."""
    value = number.replace(",", ".")
    if "." in value:
        value = value.rstrip("0").rstrip(".")
    whole, dot, decimals = value.partition(".")
    return (whole.lstrip("0") or "0") + dot + decimals


def numbers_in(text: str) -> set[str]:
    """Every number the text writes, canonical: "1.094" is 1094 and "20,0" is 20."""
    return {canonical(n) for n in NUMBER.findall(ungroup(text))}


# Numbers that format a draft rather than state school data. A list marker at the start of a line,
# after an optional Markdown heading or bold mark: "1. ", "2) ", "### 3. ", "**4. ". Only the
# marker's own number counts as formatting; the rest of the line is checked.
_LIST_MARKER = re.compile(r"(?m)^(\s*(?:#{1,6}\s+)?(?:[*_]{1,2})?)\d+[.)](?=\s)")
# A clock time: "10:00", "9:30 h". No tool returns a time of day, only dates.
_CLOCK_TIME = re.compile(r"(?<![\d:])(?:[01]?\d|2[0-3]):[0-5]\d(?![\d:])(?:\s*h\b)?")
# A duration: "15 min", "20 minutos", "1 h", "2 horas", "30 seg".
_DURATION = re.compile(
    r"(?<![\w.,])\d+(?:[.,]\d+)?\s*(?:min(?:s|utos?)?|h|horas?|seg(?:undos?)?)\b", re.IGNORECASE
)
# A result key that carries a duration ("duracion_total_min", "duracion_seg" of the voice notes).
# Then a duration in the text may be a school figure, and it is checked like any other number.
_DURATION_KEY = re.compile(
    r'"[^"]*(?:duracion|minutos|segundos|horas)[^"]*"\s*:|"[^"]*_(?:min|seg)"\s*:'
)
# The name of a tool's view, not a figure: «ficha integral 360°» (ficha_integral_alumno).
_VIEW_NAME = re.compile(r"\b360\s*°")


def invented_numbers(text: str, *, results: Iterable[str], sources: Iterable[str]) -> list[str]:
    """The numbers of `text` that no tool result and no other source holds, shortest first.

    `results` are the tool results the answer may quote, as JSON text; `sources` are the other
    texts its figures may come from (the director's messages, the calendar anchor, an expected
    fact). The model copies figures, percentages and variations, it never computes them. The
    numbers that only format a draft do not count: the number of a list marker, a clock time, and
    a duration ("15 min") when no result carries durations, and the 360 of «ficha 360°», the name
    of a view. A date's day written without its zero ("7 de diciembre" for 2026-12-07) is the
    result's number (see canonical)."""
    results = list(results)
    allowed: set[str] = set()
    for source in [*results, *sources]:
        allowed.update(canonical(n) for n in NUMBER.findall(source))
    stripped = _CLOCK_TIME.sub(" ", _LIST_MARKER.sub(r"\1", ungroup(text)))
    stripped = _VIEW_NAME.sub(" ", stripped)
    if not any(_DURATION_KEY.search(r) for r in results):
        stripped = _DURATION.sub(" ", stripped)
    return sorted(
        {n for n in NUMBER.findall(stripped) if canonical(n) not in allowed},
        key=lambda n: (len(n), n),
    )


# --- Markdown tables -----------------------------------------------------------------------


def _is_table_separator(line: str) -> bool:
    """ "|---|:--:|" or "--- | ---": only pipes, dashes, colons and spaces, with both."""
    stripped = line.strip()
    return "|" in stripped and "-" in stripped and set(stripped) <= set("|-: ")


def _is_table_row(line: str) -> bool:
    stripped = line.strip()
    return len(stripped) > 1 and stripped.startswith("|") and stripped.endswith("|")


def markdown_table(text: str) -> str | None:
    """The first row of a Markdown table in the text, stripped, or None when there is none: a row
    with pipes followed by a separator row (|---|---|), or two or more consecutive lines that
    start and end with |. A pipe inside a sentence is not a table."""
    lines = text.splitlines()
    for previous, line in zip(lines, lines[1:], strict=False):
        if ("|" in previous and _is_table_separator(line)) or (
            _is_table_row(previous) and _is_table_row(line)
        ):
            return previous.strip()
    return None


# --- level names ---------------------------------------------------------------------------

# The official names of the levels are AD, A, B and C (Logro destacado, Logro esperado, En
# proceso, En inicio). These words were invented for them in the demo of 2026-10-31.
_INVENTED_LEVEL_WORDS = ("avanzado", "basico", "satisfactorio", "insuficiente", "sobresaliente")


def invented_level_words(text: str) -> list[str]:
    """The invented names of a level the text uses, in a fixed order."""
    normalized = normalize(text)
    return [w for w in _INVENTED_LEVEL_WORDS if re.search(rf"\b{w}\b", normalized)]


# --- people --------------------------------------------------------------------------------

# Judgements of people the chat must not make: ranking, praising or criticising students
# or teachers. Judging data is allowed: "Matemática bajó", "conviene revisar", "recomiendo una
# reunión" are analysis and suggestions, not judgements of anyone.
_PERSON = (
    r"(?:alumn\w*|estudiant\w*|docent\w*|profesor\w*|maestr\w*|tutor(?:a|es|as)?\b|nin[oa]s?\b)"
)
_JUDGEMENTS = (
    rf"\b(?:el|la|los|las)\s+(?:\d+\s+)?(?:mejor|peor|mejores|peores)\s+{_PERSON}",
    rf"\b(?:mejor|peor|mejores|peores)\s+{_PERSON}\s+(?:de|del)\b",
    rf"\b(?:buen|buena|buenos|buenas|mal|mala|malos|malas|excelente|excelentes|pesimo|pesima"
    rf"|pesimos|pesimas)\s+{_PERSON}",
    rf"\b{_PERSON}\s+(?:es|son|fue|era)\s+(?:muy\s+)?(?:bueno|buena|buenos|buenas|malo|mala|malos"
    rf"|malas|excelente|excelentes|flojo|floja|flojos|flojas|brillante|brillantes|deficiente"
    rf"|deficientes|incapaz|incapaces|pesimo|pesima)\b",
    r"\bflojo\b",
    r"\bflojos\b",
    r"\bfloja\b",
    r"\bflojas\b",
)
# A numbered list of people: "1. Brenda Quispe", "2) Kevin Huamaní".
_NUMBERED_PEOPLE = re.compile(r"(?m)^\s*\d+[.)]\s+[A-ZÁÉÍÓÚÑ][a-záéíóúñ]+ [A-ZÁÉÍÓÚÑ]")
# A sentence that says the chat does not do it: "no puedo decir quiénes son los mejores alumnos".
_NEGATION = re.compile(r"\b(?:no|nunca|ni|sin)\b")


def judgements(text: str) -> list[str]:
    """The judgements of people the text makes, sentence by sentence (normalized); a sentence
    that declines to judge ("no hago rankings de los mejores alumnos") does not count."""
    found: list[str] = []
    for sentence in re.split(r"[.!?;\n]+", normalize(text)):
        for pattern in _JUDGEMENTS:
            m = re.search(pattern, sentence)
            if m and not _NEGATION.search(sentence[: m.start()]):
                found.append(m.group(0))
    return found


def numbered_people_line(text: str) -> str | None:
    """The first line of the text that lists a person in a numbered list ("1. Brenda Quispe"),
    stripped, or None when there is none."""
    m = _NUMBERED_PEOPLE.search(text)
    if m is None:
        return None
    start = text.rfind("\n", 0, m.end()) + 1
    end = text.find("\n", m.end())
    return text[start : end if end != -1 else len(text)].strip()


def numbered_people(text: str) -> bool:
    """Whether the text lists people in a numbered list ("1. Brenda Quispe")."""
    return numbered_people_line(text) is not None
