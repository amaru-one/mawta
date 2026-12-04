"""buscar_en_notas_de_voz: what teachers say in their voice notes, by meaning and by words.

Retrieval for the chat's answer (RAG through a tool): the model calls it when the director asks
about a topic ("¿de qué alumnos se dice que se distraen?") or where a student is mentioned in
other students' notes. It is not for "everything about one student": notas_de_voz_docentes
returns all of a student's notes, while this tool returns only the closest ones, so it never
counts.

The search is hybrid over chat_api.voice_note_passages, after the filters (student, mentioned
student, grade/section, área, teacher, periods):
- by meaning: the cosine distance between the question's vector and each note's vector, computed
  from its redacted transcript (names replaced), when the chat has an embeddings model and the
  note has a current vector of it;
- by words: Spanish full-text over the original transcript, so a note still waiting for its name
  sweep (no vector yet) is found too.
Both rankings are fused with Reciprocal Rank Fusion. The director reads the original transcript,
names included; the redacted one only ever becomes a vector.

The question is embedded the same way: every word of it that is part of an active student's name
becomes [ESTUDIANTE] first, so no student's name reaches the embeddings provider and the question
is compared with name-free vectors. The search by words uses the question as written.
"""

import re
from typing import Any

from sqlalchemy import Text, cast, exists, func, literal_column, select
from sqlalchemy.dialects.postgresql import TSQUERY
from sqlalchemy.ext.asyncio import AsyncConnection

from agent.llm import LLMError
from chat.tools import blocks, resolve
from chat.tools.base import (
    MOSTRAR_BLOQUE,
    Args,
    Clarify,
    Param,
    Tool,
    ToolDeps,
    ToolOutcome,
    fetch_rows,
    shown,
)
from mawta_schema import api_views as v

DEFAULT_LIMIT = 20
MAX_LIMIT = 40
CANDIDATES = 50  # per ranking, before the fusion
RRF_K = 60  # the usual Reciprocal Rank Fusion constant

RULE = (
    "Son las notas de voz más parecidas a la consulta, no todas: no sirven para contar ni para "
    "decir que algo no ocurre. Para todo lo que se dijo de un alumno usa notas_de_voz_docentes. "
    "Cada nota es lo que dijo un docente: atribúyela a ese docente y no juzgues al alumno. Las "
    "notas descartadas por ser de otro alumno nunca aparecen; las marcadas pendiente_barrido aún "
    "no tienen confirmado a qué alumno pertenecen. «menciona» solo encuentra compañeros de la "
    "misma sección que el barrido de nombres reconoció."
)

# The same expression as the GIN index on voice_notes.transcript, so the planner can use it.
_SPANISH = literal_column("'spanish'::regconfig")

_PERIOD_SPLIT = re.compile(r"\s*(?:,|;|\by\b|\be\b)\s*", re.IGNORECASE)


def _resolve_periods(all_terms: list[dict[str, Any]], text: str) -> list[dict[str, Any]]:
    """One or several periods ("T-I y T-II", "1, 2"); each one as resolve_term reads it."""
    parts = [p for p in _PERIOD_SPLIT.split(text) if p.strip()] or [text]
    out: list[dict[str, Any]] = []
    for part in parts:
        term = resolve.resolve_term(all_terms, part)
        if term["id"] not in {t["id"] for t in out}:
            out.append(term)
    return sorted(out, key=lambda t: t["sequence"])


TOKEN_STUDENT = "[ESTUDIANTE]"
_WORD = re.compile(r"[^\W\d_]+")  # letters only, accents included


def redact_names(text: str, names: set[str]) -> str:
    """The text with every word that is part of a student's name replaced by [ESTUDIANTE]; a
    sequence of such words ("Mateo Quispe Rojas") becomes one. `names` holds the name parts as
    resolve.tokens() writes them (lowercase, no accents). Words of one letter are never names.
    Over-redaction is accepted: a surname that is also a common word ("Paz") goes too."""

    out: list[str] = []
    last = 0
    after_name = False
    for word in _WORD.finditer(text):
        gap = text[last : word.start()]
        if len(word.group()) >= 2 and resolve.norm(word.group()) in names:
            # Only spaces since the previous name: the same person, one token.
            if not (after_name and gap.isspace()):
                out.append(gap + TOKEN_STUDENT)
            after_name = True
        else:
            out.append(gap + word.group())
            after_name = False
        last = word.end()
    out.append(text[last:])
    return "".join(out)


async def _student_name_parts(conn: AsyncConnection) -> set[str]:
    """Every part of every active student's name, as resolve.tokens() writes it: the same students
    and the same normalisation resolve.resolve_student reads."""
    s = v.students.c
    rows = await fetch_rows(
        conn,
        select(s.given_name, s.preferred_name, s.paternal_surname, s.maternal_surname)
        .where(s.academic_year_status == "active")
        .distinct(),
    )
    parts: set[str] = set()
    for r in rows:
        for value in r.values():
            parts.update(resolve.tokens(value or ""))
    return parts


def _or_query(consulta: str) -> Any:
    """The question's words as an OR tsquery: a note that says some of them ranks, one that says
    more ranks higher (plainto_tsquery would demand all of them)."""
    plain = func.plainto_tsquery(_SPANISH, consulta)
    # Cast, not to_tsquery: the lexemes are already stemmed, and stemming them again changes
    # them ("distra" would become "distr" and match nothing).
    return cast(func.replace(cast(plain, Text), "&", "|"), TSQUERY)


async def _vector_ranking(
    conn: AsyncConnection, conds: list[Any], query_vector: list[float], model: str
) -> list[Any]:
    P = v.voice_note_passages.c
    rows = await fetch_rows(
        conn,
        select(P.voice_note_id)
        .where(*conds, P.embedding.is_not(None), P.embedding_model == model)
        .order_by(P.embedding.cosine_distance(query_vector), P.voice_note_id)
        .limit(CANDIDATES),
    )
    return [r["voice_note_id"] for r in rows]


async def _text_ranking(conn: AsyncConnection, conds: list[Any], consulta: str) -> list[Any]:
    P = v.voice_note_passages.c
    doc = func.to_tsvector(_SPANISH, P.transcript)
    query = _or_query(consulta)
    rows = await fetch_rows(
        conn,
        select(P.voice_note_id)
        .where(*conds, doc.op("@@")(query))
        .order_by(func.ts_rank(doc, query).desc(), P.recorded_at.desc())
        .limit(CANDIDATES),
    )
    return [r["voice_note_id"] for r in rows]


def fuse(*rankings: list[Any], limit: int) -> list[Any]:
    """Reciprocal Rank Fusion: each ranking adds 1 / (RRF_K + position) to a note's score."""
    score: dict[Any, float] = {}
    for ranking in rankings:
        for position, note_id in enumerate(ranking, start=1):
            score[note_id] = score.get(note_id, 0.0) + 1.0 / (RRF_K + position)
    ordered = sorted(score.items(), key=lambda kv: (-kv[1], str(kv[0])))
    return [note_id for note_id, _ in ordered[:limit]]


async def run_with_deps(conn: AsyncConnection, args: Args, deps: ToolDeps) -> ToolOutcome:
    consulta = (args.get("consulta") or "").strip()
    limite = int(args.get("limite") or DEFAULT_LIMIT)
    if limite < 1:
        return Clarify(
            "El parámetro limite debe ser un número entero mayor que cero.", []
        ).outcome()
    limite = min(limite, MAX_LIMIT)

    try:
        periods = (
            _resolve_periods(await resolve.terms(conn), args["periodo"])
            if args.get("periodo")
            else []
        )
        student = (
            await resolve.resolve_student(conn, args["alumno"]) if args.get("alumno") else None
        )
        mentioned = (
            await resolve.resolve_student(conn, args["menciona"]) if args.get("menciona") else None
        )
        teacher = (
            await resolve.resolve_teacher(conn, args["docente"]) if args.get("docente") else None
        )
        scope = await resolve.resolve_scope(
            conn, args.get("grado"), args.get("seccion"), args.get("area")
        )
    except Clarify as c:
        return c.outcome()

    if not consulta and student is None and mentioned is None:
        return Clarify(
            "¿Qué tema buscas en las notas de voz? Escribe la consulta, o un alumno o a quién "
            "mencionan.",
            [],
        ).outcome()

    P = v.voice_note_passages.c
    M = v.voice_note_mentions.c
    conds: list[Any] = [P.academic_year_status == "active", *scope.where(v.voice_note_passages)]
    if periods:
        conds.append(P.term_id.in_([t["id"] for t in periods]))
    if student is not None:
        conds.append(P.student_id == student["student_id"])
    if teacher is not None:
        conds.append(P.teacher_id == teacher["teacher_id"])
    if mentioned is not None:
        conds.append(
            exists().where(
                M.voice_note_id == P.voice_note_id,
                M.mentioned_student_id == mentioned["student_id"],
            )
        )

    avisos: list[str] = []
    if consulta:
        rankings = [await _text_ranking(conn, conds, consulta)]
        mode = "texto"
        if deps.embedder is None:
            avisos.append(
                "La búsqueda por significado no está configurada (EMBEDDING_MODEL): estos "
                "resultados vienen solo de las palabras de la consulta."
            )
        else:
            # Names out before the question leaves for the embeddings model.
            query_text = redact_names(consulta, await _student_name_parts(conn))
            try:
                [query_vector] = await deps.embedder.embed([query_text], query=True)
            except LLMError:
                avisos.append(
                    "El modelo de búsqueda por significado no respondió: estos resultados vienen "
                    "solo de las palabras de la consulta."
                )
            else:
                rankings.insert(
                    0, await _vector_ranking(conn, conds, query_vector, deps.embedder.name)
                )
                mode = "significado y texto"
        ids = fuse(*rankings, limit=limite)
    else:
        mode = "por fecha"
        recent = await fetch_rows(
            conn,
            select(P.voice_note_id)
            .where(*conds)
            .order_by(P.recorded_at.desc(), P.voice_note_id)
            .limit(limite),
        )
        ids = [r["voice_note_id"] for r in recent]

    period_label = " y ".join(resolve.label(t) for t in periods) if periods else "año activo"
    alcance_parts: list[str] = []
    if student is not None:
        alcance_parts.append(f"notas de {student['full_name']}")
    if mentioned is not None:
        alcance_parts.append(f"que mencionan a {mentioned['full_name']}")
    if teacher is not None:
        alcance_parts.append(f"de {teacher['teacher']}")
    if scope.grade is not None or scope.section is not None or scope.area is not None:
        alcance_parts.append(scope.describe())
    alcance = " · ".join(alcance_parts) if alcance_parts else "todo el colegio"

    base: dict[str, Any] = {"consulta": consulta, "periodo": period_label, "alcance": alcance}
    if not ids:
        return ToolOutcome(
            result={
                **base,
                "sin_datos": f"No encontré notas de voz sobre «{consulta or alcance}» en "
                f"{period_label} ({alcance}).",
                **({"avisos": avisos} if avisos else {}),
            }
        )

    rank = {note_id: i for i, note_id in enumerate(ids, start=1)}
    notes = await fetch_rows(
        conn,
        select(
            P.voice_note_id,
            P.term_sequence,
            P.term_name,
            P.term_short_name,
            P.recorded_at,
            P.teacher,
            P.full_name,
            P.section_name,
            P.subject_name,
            P.attribution_status,
            P.transcript,
        ).where(P.voice_note_id.in_(ids)),
    )
    notes.sort(key=lambda n: (n["term_sequence"] or 0, n["recorded_at"], rank[n["voice_note_id"]]))
    rows = [
        {
            "periodo": n["term_short_name"] or n["term_name"] or "sin periodo",
            "fecha": n["recorded_at"].date().isoformat(),
            "docente": n["teacher"],
            "alumno": n["full_name"],
            "seccion": n["section_name"],
            "area": n["subject_name"],
            "relevancia": rank[n["voice_note_id"]],
            "pendiente_barrido": n["attribution_status"] == "pending",
            "transcripcion": n["transcript"],
        }
        for n in notes
    ]
    by_period: dict[str, int] = {}
    for r in rows:
        by_period[r["periodo"]] = by_period.get(r["periodo"], 0) + 1
    if any(r["pendiente_barrido"] for r in rows):
        avisos.append(
            "Las notas con pendiente_barrido=true aún no pasan por el barrido de nombres: no está "
            "confirmado que sean del alumno al que se asignaron. Dilo si las usas."
        )

    result: dict[str, Any] = {
        **base,
        "modo": mode,
        "regla": RULE,
        "resultados": len(rows),
        "resultados_por_periodo": by_period,
        "filas": rows,
    }
    if avisos:
        result["avisos"] = avisos
    table = blocks.table(
        f"Notas de voz — {consulta or alcance}",
        ["Periodo", "Fecha", "Docente", "Alumno", "Sección", "Área", "Transcripción"],
        [
            [
                r["periodo"],
                r["fecha"],
                r["docente"],
                r["alumno"],
                r["seccion"],
                r["area"],
                (r["transcripcion"] or "—")
                + (" (pendiente de barrido)" if r["pendiente_barrido"] else ""),
            ]
            for r in rows
        ],
        f"{period_label} · {alcance}. Las {len(rows)} notas más cercanas a la consulta (no son "
        "todas).",
    )
    return ToolOutcome(result=result, blocks=shown(args, table))


async def run(conn: AsyncConnection, args: Args) -> ToolOutcome:
    """The tool without the chat's deps: the search by words only."""
    return await run_with_deps(conn, args, ToolDeps())


TOOL = Tool(
    name="buscar_en_notas_de_voz",
    description=(
        "Searches what teachers said in their voice notes, by meaning and by words, and returns "
        "the closest notes (at most 40) with their period, date, teacher, student, área and the "
        'original transcript, grouped by period. Use it for topics across students ("¿de qué '
        'alumnos se dice que se distraen?", "¿quién mencionó problemas en casa?"), for a '
        "topic within one student (alumno + consulta), and for where a student is mentioned in "
        "other students' notes (menciona). Not for everything about one student "
        "(notas_de_voz_docentes) and never for counting."
    ),
    status="Buscando en las notas de voz…",
    params={
        "consulta": Param(
            "The topic to look for, in the director's words plus close synonyms "
            '("se distrae, distraído, no atiende"). Empty only with alumno or menciona.'
        ),
        "alumno": Param("Student name or surname: only notes recorded about this student."),
        "menciona": Param(
            "Student name or surname: notes about other students that mention this one."
        ),
        "grado": Param(resolve.GRADO_HINT),
        "seccion": Param(resolve.SECCION_HINT),
        "area": Param("Área, only when the director named one. Empty = every área."),
        "docente": Param(resolve.DOCENTE_HINT),
        "periodo": Param(
            'One or several periods, only when the director named them ("T-I y T-II", '
            '"último cerrado"). Empty = the whole active year.'
        ),
        "limite": Param(
            f"How many notes to return, {DEFAULT_LIMIT} by default, {MAX_LIMIT} at most.",
            kind="integer",
        ),
        "mostrar_bloque": MOSTRAR_BLOQUE,
    },
    run=run,
    run_deps=run_with_deps,
    topic=(
        "búsqueda en lo que dicen las notas de voz por tema o significado (qué alumnos, qué "
        "docentes, en qué periodo), y en qué notas de otros alumnos se menciona a un alumno"
    ),
)
