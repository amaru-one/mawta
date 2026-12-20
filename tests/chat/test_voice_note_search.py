"""buscar_en_notas_de_voz (and the fixes to notas_de_voz_docentes it came with), against a real
database: hybrid search, the filters, and the notes that must never come back (deleted,
discarded, or searched with a stale vector)."""

import datetime as dt
from typing import Any
from uuid import UUID as U

import pytest
from sqlalchemy import Connection, insert, text

from agent.llm import LLMError
from agent.llm.embeddings import FakeEmbedder, text_hash
from chat.tools import ToolDeps, ToolOutcome, run_tool
from chat.tools.voice_note_search import fuse, redact_names
from db import Database, RequestCtx
from mawta_schema.tables import (
    AgentGeneration,
    ClassSession,
    VoiceNote,
    VoiceNoteEmbedding,
    VoiceNoteRedaction,
)
from tests import fixtures, fixtures_levels
from tests.chat.conftest import ANA
from tests.conftest import FX, migrated_database

SESSION_T1 = U("d0000000-0000-4000-8000-000000000001")
N_DISTRACTED_T1 = U("d0000000-0000-4000-8000-000000000011")  # A, B-I, ok
N_PARTICIPATES_T2 = U("d0000000-0000-4000-8000-000000000012")  # A, B-II, ok, mentions B
N_B_DISTRACTED_T2 = U("d0000000-0000-4000-8000-000000000013")  # B, B-II, ok
N_DISCARDED = U("d0000000-0000-4000-8000-000000000014")  # A, B-I, discarded (it is about B)
N_PENDING = U("d0000000-0000-4000-8000-000000000015")  # A, B-II, not swept yet
N_DELETED = U("d0000000-0000-4000-8000-000000000016")  # A, B-II, deleted by its teacher
N_STALE = U("d0000000-0000-4000-8000-000000000017")  # B, B-II, vector of an older text
GEN_ID = U("d0000000-0000-4000-8000-000000000021")

FAKE = FakeEmbedder()
NAMES: dict[str, str] = {}


def _load_notes(conn: Connection) -> None:
    students = (
        conn.execute(
            text(
                "select st.id, concat_ws(' ', coalesce(st.preferred_name, st.given_name), "
                "st.paternal_surname, st.maternal_surname) as full_name "
                "from section_memberships sm join students st on st.id = sm.student_id "
                "where sm.section_id = :s and sm.deleted_at is null "
                "order by st.paternal_surname, st.given_name limit 2"
            ),
            {"s": FX.section_b},
        )
        .mappings()
        .all()
    )
    a, b = students
    NAMES.update(a=a["full_name"], b=b["full_name"])
    conn.execute(
        insert(ClassSession),
        [
            {
                "id": SESSION_T1,
                "academic_year_id": FX.year_a,
                "class_id": FX.class_mat_5b,
                "term_id": FX.term_i,
                "session_date": dt.date.fromisoformat("2026-04-10"),
                "scheduled_start_at": dt.datetime.fromisoformat("2026-04-10T13:00:00+00:00"),
                "scheduled_end_at": dt.datetime.fromisoformat("2026-04-10T14:30:00+00:00"),
                "actual_end_at": dt.datetime.fromisoformat("2026-04-10T14:30:00+00:00"),
                "actual_start_at": dt.datetime.fromisoformat("2026-04-10T13:02:00+00:00"),
                "status": "completed",
                "started_by_id": FX.teacher_quispe,
            }
        ],
    )

    def note(
        note_id: U,
        student: Any,
        session: U,
        day: str,
        transcript: str,
        redacted: str | None,
        status: str,
        **extra: Any,
    ) -> dict[str, Any]:
        return {
            "id": note_id,
            "session_id": session,
            "student_id": student["id"],
            "class_id": FX.class_mat_5b,
            "teacher_id": FX.teacher_quispe,
            "recorded_at": dt.datetime.fromisoformat(f"{day}T13:20:00+00:00"),
            "duration_ms": 20000,
            "transcription_status": "completed",
            "transcript": transcript,
            "transcript_redacted": redacted,
            "attribution_status": status,
            # Every row carries every key: an executemany takes its columns from the first row.
            "discard_reason": None,
            "deleted_at": None,
            **extra,
        }

    t2 = FX.session_one
    rows = [
        note(
            N_DISTRACTED_T1,
            a,
            SESSION_T1,
            "2026-04-10",
            f"{a['full_name']} se distrae mucho durante la clase y conversa.",
            "[ESTUDIANTE] se distrae mucho durante la clase y conversa.",
            "ok",
        ),
        note(
            N_PARTICIPATES_T2,
            a,
            t2,
            "2026-05-18",
            f"{a['full_name']} participó en el debate y ayudó a {b['full_name']}.",
            "[ESTUDIANTE] participó en el debate y ayudó a [COMPAÑERO_1].",
            "ok",
        ),
        note(
            N_B_DISTRACTED_T2,
            b,
            t2,
            "2026-05-18",
            f"{b['full_name']} se distrae con facilidad y no atiende las indicaciones.",
            "[ESTUDIANTE] se distrae con facilidad y no atiende las indicaciones.",
            "ok",
        ),
        note(
            N_DISCARDED,
            a,
            SESSION_T1,
            "2026-04-10",
            f"Hoy {b['full_name']} se distrae otra vez.",
            "Hoy [COMPAÑERO_1] se distrae otra vez.",
            "discarded",
            discard_reason="mentions_other_student",
        ),
        note(
            N_PENDING,
            a,
            t2,
            "2026-05-18",
            f"{a['full_name']} se distrae con el celular.",
            None,
            "pending",
        ),
        note(
            N_DELETED,
            a,
            t2,
            "2026-05-18",
            f"{a['full_name']} se distrae y la nota fue borrada.",
            "[ESTUDIANTE] se distrae y la nota fue borrada.",
            "ok",
            deleted_at=dt.datetime.fromisoformat("2026-05-19T00:00:00+00:00"),
        ),
        note(
            N_STALE,
            b,
            t2,
            "2026-05-18",
            f"{b['full_name']} resolvió las fracciones con mucha concentración.",
            "[ESTUDIANTE] resolvió las fracciones con mucha concentración.",
            "ok",
        ),
    ]
    conn.execute(insert(VoiceNote), rows)

    embedded = [r for r in rows if r["transcript_redacted"] is not None]
    vectors = []
    for r in embedded:
        source = r["transcript_redacted"]
        if r["id"] == N_STALE:
            # The vector of an older text, about distraction: it must not be used.
            source = "[ESTUDIANTE] se distrae mucho durante la clase."
        vectors.append(
            {
                "voice_note_id": r["id"],
                "model": FAKE.name,
                "text_hash": text_hash(source),
                "embedding": FAKE.vector(source),
            }
        )
    conn.execute(insert(VoiceNoteEmbedding), vectors)

    conn.execute(
        insert(AgentGeneration),
        [
            {
                "id": GEN_ID,
                "agent": "redaction",
                "kind": "voice_note",
                "class_id": FX.class_mat_5b,
                "voice_note_id": N_PARTICIPATES_T2,
                "student_id": a["id"],
                "requested_by": FX.teacher_quispe,
                "target_key": f"redaction:voice_note:{N_PARTICIPATES_T2}:student:{a['id']}",
                "status": "completed",
                "result": {"replacements": 1, "attribution_status": "ok"},
                "finished_at": dt.datetime.fromisoformat("2026-05-18T13:21:00+00:00"),
            }
        ],
    )
    mention = {
        "generation_id": GEN_ID,
        "student_id": a["id"],
        "replacement": "[COMPAÑERO_1]",
        "refers_to": "classmate",
        "matched_student_id": b["id"],
        "original_text": b["full_name"],
        "start_offset": 0,
        "end_offset": 5,
    }
    conn.execute(
        insert(VoiceNoteRedaction),
        [
            {**mention, "voice_note_id": N_PARTICIPATES_T2, "superseded_at": None},
            # A sweep that was redone: its mention no longer counts.
            {
                **mention,
                "voice_note_id": N_DISTRACTED_T1,
                "superseded_at": dt.datetime.fromisoformat("2026-04-11T00:00:00+00:00"),
            },
        ],
    )


@pytest.fixture(scope="module")
def notes_url():
    with migrated_database([fixtures.load, fixtures_levels.load, _load_notes]) as dbs:
        yield dbs.app_url


async def call(
    url: str,
    name: str,
    args: dict[str, Any],
    *,
    deps: ToolDeps | None = None,
    show: bool = False,
) -> ToolOutcome:
    db = Database(url)
    payload = dict(args)
    if show:
        payload["mostrar_bloque"] = True
    try:
        async with db.chat_tx(RequestCtx(actor_id=ANA)) as conn:
            return await run_tool(name, payload, conn, deps)
    finally:
        await db.close()


def _search(url: str, args: dict[str, Any], **kw: Any):
    return call(url, "buscar_en_notas_de_voz", args, **kw)


def _texts(outcome: ToolOutcome) -> list[str]:
    return [r["transcripcion"] for r in outcome.result.get("filas", [])]


def _has(outcome: ToolOutcome, fragment: str) -> bool:
    return any(fragment in t for t in _texts(outcome))


async def test_hybrid_search_finds_by_meaning_and_words_and_never_the_hidden_notes(
    notes_url: str,
):
    out = await _search(notes_url, {"consulta": "se distrae"}, deps=ToolDeps(FakeEmbedder()))
    assert out.result["modo"] == "significado y texto"
    assert "avisos" in out.result  # the pending note is flagged
    assert _has(out, "se distrae mucho durante la clase")
    assert _has(out, "se distrae con facilidad")
    # Hidden: deleted, discarded as another student's, and the stale vector (its text has no
    # word of the query, so only the old vector could have brought it).
    assert not _has(out, "fue borrada")
    assert not _has(out, "otra vez")
    assert not _has(out, "fracciones")
    # The director reads the original transcript, names included, never the redacted one.
    assert all("[ESTUDIANTE]" not in t and "[COMPAÑERO" not in t for t in _texts(out))
    assert _has(out, NAMES["a"])
    # The pending note is found by its words and marked.
    pending = [r for r in out.result["filas"] if "celular" in r["transcripcion"]]
    assert len(pending) == 1 and pending[0]["confirmacion_alumno"] == "pendiente de confirmar"
    # No internal flag reaches the model to be copied into the answer.
    assert "pendiente_barrido" not in repr(out.result)
    # Grouped by period, in order, with each period named.
    periods = [r["periodo"] for r in out.result["filas"]]
    assert periods == sorted(periods, key=lambda p: ("B-I", "B-II").index(p))
    assert set(out.result["resultados_por_periodo"]) == {"B-I", "B-II"}
    assert out.result["regla"].startswith("Son las notas de voz más parecidas")


async def test_without_an_embedder_the_search_uses_words_only(notes_url: str):
    out = await _search(notes_url, {"consulta": "se distrae"})
    assert out.result["modo"] == "texto"
    assert any("EMBEDDING_MODEL" in a for a in out.result["avisos"])
    assert not _has(out, "participó en el debate")  # no word in common, no vector
    assert _has(out, "se distrae mucho durante la clase")


async def test_a_failing_embedder_falls_back_to_words(notes_url: str):
    broken = FakeEmbedder()
    broken.fail = LLMError("llm: request failed (transient)", permanent=False)
    out = await _search(notes_url, {"consulta": "se distrae"}, deps=ToolDeps(broken))
    assert out.result["modo"] == "texto"
    assert any("no respondió" in a for a in out.result["avisos"])
    assert broken.calls == [(["se distrae"], True)]


async def test_filters_by_period_student_and_mentions(notes_url: str):
    deps = ToolDeps(FakeEmbedder())
    first = await _search(notes_url, {"consulta": "se distrae", "periodo": "B-I"}, deps=deps)
    assert first.result["periodo"] == "B-I"
    assert {r["periodo"] for r in first.result["filas"]} == {"B-I"}

    both = await _search(notes_url, {"consulta": "se distrae", "periodo": "B-I y B-II"}, deps=deps)
    assert both.result["periodo"] == "B-I y B-II"

    only_b = await _search(notes_url, {"consulta": "se distrae", "alumno": NAMES["b"]}, deps=deps)
    assert {r["alumno"] for r in only_b.result["filas"]} == {NAMES["b"]}
    assert not _has(only_b, "otra vez")  # the discarded note is about B but stays out

    mentions = await _search(notes_url, {"menciona": NAMES["b"]}, deps=deps)
    assert mentions.result["modo"] == "por fecha"
    assert [r["alumno"] for r in mentions.result["filas"]] == [NAMES["a"]]
    assert _has(mentions, "participó en el debate")  # not the superseded mention


async def test_needs_a_topic_or_a_student_and_shows_a_table_on_request(notes_url: str):
    vague = await _search(notes_url, {})
    assert "necesita_aclaracion" in vague.result

    shown = await _search(notes_url, {"consulta": "debate"}, show=True)
    assert shown.blocks[0]["tipo"] == "tabla"
    assert shown.result["bloque_mostrado"] is True

    hidden = await _search(notes_url, {"consulta": "debate"})
    assert hidden.blocks == []

    nothing = await _search(notes_url, {"consulta": "natación"})
    assert "sin_datos" in nothing.result


async def test_student_notes_skip_discarded_and_carry_their_period(notes_url: str):
    out = await call(notes_url, "notas_de_voz_docentes", {"alumno": NAMES["a"]})
    rows = out.result["filas"]
    texts = [r["transcripcion"] for r in rows]
    assert not any("otra vez" in t for t in texts)  # discarded: it is about B
    assert not any("fue borrada" in t for t in texts)
    assert [r["periodo"] for r in rows] == ["B-I", "B-II", "B-II"]
    assert out.result["totales"]["notas_por_periodo"] == {"B-I": 1, "B-II": 2}
    assert ["confirmacion_alumno" in r for r in rows].count(True) == 1


async def test_student_notes_of_several_periods_come_back_labelled(notes_url: str):
    """ "B-I y B-II" reads both periods, never the first one only, and names what it read."""
    out = await call(
        notes_url, "notas_de_voz_docentes", {"alumno": NAMES["a"], "periodo": "B-I y B-II"}
    )
    assert out.result["periodo"] == "Bimestre I y Bimestre II"
    assert out.result["periodos"] == ["B-I", "B-II"]
    assert [r["periodo"] for r in out.result["filas"]] == ["B-I", "B-II", "B-II"]
    assert out.result["totales"]["notas_por_periodo"] == {"B-I": 1, "B-II": 2}

    # A period named without notes is counted as 0, not left out.
    later = await call(
        notes_url, "notas_de_voz_docentes", {"alumno": NAMES["a"], "periodo": "B-II y B-III"}
    )
    assert later.result["periodos"] == ["B-II", "B-III"]
    assert later.result["totales"]["notas_por_periodo"] == {"B-II": 2, "B-III": 0}

    one = await call(notes_url, "notas_de_voz_docentes", {"alumno": NAMES["a"], "periodo": "B-I"})
    assert one.result["periodo"] == "Bimestre I"
    assert one.result["periodos"] == ["B-I"]
    assert one.result["totales"]["notas_por_periodo"] == {"B-I": 1}

    year = await call(notes_url, "notas_de_voz_docentes", {"alumno": NAMES["a"]})
    assert year.result["periodo"] == "año activo"
    assert year.result["periodos"] == ["B-I", "B-II", "B-III", "B-IV"]


def test_reciprocal_rank_fusion_rewards_agreement():
    assert fuse(["a", "b", "c"], ["c", "a"], limit=2) == ["a", "c"]
    assert fuse(["x"], [], limit=5) == ["x"]


async def test_the_question_reaches_the_embedder_without_student_names(notes_url: str):
    embedder = FakeEmbedder()
    consulta = f"¿{NAMES['a']} se distrae?"
    out = await _search(notes_url, {"consulta": consulta}, deps=ToolDeps(embedder))
    assert embedder.calls == [(["¿[ESTUDIANTE] se distrae?"], True)]
    assert out.result["modo"] == "significado y texto"
    assert out.result["consulta"] == consulta
    # The search by words still had the name: A's notes come back, with the name in them.
    assert {r["alumno"] for r in out.result["filas"]} >= {NAMES["a"]}


def test_redact_names_replaces_every_name_part_and_keeps_the_rest():
    names = {"mateo", "quispe", "rojas", "lucia", "paz"}
    assert redact_names("Mateo Quispe se distrae", names) == "[ESTUDIANTE] se distrae"
    assert redact_names("¿qué dicen de QUISPE?", names) == "¿qué dicen de [ESTUDIANTE]?"
    assert redact_names("matéo  Rojas, y Lucía", names) == "[ESTUDIANTE], y [ESTUDIANTE]"
    assert redact_names("Mateo y Lucía conversan", names) == "[ESTUDIANTE] y [ESTUDIANTE] conversan"
    # Over-redaction is accepted: a surname that is also a common word goes too.
    assert redact_names("no está en paz", names) == "no está en [ESTUDIANTE]"
    # Words of one letter are never names; text without names is untouched.
    assert redact_names("se distrae, no atiende", names | {"a"}) == "se distrae, no atiende"
    assert redact_names("a la clase de 3°B", {"a", "b"}) == "a la clase de 3°B"
