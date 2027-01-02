"""Checks for planning prompt contracts that do not require a database."""

from agent.planning import prompt
from agent.planning.criteria import context_line
from agent.planning.experience import _proposal_tool
from agent.runner import (
    MSG_EXPERIENCE_INVALID,
    MSG_EXPERIENCE_RETRY,
    _generation_failure_message,
)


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


def test_experience_prompt_has_one_standards_based_proposal_flow():
    instructions = prompt("experience")
    assert "For an alternative situation:" not in instructions
    assert "Base the learning experience on all selected competencies" in instructions
    assert "Do not invent events" in instructions
    tool = _proposal_tool()
    assert tool.name == "proponer_experiencia"
    assert set(tool.required) == {
        "title",
        "situation_text",
        "competency_ids",
        "starts_on",
        "ends_on",
    }


def test_experience_generation_failures_do_not_offer_manual_authoring():
    generation = {"agent": "planning", "kind": "experience"}
    assert _generation_failure_message(generation, retry_later=False) == MSG_EXPERIENCE_INVALID
    assert _generation_failure_message(generation, retry_later=True) == MSG_EXPERIENCE_RETRY
    assert "mano" not in MSG_EXPERIENCE_INVALID
    assert "mano" not in MSG_EXPERIENCE_RETRY
