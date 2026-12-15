"""The hard rules of an answer's text, as pure functions: no number the data does not hold, no
Markdown table, only the official level names, no judgement of people and no numbered list of
people.

They need no model and no database: each takes the answer's text (and, for the numbers and the
level names, the tool results it may copy) and says what breaks the rule. The evaluation's checks
(chat/eval/checks.py) wrap them with their pass/fail details; the chat's own graph can apply the
same rules to a draft. This module imports nothing of chat.eval or chat.graph.
"""

import json
import re
import unicodedata
from collections.abc import Iterable
from typing import Any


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
# A grade written as an ordinal, part of a section's name: «1ro A», «2do B», «5to», «1er grado»,
# «1era», «3.° A», «4º», «3.ª A». Only 1 to 6, the grades of primaria and secundaria, and only
# with the ordinal's own ending: a bare «3», «90°» or «3 %» is still a figure.
_GRADE_ORDINAL = re.compile(
    r"(?<![\d.,])[1-6](?:ro|do|to|era|er|ra|da|ta|\.?\s?[°ºª])(?![\w°ºª])", re.IGNORECASE
)
# The number of a Peruvian norm, a name the prompt's rules cite: «RVM 048-2024», «RVM N.° 094-2020-
# MINEDU», «RVM N.º 094-2020-MINEDU», «R.V.M. N.° 048-2024», «RM 281-2016-MINEDU». Only after the
# norm's prefix, with or without its dots: a year on its own is still a figure.
_NORM_ID = re.compile(
    r"\b(?:RVM|RM|RSG|DS|R\.V\.M\.|R\.M\.|R\.S\.G\.|D\.S\.)\s*(?:N(?:\.\s?[°º]|[°º]|ro\.?)\s*)?"
    r"\d{2,4}-\d{4}(?:-MINEDU)?\b"
)


def invented_numbers(text: str, *, results: Iterable[str], sources: Iterable[str]) -> list[str]:
    """The numbers of `text` that no tool result and no other source holds, shortest first.

    `results` are the tool results the answer may quote, as JSON text; `sources` are the other
    texts its figures may come from (the director's messages, the calendar anchor, an expected
    fact). The model copies figures, percentages and variations, it never computes them. The
    numbers that only format a draft or name something do not count: the number of a list
    marker, a clock time, a duration ("15 min") when no result carries durations, the 360 of
    «ficha 360°» (a view), a grade's ordinal («1ro A», «3.° B») and a norm's number («RVM
    048-2024»). A date's day written without its zero ("7 de diciembre" for 2026-12-07) is the
    result's number (see canonical)."""
    results = list(results)
    allowed: set[str] = set()
    for source in [*results, *sources]:
        allowed.update(canonical(n) for n in NUMBER.findall(source))
    stripped = _CLOCK_TIME.sub(" ", _LIST_MARKER.sub(r"\1", ungroup(text)))
    stripped = _VIEW_NAME.sub(" ", stripped)
    stripped = _NORM_ID.sub(" ", _GRADE_ORDINAL.sub(" ", stripped))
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

# A quotation in the text: between straight or curly double quotes, or guillemets, on one line.
_QUOTATION = re.compile(r'"([^"\n]+)"|“([^”\n]+)”|«([^»\n]+)»')
# An ellipsis inside a quotation marks the words it left out of the source.
_ELLIPSIS = re.compile(r"\.\.\.|…|\[\s*(?:\.\.\.|…)\s*\]")
# A quotation of fewer words is a label ("Básico", C ("Insuficiente"), en "Satisfactorio"), not a
# citation, and is checked like the rest of the text even when a tool result holds its words.
_CITATION_WORDS = 4


def _words(text: str) -> str:
    """The words of `text`, normalized, without punctuation, one space between them."""
    return re.sub(r"[^\w]+", " ", normalize(text)).strip()


def _strings(result: str) -> Iterable[str]:
    """Every string of a tool result, decoded from its JSON (a transcript's quotes and line
    breaks are escaped there); the result as it is when it is no JSON."""
    try:
        stack: list[Any] = [json.loads(result)]
    except ValueError:
        yield result
        return
    while stack:
        value = stack.pop()
        if isinstance(value, str):
            yield value
        elif isinstance(value, dict):
            stack.extend(value.values())
        elif isinstance(value, list):
            stack.extend(value)


def _cites(quotation: str, corpus: str) -> bool:
    """Whether `quotation` copies a tool result word for word: it has at least _CITATION_WORDS
    words and every part of it between ellipses is in the results."""
    if len(_words(quotation).split()) < _CITATION_WORDS:
        return False
    parts = [_words(p) for p in _ELLIPSIS.split(quotation)]
    return all(f" {p} " in corpus for p in parts if p)


def invented_level_words(text: str, *, results: Iterable[str] = ()) -> list[str]:
    """The invented names of a level the text uses, in a fixed order. A quotation that copies a
    tool result (a teacher's voice note: «para que pueda decir aunque sea lo básico») is the
    source's words, not a name the answer gave a level, and is left out; a short quoted label
    (nivel "Básico") is not."""
    corpus = " ".join(_words(s) for r in results for s in _strings(r))
    if corpus:
        corpus = f" {corpus} "

        def keep(match: re.Match[str]) -> str:
            quotation = next(g for g in match.groups() if g is not None)
            return " " if _cites(quotation, corpus) else match.group(0)

        text = _QUOTATION.sub(keep, text)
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
# A numbered list of people: "1. Brenda Quispe", "2) Kevin Huamaní", in bold or italics too
# ("1. **Quispe Apaza, Yolanda**", "2) *Ana Ruiz*").
_NUMBERED_PEOPLE = re.compile(
    r"(?m)^\s*\d+[.)]\s+(?:\*{1,2}|_{1,2})?[A-ZÁÉÍÓÚÑ][a-záéíóúñ]+,? [A-ZÁÉÍÓÚÑ]"
)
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


# --- visual blocks -------------------------------------------------------------------------

# Explicit visual or full-list requests in the director's own question (normalized text).
# Ambiguous words ("líneas", "cuadro", "barras", "dona", "torta") require visual framing so
# phrases like "resúmelo en dos líneas" or "¿qué línea de acción sugieres?" do not rescue a block.
_VISUAL_REQUEST = re.compile(
    r"\b(?:"
    r"grafic\w*|visualiz\w*|diagrama\w*|tabla\w*"
    r"|(?:grafico|diagrama)\s+de\s+(?:barras?|lineas?|torta|pastel|dona)"
    r"|en\s+(?:barras?|dona|torta|pastel)"
    r"|cuadro\s+(?:comparativo|resumen|de\s+niveles|de\s+avance|estadistico)"
    r")\b"
)
_CHART_REQUEST = re.compile(
    r"\b(?:"
    r"grafic\w*|visualiz\w*|diagrama\w*"
    r"|(?:grafico|diagrama)\s+de\s+(?:barras?|lineas?|torta|pastel|dona)"
    r"|en\s+(?:barras?|dona|torta|pastel|lineas?)"
    r")\b"
)
_TABLE_REQUEST = re.compile(r"\btablas?\b")
_FULL_LIST_REQUEST = re.compile(
    r"\b(?:lista\s+completa|listado\s+completo|detalle\s+completo|ver\s+todos|"
    r"todos\s+los\s+(?:alumnos|estudiantes|docentes|casos)|ver\s+el\s+detalle|enlace)\b"
)

# Phrases that place a rendered block *above* the text ("se muestra arriba", "el gráfico de arriba",
# "arriba aparece la tabla"). Visual blocks always render BELOW the assistant's text in Mawta.
# Unrelated uses of "arriba" ("arriba del 50%", "hacia arriba") never match.
_WRONG_BLOCK_POS_VERBS = (
    r"(?:se\s+muestra|aparece|est[aá]\s+(?:visible|disponible)|visible|disponible|"
    r"figura|se\s+encuentra|se\s+presenta|se\s+ve|se\s+detalla)"
)
_WRONG_BLOCK_POS_NOUNS = (
    r"(?:gr[aá]fico(?:\s+de\s+(?:barras|l[ií]neas|dona|torta|evoluci[oó]n|variaci[oó]n))?|"
    r"tabla|matriz|cuadro|diagrama|enlace|link|resumen\s+visual|detalle)"
)
_WRONG_POSITION_AFTER = re.compile(
    rf"(\b(?:{_WRONG_BLOCK_POS_VERBS}|"
    rf"{_WRONG_BLOCK_POS_NOUNS}\s+(?:de|que\s+aparece|visible|mostrad[oa]|est[aá]))\s+)"
    r"(arriba)\b(?!\s+(?:de|del)\b)",
    re.IGNORECASE,
)
_WRONG_POSITION_BEFORE = re.compile(
    rf"\b(arriba)(\s+(?:{_WRONG_BLOCK_POS_VERBS}|est[aá]|tienes|puedes\s+ver|ver[aá]s)\s+"
    rf"(?:el|la|un|una)\s+{_WRONG_BLOCK_POS_NOUNS}\b)",
    re.IGNORECASE,
)

# Framing that turns a mention of a chart/table/link into an offer, clarification prompt,
# capability statement or negation rather than a promise that a block is already rendered below.
_NON_PROMISE_PREFIX = re.compile(
    r"\b(?:puedo|podria|podemos|quieres|deseas|prefieres|gustaria|"
    r"si\s+(?:quieres|deseas|me\s+(?:dices|indicas|confirmas|precisas))|"
    r"dime|indicame|confirmame|elige|especifica|"
    r"no\s+(?:hay|se\s+muestra|muestro|tiene|puedo|genero|se\s+genero)|"
    r"sin\s+(?:grafico|tabla|enlace))\b"
)

# Dotted abbreviations ("I.E.", "R.V.M.", "N.°", "p. ej.", "Sr.", "Prof.") that must not split a
# sentence into two fragments and detach a conditional prefix from the rest of its clause.
_ABBREV_DOT = re.compile(
    r"\b(?:p\.\s*ej\.|(?:[A-Za-z]\.){2,}|(?:Sr|Sra|Dr|Dra|Prof|Lic|Mg|Ej|etc|N)\.(?=\s|[°º]))",
    re.IGNORECASE,
)

_BLOCK_NOUN = (
    r"(?:grafico(?:\s+de\s+(?:barras|lineas|dona|torta|evolucion|variacion))?|"
    r"tabla|matriz|cuadro|diagrama|enlace|link|resumen\s+visual)"
)
_PROMISE_PATTERNS = (
    # "el gráfico está visible abajo", "el enlace aparece abajo", "la tabla se muestra debajo"
    rf"\b(?:el|la|este|esta)\s+{_BLOCK_NOUN}\s+(?:esta\s+)?(?:visible|disponible|aparece|"
    r"se\s+muestra|se\s+encuentra|figura|esta)\s+(?:abajo|debajo|a\s+continuacion)\b",
    # "está visible abajo en el gráfico", "aparece abajo en la tabla"
    r"\b(?:esta\s+)?(?:visible|disponible|aparece|se\s+muestra|se\s+encuentra)\s+"
    rf"(?:abajo|debajo)\s+(?:en\s+el|en\s+la|con\s+el)\s+{_BLOCK_NOUN}\b",
    # "el gráfico de abajo", "la tabla que aparece abajo", "el enlace de abajo"
    rf"\b(?:el|la|en\s+el|en\s+la|con\s+el|mediante\s+el)\s+{_BLOCK_NOUN}\s+"
    r"(?:de\s+abajo|que\s+aparece\s+abajo|visible\s+abajo|inferior|adjunt[oa])\b",
    # "puedes verlo en el gráfico", "abajo puedes ver el gráfico", "abajo aparece la tabla"
    rf"\b(?:abajo|debajo)\s+(?:esta|aparece|se\s+muestra|tienes|puedes\s+ver|veras|figura)\s+"
    rf"(?:el|la|un|una)\s+{_BLOCK_NOUN}\b",
    rf"\b(?:puedes\s+ver(?:lo|la)?|lo\s+ves|veras|tienes)\s+(?:en\s+el|en\s+la|con\s+el)\s+{_BLOCK_NOUN}\b",
    # "he generado el gráfico", "te muestro el gráfico", "aquí tienes la tabla"
    rf"\b(?:he\s+generado|te\s+muestro|muestro|adjunto|aqui\s+tienes)\s+(?:el|la|un|una)\s+{_BLOCK_NOUN}\b",
    # "el enlace para abrir la vista completa"
    r"\b(?:el|un)\s+enlace\s+(?:para\s+abrir|hacia\s+la\s+vista|a\s+la\s+vista)\b",
)


def director_requested_visual(question: str) -> bool:
    """Whether the director's question explicitly asks for a chart, table or visual block."""
    return _VISUAL_REQUEST.search(normalize(question)) is not None


def director_requested_table(question: str) -> bool:
    """Whether the director explicitly asked for a standalone table (without asking for a chart)."""
    norm = normalize(question)
    return _TABLE_REQUEST.search(norm) is not None and _CHART_REQUEST.search(norm) is None


def director_requested_full_list(question: str) -> bool:
    """Whether the director's question explicitly asks for a full list, detail or link."""
    return _FULL_LIST_REQUEST.search(normalize(question)) is not None


def wrong_block_position(text: str) -> str | None:
    """The first phrase claiming a visual block appears above the text ("se muestra arriba",
    "el gráfico de arriba"), or None. Unrelated uses ("arriba del 50%", "hacia arriba") are
    ignored."""
    for pattern in (_WRONG_POSITION_AFTER, _WRONG_POSITION_BEFORE):
        m = pattern.search(text)
        if m:
            return m.group(0)
    return None


def _replace_arriba(word: str) -> str:
    if word.isupper():
        return "ABAJO"
    if word[0].isupper():
        return "Abajo"
    return "abajo"


def fix_block_position(text: str) -> str:
    """Deterministically rewrite block-position phrases from 'arriba' to 'abajo' while leaving
    unrelated uses of 'arriba' untouched."""
    fixed = _WRONG_POSITION_AFTER.sub(lambda m: f"{m.group(1)}{_replace_arriba(m.group(2))}", text)
    return _WRONG_POSITION_BEFORE.sub(lambda m: f"{_replace_arriba(m.group(1))}{m.group(2)}", fixed)


def _split_sentences(text: str) -> list[str]:
    """Split text into sentences without breaking on dotted abbreviations like I.E. or R.V.M."""
    masked = _ABBREV_DOT.sub(lambda m: m.group(0).replace(".", "\u0000"), text.strip())
    return [part.replace("\u0000", ".").strip() for part in re.split(r"(?<=[.!?])\s+|\n+", masked)]


def promises_visual_block(text: str) -> str | None:
    """The first affirmative phrase claiming a chart, table, matrix or link is shown below, or
    None. Interrogative sentences, clarifications ("Dime el grado y te muestro el gráfico") and
    offers ("¿Quieres que muestre un gráfico?", "Puedo generar gráficos…", "Si quieres…") are
    not promises."""
    for sentence in _split_sentences(text):
        if not sentence or sentence.endswith("?") or sentence.startswith("¿"):
            continue
        norm = normalize(sentence)
        if _NON_PROMISE_PREFIX.search(norm):
            continue
        for pattern in _PROMISE_PATTERNS:
            m = re.search(pattern, norm)
            if m:
                return m.group(0)
    return None
