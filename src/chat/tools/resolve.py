"""How the director's words become the school's own periods, grades, sections, áreas and
students (glossary): "este trimestre", "los de primero", "1A", "mate", "Brenda Quispe".

Everything is resolved against the active academic year of the school in the session, read from
chat_api. Nothing matches → the valid options; several match → the candidates. Either way the
tool answers with Clarify and the model asks the director.
"""

import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, date, datetime
from difflib import SequenceMatcher, get_close_matches
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import ColumnElement, Table, select
from sqlalchemy.ext.asyncio import AsyncConnection

from chat.tools.base import Clarify, NoData, fetch_rows
from mawta_schema import api_views as v

DEFAULT_TIMEZONE = "America/Lima"

ORDINALS = {
    "primero": 1, "primer": 1, "primera": 1, "segundo": 2, "segunda": 2, "tercero": 3,
    "tercer": 3, "tercera": 3, "cuarto": 4, "cuarta": 4, "quinto": 5, "quinta": 5,
    "sexto": 6, "sexta": 6,
}  # fmt: skip
ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6}
CURRENT_WORDS = ("actual", "este", "esta", "ahora", "en curso")
LAST_CLOSED_WORDS = ("ultimo cerrado", "ultimo", "anterior", "pasado")
# Common short names of the áreas; anything else is matched against the school's own names.
AREA_ALIASES = {
    "mate": "MAT", "matematica": "MAT", "matematicas": "MAT",
    "comu": "COM", "comunicacion": "COM", "lenguaje": "COM",
    "ingles": "ING",
    "sociales": "CCSS", "historia": "CCSS", "ciencias sociales": "CCSS",
    "ciencia": "CYT", "ciencias": "CYT", "cta": "CYT", "ciencia y tecnologia": "CYT",
    "arte": "ARTE", "artes": "ARTE",
    "religion": "ER",
    "educacion fisica": "EF", "deporte": "EF", "fisica": "EF",
    "civica": "DPCC", "ciudadania": "DPCC", "persona": "DPCC", "dpcc": "DPCC",
    "trabajo": "EPT", "ept": "EPT",
}  # fmt: skip


def norm(text: str) -> str:
    """Lowercase, no accents, single spaces: how every comparison is made."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    plain = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    plain = plain.replace("°", " ").replace("º", " ")
    return " ".join(plain.split())


def tokens(text: str) -> list[str]:
    return re.findall(r"[a-z]+|\d+", norm(text))


def number_in(text: str, roman: bool = True) -> int | None:
    """The first number the text names: "2", "segundo", "ii", "t-2", "1ro"."""
    for tok in tokens(text):
        if tok.isdigit():
            return int(tok)
        if tok in ORDINALS:
            return ORDINALS[tok]
        if roman and tok in ROMAN:
            return ROMAN[tok]
    return None


# --- periods --------------------------------------------------------------------------------


async def school_today(conn: AsyncConnection) -> date:
    """Today's local calendar date in the school's configured timezone."""
    rows = await fetch_rows(conn, select(v.school.c.timezone))
    tz_name = rows[0]["timezone"] if rows and rows[0]["timezone"] else DEFAULT_TIMEZONE
    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        tz = ZoneInfo(DEFAULT_TIMEZONE)
    return datetime.now(UTC).astimezone(tz).date()


async def terms(conn: AsyncConnection) -> list[dict[str, Any]]:
    t = v.terms.c
    return await fetch_rows(
        conn,
        select(
            t.id,
            t.academic_year,
            t.sequence,
            t.name,
            t.short_name,
            t.starts_on,
            t.ends_on,
            t.status,
            t.is_current,
            t.has_levels,
            t.grades_due_on,
            t.closed_at,
        )  # fmt: skip
        .where(t.academic_year_status == "active")
        .order_by(t.sequence),
    )


def label(term: dict[str, Any]) -> str:
    return term["short_name"] or term["name"]


def last_with_levels(all_terms: list[dict[str, Any]]) -> dict[str, Any] | None:
    with_levels = [t for t in all_terms if t["has_levels"]]
    return with_levels[-1] if with_levels else None


def with_levels(
    all_terms: list[dict[str, Any]], term: dict[str, Any]
) -> tuple[dict[str, Any] | None, str | None]:
    """The period whose levels a tool reports, and a note when it is not the one asked for.

    The period in progress has no levels yet (they are asserted when it closes). A tool asked
    for it ("actual", or a model that fills the period nobody named) reports the last period
    with levels instead and says so, rather than answering that there is no data. None when no
    period has levels at all."""
    if term["has_levels"]:
        return term, None
    fallback = last_with_levels(all_terms)
    if fallback is None:
        return None, None
    return fallback, (
        f"{term['name']} todavía no tiene niveles de logro (los docentes los registran al "
        f"cerrar el periodo); estos datos son de {fallback['name']}. Díselo así al director."
    )


def _option(term: dict[str, Any]) -> str:
    """How a period is offered to the director: "T-II (Segundo Trimestre)"."""
    return label(term) if label(term) == term["name"] else f"{label(term)} ({term['name']})"


# What joins several periods in one text: "T-I y T-II", "1, 2", "primer y segundo trimestre".
_PERIOD_SPLIT = re.compile(r"\s*(?:,|;|\by\b|\be\b)\s*", re.IGNORECASE)


def _period_parts(text: str) -> list[str]:
    return [p for p in _PERIOD_SPLIT.split(text) if p.strip()] or [text]


def _periods_named(all_terms: list[dict[str, Any]], text: str) -> list[dict[str, Any]]:
    """Every distinct period the text names, in order: each part of it ("T-I y T-II") and each
    number that is a period's sequence ("T-I o T-II", "del primero al tercero")."""
    found: dict[Any, dict[str, Any]] = {}
    parts = _period_parts(text)
    if len(parts) > 1:
        for part in parts:
            try:
                term = _resolve_one_term(all_terms, part, [])
            except Clarify:
                continue
            found.setdefault(term["id"], term)
    numbers = {n for tok in tokens(text) if (n := number_in(tok)) is not None}
    for x in all_terms:
        if x["sequence"] in numbers:
            found.setdefault(x["id"], x)
    return sorted(found.values(), key=lambda x: x["sequence"])


def _resolve_one_term(
    all_terms: list[dict[str, Any]], text: str, options: list[str]
) -> dict[str, Any]:
    """The one period a text names, read the way the director writes it."""
    t = norm(text)
    if any(w in t for w in LAST_CLOSED_WORDS) and number_in(t) is None:
        closed = [x for x in all_terms if x["status"] in ("closed", "archived")]
        if closed:
            return closed[-1]
        raise Clarify("Todavía no hay periodos cerrados en el año activo.", options)
    if any(t.startswith(w) or f" {w} " in f" {t} " for w in CURRENT_WORDS) and number_in(t) is None:
        current = [x for x in all_terms if x["is_current"]]
        if current:
            return current[0]
        raise Clarify("Hoy no cae dentro de ningún periodo del año activo.", options)
    for x in all_terms:
        if t in (norm(x["short_name"] or ""), norm(x["name"])):
            return x
    n = number_in(t)
    if n is not None:
        for x in all_terms:
            if x["sequence"] == n:
                return x
    raise Clarify(f'No encontré el periodo "{text}" en el año activo.', options)


def resolve_term(all_terms: list[dict[str, Any]], text: str | None) -> dict[str, Any]:
    """A period of the active year. Without text: the last one with levels (levels are asserted
    when a period closes, so the one in progress usually has none). A text that names several
    periods asks which: a tool that reads one period never keeps the first silently."""
    if not all_terms:
        raise NoData("El colegio no tiene periodos registrados en el año activo.")
    options = [_option(t) for t in all_terms]
    if not text or not text.strip():
        term = last_with_levels(all_terms)
        if term is None:
            raise NoData(
                "Ningún periodo del año activo tiene todavía niveles de logro: los docentes los "
                "registran al cerrar cada periodo."
            )
        return term
    t = norm(text)
    for x in all_terms:
        if t in (norm(x["short_name"] or ""), norm(x["name"])):
            return x
    named = _periods_named(all_terms, text)
    if len(named) > 1:
        raise Clarify(f'"{text}" nombra más de un periodo. ¿Cuál?', [_option(x) for x in named])
    return _resolve_one_term(all_terms, text, options)


def resolve_periods(all_terms: list[dict[str, Any]], text: str) -> list[dict[str, Any]]:
    """One or several periods ("T-I y T-II", "1, 2"), for the tools that read several: each part
    as resolve_term reads it, without repeats, in the order of the year."""
    out: dict[Any, dict[str, Any]] = {}
    for part in _period_parts(text):
        term = resolve_term(all_terms, part)
        out.setdefault(term["id"], term)
    return sorted(out.values(), key=lambda x: x["sequence"])


def resolve_active_term(all_terms: list[dict[str, Any]], text: str | None) -> dict[str, Any]:
    """A period of the active year, defaulting to the current one (for planning, assessments
    and attendance, which happen during the period in progress)."""
    if not all_terms:
        raise NoData("El colegio no tiene periodos registrados en el año activo.")
    if text and text.strip():
        return resolve_term(all_terms, text)
    current = [x for x in all_terms if x["is_current"]]
    return current[0] if current else all_terms[-1]


# --- grades and sections --------------------------------------------------------------------


async def sections(conn: AsyncConnection) -> list[dict[str, Any]]:
    s = v.sections.c
    rows = await fetch_rows(
        conn,
        select(s.id, s.grade, s.grade_long, s.stage, s.section, s.name, s.shift).where(
            s.academic_year_status == "active", s.status == "active"
        ),
    )
    # The view has no grade ordinal: by stage, then the grade's number, then the letter.
    rows.sort(key=lambda r: (STAGES.get(r["stage"], 9), grade_position(r) or 99, r["section"]))
    return rows


STAGES = {"inicial": 0, "primaria": 1, "secundaria": 2}


def grade_position(row: dict[str, Any]) -> int | None:
    """1 for "1ro" / "Primero de Secundaria": the grade's number inside its stage."""
    return number_in(row["grade"] or "", roman=False) or number_in(row["grade_long"] or "")


@dataclass(frozen=True)
class Grade:
    grade_long: str
    stage: str | None
    position: int | None


def grades_of(all_sections: list[dict[str, Any]]) -> list[Grade]:
    seen: dict[str, Grade] = {}
    for s in all_sections:
        if s["grade_long"] not in seen:
            seen[s["grade_long"]] = Grade(s["grade_long"], s["stage"], grade_position(s))
    return list(seen.values())


def resolve_grade(all_sections: list[dict[str, Any]], text: str) -> Grade:
    """ "primero", "1ro", "1° de secundaria", "primero de primaria"."""
    grades = grades_of(all_sections)
    options = [g.grade_long for g in grades]
    t = norm(text)
    exact = [g for g in grades if norm(g.grade_long) == t]
    if exact:
        return exact[0]
    numbers = {n for tok in tokens(t) if (n := number_in(tok, roman=False)) is not None}
    candidates = [g for g in grades if g.position in numbers]
    for stage in ("secundaria", "primaria", "inicial"):
        if stage in t:
            candidates = [g for g in candidates if g.stage and norm(g.stage) == stage]
    if len(numbers) > 1:
        # "1ro y 2do" names two grades, and a tool reads one: ask instead of keeping the first.
        raise Clarify(f'"{text}" nombra más de un grado. ¿Cuál?',
                      [g.grade_long for g in candidates] or options)  # fmt: skip
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        raise Clarify(f'"{text}" coincide con varios grados. ¿Cuál?',
                      [g.grade_long for g in candidates])  # fmt: skip
    raise Clarify(f'No encontré el grado "{text}" en el año activo.', options)


def resolve_section(
    all_sections: list[dict[str, Any]], text: str, grade: Grade | None = None
) -> dict[str, Any]:
    """ "A", "1A", "1ro A", "sección B", "primero B", "1B de secundaria"."""
    pool = [s for s in all_sections if grade is None or s["grade_long"] == grade.grade_long]
    options = [f"{s['name']} ({s['grade_long']})" for s in all_sections]
    t = norm(text)
    for s in pool:
        if t == norm(s["name"] or ""):
            return s
    # A school with primaria and secundaria has a "1B" in each: the stage the text names decides.
    for stage in ("secundaria", "primaria", "inicial"):
        if stage in t:
            pool = [s for s in pool if s["stage"] and norm(s["stage"]) == stage]
    letters = [tok for tok in tokens(t) if len(tok) == 1 and tok.isalpha()]
    n = number_in(t, roman=False)
    candidates = [
        s for s in pool
        if letters and norm(s["section"]) == letters[-1]
        and (n is None or grade_position(s) == n)
    ]  # fmt: skip
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        raise Clarify(f'"{text}" coincide con varias secciones. ¿Cuál?',
                      [f"{s['name']} ({s['grade_long']})" for s in candidates])  # fmt: skip
    raise Clarify(f'No encontré la sección "{text}" en el año activo.', options)


# --- áreas ------------------------------------------------------------------------------------


async def areas(conn: AsyncConnection) -> list[dict[str, Any]]:
    c = v.competencies.c
    return await fetch_rows(
        conn,
        select(c.subject_code, c.subject_name, c.subject_order)
        .distinct()
        .order_by(c.subject_order, c.subject_code),
    )


def resolve_area(all_areas: list[dict[str, Any]], text: str) -> dict[str, Any]:
    """ "MAT", "matemática", "mate", "comu", "ciencias sociales"."""
    options = [a["subject_name"] for a in all_areas]
    t = norm(text)
    by_code = {norm(a["subject_code"]): a for a in all_areas}
    if t in by_code:
        return by_code[t]
    for a in all_areas:
        if t == norm(a["subject_name"]):
            return a
    alias = AREA_ALIASES.get(t)
    if alias and norm(alias) in by_code:
        return by_code[norm(alias)]
    candidates = [a for a in all_areas if len(t) >= 4 and t in norm(a["subject_name"])]
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        raise Clarify(f'"{text}" coincide con varias áreas. ¿Cuál?',
                      [a["subject_name"] for a in candidates])  # fmt: skip
    raise Clarify(f'No encontré el área "{text}".', options)


# --- students ---------------------------------------------------------------------------------


async def resolve_student(conn: AsyncConnection, text: str) -> dict[str, Any]:
    """A student of the active year by name and surnames, in any order, accents ignored. Every
    word written must start a word of the student's name."""
    s = v.students.c
    rows = await fetch_rows(
        conn,
        select(
            s.student_id,
            s.full_name,
            s.given_name,
            s.preferred_name,
            s.paternal_surname,
            s.maternal_surname,
            s.section_id,
            s.section_name,
            s.grade_long,
            s.joined_on,
            s.left_on,
            s.inclusion_support,
        )  # fmt: skip
        .where(s.academic_year_status == "active")
        .order_by(
            s.left_on.is_not(None),
            s.section_name,
            s.paternal_surname,
            s.maternal_surname,
            s.given_name,
        ),  # fmt: skip
    )
    wanted = [tok for tok in tokens(text) if len(tok) >= 2]
    if not wanted:
        raise Clarify("¿De qué alumno? Escribe su nombre o sus apellidos.", [])

    def matches(r: dict[str, Any]) -> bool:
        parts = tokens(
            " ".join(
                p or ""
                for p in (
                    r["given_name"],
                    r["preferred_name"],
                    r["paternal_surname"],
                    r["maternal_surname"],
                )  # fmt: skip
            )
        )
        return all(any(p.startswith(w) for p in parts) for w in wanted)

    found = [r for r in rows if matches(r)]
    unique: dict[Any, dict[str, Any]] = {}
    for r in found:  # one row per student: the current membership first
        unique.setdefault(r["student_id"], r)
    if len(unique) == 1:
        return next(iter(unique.values()))
    if len(unique) > 1:
        raise Clarify(f'Hay varios alumnos que coinciden con "{text}". ¿Cuál?',
                      [f"{r['full_name']} ({r['section_name']})" for r in unique.values()])  # fmt: skip
    raise Clarify(f'No encontré a ningún alumno "{text}" en el año activo.', [])


# --- teachers ---------------------------------------------------------------------------------

_TEACHER_PREFIXES = frozenset(
    {"prof", "profe", "profesor", "profesora", "docente", "maestro", "maestra", "lic", "mg", "miss"}
)
DOCENTE_HINT = "Teacher name or surname, only when the director named one. Empty = every teacher."


# A teacher the text does not name: at most this many options, so the model can name them all.
MAX_TEACHER_OPTIONS = 8


def closest_teachers(names: list[str], wanted: list[str]) -> list[str]:
    """The teachers whose full name, or one of whose names or surnames, is close to the words
    written (a typo, a missing accent): at most MAX_TEACHER_OPTIONS, the closest first, then
    alphabetical. Empty when nothing is close."""
    query = " ".join(wanted)
    plain = {name: " ".join(tokens(name)) for name in names}
    by_word: dict[str, list[str]] = {}
    for name in names:
        for word in tokens(name):
            by_word.setdefault(word, []).append(name)
    scores: dict[str, float] = {}

    def keep(name: str, a: str, b: str) -> None:
        scores[name] = max(scores.get(name, 0.0), SequenceMatcher(None, a, b).ratio())

    full_names = list(dict.fromkeys(plain.values()))
    for match in get_close_matches(query, full_names, n=MAX_TEACHER_OPTIONS, cutoff=0.6):
        for name in names:
            if plain[name] == match:
                keep(name, query, match)
    for w in wanted:
        for match in get_close_matches(w, list(by_word), n=MAX_TEACHER_OPTIONS, cutoff=0.75):
            for name in by_word[match]:
                keep(name, w, match)
    ranked = sorted(scores, key=lambda name: (-scores[name], plain[name], name))
    return ranked[:MAX_TEACHER_OPTIONS]


async def resolve_teacher(conn: AsyncConnection, text: str) -> dict[str, Any]:
    """A teacher by name or surname, in any order, accents ignored. Common titles ("profesor",
    "docente") are ignored when another word is present. A name that matches nobody gets the
    closest teachers as options, never the whole staff."""
    t = v.teacher_activity.c
    rows = await fetch_rows(
        conn,
        select(t.teacher_id, t.teacher, t.title, t.status, t.classes_count, t.subjects).order_by(
            t.teacher
        ),
    )
    names = [r["teacher"] for r in rows if r["status"] == "active" and r["teacher"]] or [
        r["teacher"] for r in rows if r["teacher"]
    ]
    raw_tokens = [tok for tok in tokens(text) if len(tok) >= 2]
    stripped = [tok for tok in raw_tokens if tok not in _TEACHER_PREFIXES]
    wanted = stripped or raw_tokens
    if not wanted:
        raise Clarify("¿De qué docente? Escribe su nombre o apellido.", [])

    def matches(r: dict[str, Any]) -> bool:
        parts = tokens(r["teacher"] or "")
        return all(any(p.startswith(w) for p in parts) for w in wanted)

    found = [r for r in rows if matches(r)]
    if len(found) > 1:
        active = [r for r in found if r["status"] == "active"]
        if len(active) == 1:
            return active[0]
        raise Clarify(
            f'Hay varios docentes que coinciden con "{text}". ¿Cuál?',
            [r["teacher"] for r in found],
        )
    if len(found) == 1:
        return found[0]
    close = closest_teachers(names, wanted)
    if close:
        raise Clarify(
            f'No encontré a ningún docente "{text}". Estos son los nombres más parecidos: '
            "nómbralos y pregunta al director a cuál se refiere.",
            close,
        )
    first = sorted(names, key=lambda name: (" ".join(tokens(name)), name))[:MAX_TEACHER_OPTIONS]
    raise Clarify(no_close_teacher_message(text, len(first), len(names)), first)


def no_close_teacher_message(text: str, shown: int, total: int) -> str:
    """The clarification when no teacher's name is close to the text. It carries the count of the
    teachers left out, so the model copies it instead of subtracting."""
    rest = total - shown
    return (
        f'No encontré a ningún docente "{text}" ni un nombre parecido. Estos son los primeros '
        f"{shown} de {total} docentes en orden alfabético, no los más parecidos"
        + (f" (quedan {rest} más)" if rest > 0 else "")
        + ": pregunta al director el nombre o apellido correcto."
    )


# --- the common filters ---------------------------------------------------------------------


@dataclass
class Scope:
    """The grade, section and área a question narrows to, and how to say it."""

    grade: Grade | None = None
    section: dict[str, Any] | None = None
    area: dict[str, Any] | None = None

    def where(self, view: Table) -> list[ColumnElement[bool]]:
        """Conditions on a chat_api view with grade_long, section_id and subject_code."""
        out: list[ColumnElement[bool]] = []
        if self.grade is not None:
            out.append(view.c.grade_long == self.grade.grade_long)
        if self.section is not None:
            out.append(view.c.section_id == self.section["id"])
        if self.area is not None:
            out.append(view.c.subject_code == self.area["subject_code"])
        return out

    def describe(self) -> str:
        parts: list[str] = []
        if self.section is not None:
            parts.append(f"{self.section['name']} ({self.section['grade_long']})")
        elif self.grade is not None:
            parts.append(self.grade.grade_long)
        if self.area is not None:
            parts.append(self.area["subject_name"])
        return ", ".join(parts) if parts else "todo el colegio"


# The examples must not match the bank's questions: models copy them into their arguments, and
# "1ro B de secundaria" here once turned every bare "1B" into secundaria.
GRADO_HINT = (
    "Grade, only when the director named one, exactly as they wrote it: with its stage if they "
    'said it ("cuarto de primaria"), without one if they did not. Never drop a stage they named, '
    "and never add one they did not: the tool asks which. Empty = the whole school; do not fill "
    "it otherwise."
)
SECCION_HINT = (
    "Section, only when the director named one, exactly as they wrote it: with its grade and "
    'stage if they said them ("cuarto A de primaria"). Never drop what they named, and never add '
    "a stage they did not: the tool asks which. Empty = every section; do not fill it otherwise."
)

_STAGE_WORDS = ("secund", "primar", "inicial")
_STAGE_SHORT = ("sec", "secu", "prim")
_STAGE_IN_ARG = re.compile(r"\b(?:de\s+)?(?:secundaria|primaria|inicial)\b", re.IGNORECASE)


def stage_named(said: str) -> bool:
    """Whether the director's own words name a stage: "secundaria", "de prim", "1ro sec".
    "sección" is not "sec": a short form counts only as a whole word."""
    return any(
        tok.startswith(_STAGE_WORDS) or tok in _STAGE_SHORT for tok in tokens(said)
    )  # fmt: skip


def drop_unsaid_stage(args: Any, said: str) -> Any:
    """The grado and seccion arguments without a stage the director never named. The school has
    a "1ro B" in primaria and in secundaria: a model that adds "de secundaria" to a bare "1B"
    answers for one of them, while the bare text makes the tool offer both and the chat ask."""
    if not isinstance(args, dict) or stage_named(said):
        return args
    out: dict[str, Any] = dict(args)  # pyright: ignore[reportUnknownArgumentType]
    for key in ("grado", "seccion"):
        value = out.get(key)
        if isinstance(value, str) and _STAGE_IN_ARG.search(value):
            out[key] = " ".join(_STAGE_IN_ARG.sub(" ", value).split())
    return out


# The Spanish conjunctions that join two grades: "1ro y 2do", "primero o segundo", "1ro u 8vo".
_CONJUNCTIONS = ("y", "e", "o", "u")


def _names_a_grade(tok: str) -> bool:
    """A token that names a grade's number: "2", "segundo", "ii"."""
    return tok.isdigit() or tok in ORDINALS or tok in ROMAN


def names_a_section(text: str) -> bool:
    """ "1B de secundaria", "1ro B", "5to E": a grade text that carries a section letter. Any
    one letter is a section, because a school names its sections freely, except a conjunction
    followed by another grade: "1ro y 2do de secundaria" names two grades, not section Y."""
    toks = tokens(text)
    return any(
        len(tok) == 1 and tok.isalpha()
        and not (tok in _CONJUNCTIONS and i + 1 < len(toks) and _names_a_grade(toks[i + 1]))
        for i, tok in enumerate(toks)
    )  # fmt: skip


async def resolve_scope(
    conn: AsyncConnection,
    grado: str | None = None,
    seccion: str | None = None,
    area: str | None = None,
) -> Scope:
    scope = Scope()
    if grado and not seccion and names_a_section(grado):
        # "1B de secundaria" sent as a grade is a section: read it as one, not as the whole grade.
        grado, seccion = None, grado
    if grado or seccion:
        all_sections = await sections(conn)
        if grado:
            scope.grade = resolve_grade(all_sections, grado)
        if seccion:
            scope.section = resolve_section(all_sections, seccion, scope.grade)
    if area:
        scope.area = resolve_area(await areas(conn), area)
    return scope
