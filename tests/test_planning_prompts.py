"""Checks for planning prompt contracts that do not require a database."""

from agent.planning import prompt
from agent.planning.criteria import context_line
from agent.planning.experience import _tool_for_mode


def test_teacher_context_uses_the_same_marker_in_all_planning_steps():
    assert context_line("  Dentro del colegio  ") == (
        "<teacher_context>\nDentro del colegio\n</teacher_context>\n"
    )
    assert "provided no context" in context_line(None)
    assert "Do not include" in context_line("  ")
    common = prompt("common")
    assert "<teacher_context>" in common
    assert "<contexto_del_docente>" not in common
    assert "RVM 094-2020-MINEDU" in common
    assert "RVM 048-2024-MINEDU" in common
    assert '"en proceso"' in common and '"logra"' in common
    assert "`produccion`" in common and "`actuacion`" in common


def test_alternative_rules_cover_missing_situation_and_context():
    instructions = prompt("experience")
    alternative = instructions.split("For an alternative situation:", 1)[1]
    assert "competencies selected by the teacher" in alternative
    assert "no current situation or teacher context" in alternative
    assert "Do not use personal names" in alternative
    assert "Do not invent events" in alternative
    tool = _tool_for_mode("alternative")
    assert tool.required == ["situation_text"]
