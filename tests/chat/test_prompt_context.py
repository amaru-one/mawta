"""Tests for temporal/calendar grounding in the system prompt, repo.school_context, and eval
checks for calendar numbers and unrequested teacher filters."""

from datetime import date

from chat import repo
from chat.eval.bank import Case
from chat.eval.checks import Answer, ToolCall, run_checks
from chat.prompt import SchoolContext, build_system_prompt, calendar_anchor
from chat.tools import REGISTRY
from db import Database, RequestCtx
from tests.chat.conftest import ANA
from tests.conftest import Databases


def test_build_system_prompt_accepts_school_context_and_keeps_string_compat():
    plain = build_system_prompt("Colegio Prueba")
    assert "Colegio Prueba" in plain
    assert "Calendar reference" not in plain

    ctx = SchoolContext(
        school="Colegio Prueba",
        today=date(2026, 11, 28),
        timezone="America/Lima",
        academic_year=2026,
        current_term_name="Trimestre III",
        current_term_starts_on=date(2026, 8, 31),
        current_term_ends_on=date(2026, 12, 18),
    )
    grounded = build_system_prompt(ctx)
    assert "Colegio Prueba" in grounded
    assert "Calendar reference" in grounded
    assert "Today is 2026-11-28 (America/Lima)." in grounded
    assert "Active academic year: 2026." in grounded
    assert "Current period: Trimestre III (2026-08-31 to 2026-12-18)." in grounded
    assert "still call the appropriate tool" in grounded


def test_the_prompt_answers_direct_first_and_keeps_its_hard_rules():
    # One space between words, so a rule is found whatever line it wraps on.
    prompt = " ".join(build_system_prompt("Colegio Prueba").split())
    # Direct-first: the fewest tools, a precise answer apart from a broad one, next steps only
    # where they belong, suggestions only on request, and no Markdown tables.
    for rule in (
        "Use the fewest tool calls that answer the question",
        "Never call a tool to anticipate a detail nobody asked for",
        "A precise question",
        "at most about 40 words",
        "A broad question",
        "at most about 90 words",
        "never a total you add up yourself",
        "at most two findings of one line each",
        "one closing question with two or three next steps",
        "A very specific question",
        "give exactly that detail, however long, and nothing else",
        "call the tool first, every time, even when the answer will be one sentence",
        "write the answer only after its result is back",
        "Never narrate every field of a tool result",
        "Never write Markdown tables",
        "Accepting a next step you offered",
        'no "Sugerencias" section',
        # A precise question whose answer is a large list: short clauses, up to the broad limit.
        "any notice a rule requires (such as the projection notice) are one short clause each",
        "the answer may reach about 90 words",
        # The examples show the tool call before the answer, so they never read as "answer
        # directly".
        "the tool call always comes first",
        '→ call resumen_de_niveles with seccion="2do A de secundaria", then:',
        '→ call resumen_de_niveles with grado="tercero de primaria", then:',
    ):
        assert rule in prompt, rule
    for gone in (
        "Chain as many tool calls as the question needs",
        "Brevity is about the text you write after the tool results",
        "never write an answer like these without calling the tool",
        "Do not repeat in the text the rows a shown block already displays",
    ):
        assert gone not in prompt, gone
    # Each rule is stated once, in the section that owns it.
    for rule in (
        "call the tool first",  # Data accuracy
        'tamano_bloque="grande"',  # Charts and tables
        "never restate its rows",  # Charts and tables
        "at most two findings",  # Answer
        "at most about 40 words",  # Answer
        "one closing question with two or three next steps",  # Answer
        "Never write Markdown tables",  # Answer
    ):
        assert prompt.count(rule) == 1, rule
    # The hard rules of the domain stay as they were.
    for rule in (
        "Never estimate or invent one",
        "Always say which period the data refers to",
        '"sin nivel", never C',
        "Never rank, praise or criticise students or teachers",
        "official result is decided when the school year closes",
        "call the tool again instead of answering from an earlier result",
        "pendiente_barrido=true",
        "never claim hundreds of rows are printed inline",
    ):
        assert rule in prompt, rule


def test_the_prompt_names_clarification_options_and_keeps_drafts_off_sin_herramienta():
    prompt = " ".join(build_system_prompt("Colegio Prueba").split())
    for rule in (
        # A clarification names the options, and the word limits do not cut it short.
        "name the options to the director",
        "The length limits of Answer do not apply to a clarification",
        "a clarification: see Ambiguity",
        # A draft is written directly, with placeholders, never through sin_herramienta.
        "A draft never calls sin_herramienta: write it directly",
        "[fecha], [lugar] or [hora]",
        "never for a draft (see Analysis)",
        # Spanish only.
        "Write only Spanish, with no English words",
        "keeping literal identifiers and names as they are",
    ):
        assert rule in prompt, rule
    # Each rule is stated once, in the section that owns it.
    for rule in (
        "name the options to the director",
        "do not apply to a clarification",
        "A draft never calls sin_herramienta",
        "no English words",
    ):
        assert prompt.count(rule) == 1, rule


def test_a_how_is_question_goes_to_the_history_not_the_360_dossier():
    history = REGISTRY["historial_del_alumno"].description
    dossier = REGISTRY["ficha_integral_alumno"].description
    assert "¿Cómo va [alumno]?" in history
    assert "Only when the director explicitly asks for a full dossier" in dossier
    assert "«¿Cómo va [alumno]?» is historial_del_alumno" in dossier
    assert "never for a draft" in REGISTRY["sin_herramienta"].description


async def test_repo_school_context_reads_school_timezone_and_active_year(databases: Databases):
    db = Database(databases.app_url, pool_size=1)
    try:
        async with db.chat_tx(RequestCtx(actor_id=ANA, role="director")) as conn:
            ctx = await repo.school_context(conn)
    finally:
        await db.close()

    assert ctx.school
    assert ctx.timezone == "America/Lima"
    assert isinstance(ctx.today, date)
    assert ctx.academic_year == 2026


def test_numbers_check_allows_calendar_anchor_but_blocks_invented_metrics():
    ctx = SchoolContext(
        school="Colegio Prueba",
        today=date(2026, 11, 28),
        timezone="America/Lima",
        academic_year=2026,
    )
    case = Case(
        "c1",
        "¿Cómo estuvo la asistencia esta semana?",
        "base",
        tools=("asistencia",),
        period=False,
    )
    call = ToolCall("asistencia", {"desde": "2026-11-23"}, {"porcentaje_asistencia": 92.5})

    ok_answer = Answer(
        "Al 28 de noviembre de 2026 la asistencia es 92,5 %.",
        [call],
        context=calendar_anchor(ctx),
    )
    checks = {r.name: r for r in run_checks(case, ok_answer)}
    assert checks["numeros_del_resultado"].passed

    bad_answer = Answer(
        "Al 28 de noviembre de 2026 hubo 47 faltas y 92,5 % de asistencia.",
        [call],
        context=calendar_anchor(ctx),
    )
    bad_checks = {r.name: r for r in run_checks(case, bad_answer)}
    assert not bad_checks["numeros_del_resultado"].passed
    assert "47" in bad_checks["numeros_del_resultado"].detail


def test_unrequested_docente_filter_fails_check():
    case = Case(
        "c2",
        "¿Qué docentes tienen baja participación en Mawta?",
        "base",
        tools=("participacion_docentes",),
        no_args=("docente",),
        period=False,
    )
    call = ToolCall("participacion_docentes", {"docente": "Quispe"}, {"totales": {"docentes": 1}})
    checks = {r.name: r for r in run_checks(case, Answer("1 docente.", [call]))}
    assert not checks["sin_filtros_no_pedidos"].passed
    assert "docente" in checks["sin_filtros_no_pedidos"].detail
