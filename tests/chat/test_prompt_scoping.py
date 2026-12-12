"""The system prompt scoped to the tools mounted for one question (chat/prompt.py): without
tools it is the full prompt, byte for byte; with them it lists only their topics, keeps the
voice-notes section only with a voice-note tool, and keeps every hard rule."""

from datetime import date

import pytest

from chat.prompt import (
    CALENDAR,
    ROLE,
    SECTIONS,
    SYSTEM_PROMPT,
    TOOLS,
    VOICE_NOTES,
    SchoolContext,
    build_system_prompt,
    calendar_anchor,
)
from chat.tools import TOPICS

CTX = SchoolContext(
    school="Colegio Prueba",
    today=date(2026, 11, 28),
    timezone="America/Lima",
    academic_year=2026,
    current_term_name="Trimestre III",
    current_term_starts_on=date(2026, 8, 31),
    current_term_ends_on=date(2026, 12, 18),
    current_term_grades_due_on=date(2026, 12, 11),
)

LEVELS = ["datos_del_colegio", "fuera_de_alcance", "sin_herramienta", "resumen_de_niveles"]
VOICE = [*LEVELS, "notas_de_voz_docentes"]

# The hard rules of tests/chat/test_prompt_context.py that live outside the voice-notes section:
# every variant keeps them.
HARD_RULES = (
    "Use the fewest tool calls that answer the question",
    "Never call a tool to anticipate a detail nobody asked for",
    "at most about 40 words",
    "at most about 90 words",
    "never a total you add up yourself",
    "one closing question with two or three next steps",
    "give exactly that detail, however long, and nothing else",
    "call the tool first, every time, even when the answer will be one sentence",
    "write the answer only after its result is back",
    "Never write Markdown tables",
    "Accepting a next step you offered",
    'no "Sugerencias" section',
    "the tool call always comes first",
    "Never estimate or invent one",
    "Always say which period the data refers to",
    '"sin nivel", never C',
    "Never rank, praise or criticise students or teachers",
    "official result is decided when the school year closes",
    "never claim hundreds of rows are printed inline",
    "name the options to the director",
    "The length limits of Answer do not apply to a clarification",
    "A draft never calls sin_herramienta: write it directly",
    "Write only Spanish, with no English words",
    "Call fuera_de_alcance, and nothing else",
    "ask one short question before calling a tool",
    "is answered from them, without calling the tool again",
)
VOICE_RULES = (
    "call the tool again instead of answering from an earlier result",
    "pendiente_barrido=true",
)


def _flat(text: str) -> str:
    return " ".join(text.split())


def _old_full_prompt(school: str | SchoolContext) -> str:
    """How build_system_prompt built the prompt before it could be scoped."""
    rest = "\n\n".join(SECTIONS[1:]).replace(
        "{topics}", "\n".join(f"- {name}: {topic}" for name, topic in TOPICS.items())
    )
    if isinstance(school, str):
        return f"{ROLE}\n\n{rest}".format(school=school)
    head = ROLE.format(school=school.school)
    return f"{head}\n\n{CALENDAR.format(anchor=calendar_anchor(school))}\n\n{rest}"


@pytest.mark.parametrize("school", ["Colegio Prueba", CTX])
def test_without_tools_the_prompt_is_the_full_one_byte_for_byte(school: str | SchoolContext):
    assert build_system_prompt(school) == _old_full_prompt(school)
    assert build_system_prompt(school, tools=None, mode=None) == build_system_prompt(school)
    if isinstance(school, str):
        assert build_system_prompt(school) == SYSTEM_PROMPT.format(school=school)


def test_only_the_mounted_tools_are_listed():
    prompt = build_system_prompt(CTX, tools=LEVELS)
    for name in TOPICS:
        assert (f"- {name}: {TOPICS[name]}" in prompt) == (name in LEVELS), name
    assert "- datos_del_colegio:" in prompt and "- resumen_de_niveles:" in prompt
    # The order is the registry's, whatever order they were given in.
    assert build_system_prompt(CTX, tools=list(reversed(LEVELS))) == prompt


def test_the_voice_notes_section_goes_only_with_a_voice_note_tool():
    assert VOICE_NOTES not in build_system_prompt(CTX, tools=LEVELS)
    assert VOICE_NOTES in build_system_prompt(CTX, tools=VOICE)
    assert VOICE_NOTES in build_system_prompt(CTX, tools=[*LEVELS, "buscar_en_notas_de_voz"])
    assert VOICE_NOTES in build_system_prompt(CTX)


@pytest.mark.parametrize(
    ("tools", "mode", "voice"),
    [
        (None, None, True),
        (LEVELS, None, False),
        (LEVELS, "precise", False),
        (VOICE, "broad", True),
        (["fuera_de_alcance", "sin_herramienta", "datos_del_colegio"], "draft", False),
        (None, "specific_detail", True),
    ],
)
def test_every_variant_keeps_the_hard_rules(tools: list[str] | None, mode: str | None, voice: bool):
    for school in ("Colegio Prueba", CTX):
        prompt = _flat(build_system_prompt(school, tools=tools, mode=mode))
        for rule in HARD_RULES:
            assert rule in prompt, rule
        for rule in ("at most two findings", "Never write Markdown tables"):
            assert prompt.count(rule) == 1, rule
        for rule in VOICE_RULES:
            assert (rule in prompt) == voice, rule
        assert "What you can look up:" in prompt
        assert TOOLS.split("\n")[0] in prompt


def test_the_mode_line_points_to_the_rule_of_its_shape():
    for mode, words in (
        ("precise", "It reads as a precise question"),
        ("broad", "It reads as a broad question"),
        ("specific_detail", "It reads as a very specific question"),
        ("draft", "It asks for a draft"),
    ):
        prompt = build_system_prompt(CTX, tools=LEVELS, mode=mode)
        # Last, after the rule it points to.
        assert prompt.rsplit("\n\n", 1)[1].startswith(f"This question\n- {words}"), mode
    for mode in ("clarify", None):
        assert "This question" not in build_system_prompt(CTX, tools=LEVELS, mode=mode)
    suggestions = build_system_prompt(CTX, tools=LEVELS, mode="broad", asks_suggestions=True)
    assert "It asks for suggestions or a plan" in suggestions
    assert "It asks for suggestions" not in build_system_prompt(
        CTX, tools=LEVELS, mode="broad", asks_suggestions=False
    )


def test_the_scoped_prompt_keeps_the_calendar_anchor():
    prompt = build_system_prompt(CTX, tools=LEVELS, mode="precise")
    assert prompt.startswith(ROLE.format(school="Colegio Prueba"))
    assert "Calendar reference" in prompt
    assert "Today is 2026-11-28 (America/Lima)." in prompt
    assert "Current period: Trimestre III (2026-08-31 to 2026-12-18)." in prompt
    assert "Grades due on: 2026-12-11." in prompt
    assert "Calendar reference" not in build_system_prompt("Colegio Prueba", tools=LEVELS)


def test_the_school_context_is_hashable_so_prompts_are_cached():
    assert hash(CTX) == hash(SchoolContext(**{**CTX.__dict__}))
    assert build_system_prompt(CTX, tools=LEVELS) is build_system_prompt(CTX, tools=LEVELS)
