"""Criteria proposals for the capabilities of one competency that have none. The agent fills gaps
only."""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from agent import InvalidAnswer, Prepared, Spec
from agent.llm import Tool
from agent.planning import (
    clean,
    decode,
    dicts_of,
    experience_id_of,
    strings_of,
    system,
    text_of,
    unprocessable,
)
from errors import AppError
from repo import planning as repo
from repo import planning_plan as plan_repo


@dataclass
class _State:
    experience_id: UUID
    competency_id: UUID
    capabilities: set[UUID]


CRITERIA_TOOL = Tool(
    name="proponer_criterios",
    description="Record the proposed assessment criteria for capabilities that do not yet have a criterion.",
    properties={
        "criteria": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "description": {
                        "type": "string",
                        "description": "The criterion: one sentence in third person starting with a present-tense verb.",
                    },
                    "capability_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "IDs of the capabilities assessed by the criterion.",
                    },
                },
                "required": ["description", "capability_ids"],
            },
        },
    },
    required=["criteria"],
)


def covered_capabilities(exp: dict[str, Any], competency_id: UUID) -> set[UUID]:
    """The capabilities of a competency that some criterion of the experience already looks at,
    pending proposals included: the agent fills gaps only."""
    return {
        cap
        for c in exp["criteria"]
        if c["competency_id"] == competency_id
        for cap in c["capability_ids"]
    }


def existing_criteria(exp: dict[str, Any], competency_id: UUID) -> list[str]:
    return [c["description"] for c in exp["criteria"] if c["competency_id"] == competency_id]


def cycle_label(cycle: str | None) -> str:
    """Render a stored cycle code for the model, e.g. "ciclo_vi" as "cycle VI"."""
    if cycle is None:
        return "cycle"
    if not cycle.startswith("ciclo_"):
        return cycle
    return "cycle " + cycle.removeprefix("ciclo_").upper()


def deref(text: str | None) -> str:
    return "(no situation written)" if text is None else text


def context_line(text: str | None) -> str:
    """The teacher's event or context for a planning prompt. When there is none it says so
    outright, so the agent has no room to invent an event."""
    if text is not None and text.strip():
        return "<teacher_context>\n" + text.strip() + "\n</teacher_context>\n"
    return "The teacher provided no context. Do not include any event, fair, anniversary, campaign, or social activity.\n"


async def prepare(conn: AsyncConnection, gen: dict[str, Any]) -> Prepared:
    exp_id = experience_id_of(gen)
    try:
        inp: dict[str, Any] = gen["input"] or {}
        competency_id = UUID(inp["competency_id"])
    except (KeyError, ValueError, TypeError):
        raise unprocessable("bad_request", "el pedido de criterios no es válido") from None
    exp = await repo.get_experience(conn, exp_id)
    comp_name = next((c["name"] for c in exp["competencies"] if c["id"] == competency_id), "")
    if not comp_name:
        raise unprocessable(
            "competency_not_in_experience", "esa competencia no está en esta experiencia"
        )

    cur = await plan_repo.get_curriculum(conn, gen["class_id"])
    comp = next((c for c in cur["competencies"] if c["id"] == competency_id), None)
    if comp is None or comp["standard"] is None:
        raise unprocessable(
            "no_standard",
            "Esta competencia no tiene estándar cargado para el ciclo; escribe los criterios a mano.",
        )

    covered = covered_capabilities(exp, competency_id)
    state = _State(exp_id, competency_id, {cap["id"] for cap in comp["capabilities"]})
    gaps = [cap for cap in comp["capabilities"] if cap["id"] not in covered]
    if not gaps:
        return Prepared(result={"criteria_ids": []})

    grade = cur["grade"]
    lines = [
        f"Experience: {exp['title']}",
        f"Situation: {deref(exp['situation_text'])}",
        context_line(exp["context_text"]).rstrip("\n"),
        f"Competency: {comp_name}",
        "",
        "Capabilities:",
    ]
    for cap in comp["capabilities"]:
        mark = "has a criterion" if cap["id"] in covered else "NO CRITERION"
        lines.append(f"- id={cap['id']} {cap['name']} ({mark})")
    lines += [
        "",
        f"Learning standard, expected level at the end of {cycle_label(grade['cycle'])}:",
        comp["standard"]["text"],
    ]
    if comp["performances"]:
        if comp["performances"][0]["en_proceso"]:
            lines += ["", f"Grade {grade['code']} is developing toward that level (en proceso)."]
        else:
            lines += ["", f"Grade {grade['code']} reaches that level (logra)."]
        lines += [
            "",
            f"Grade {grade['code']} performances (use only to calibrate difficulty; do not quote them):",
        ]
        lines += [f"- {p['text']}" for p in comp["performances"]]
    existing = existing_criteria(exp, competency_id)
    if existing:
        lines += ["", "Existing criteria for this competency (do not repeat them):"]
        lines += [f"- {d}" for d in existing]
    return Prepared(
        spec=Spec(
            system=system("criteria", ""),
            prompt="\n".join(lines) + "\n",
            tool=CRITERIA_TOOL,
            max_tokens=4000,
        ),
        state=state,
    )


async def apply(
    conn: AsyncConnection, _gen: dict[str, Any], prepared: Prepared, answer: Any
) -> Any:
    st: _State = prepared.state
    a = decode(answer)
    raw_criteria = dicts_of(a.get("criteria"), "criteria")
    items = [
        (text_of(c.get("description")), strings_of(c.get("capability_ids"))) for c in raw_criteria
    ]

    # Coverage is re-read inside this transaction: the teacher may have written criteria while
    # the model was thinking.
    exp = await repo.get_experience(conn, st.experience_id)
    covered = covered_capabilities(exp, st.competency_id)
    seen_text = {clean(d).lower() for d in existing_criteria(exp, st.competency_id)}
    ids: list[UUID] = []
    reasons: list[str] = []
    for i, (raw_description, raw_caps) in enumerate(items, start=1):
        description = clean(raw_description)
        if not description or description.lower() in seen_text:
            reasons.append(f"criterio {i}: descripción vacía o repetida")
            continue
        capability_ids: list[UUID] = []
        fills_gap = False
        for s in raw_caps:
            try:
                cid = UUID(s.strip())
            except ValueError:
                continue
            if cid not in st.capabilities:
                continue
            capability_ids.append(cid)
            if cid not in covered:
                fills_gap = True
        if not capability_ids or not fills_gap:
            reasons.append(
                f"criterio {i}: debe mirar al menos una capacidad SIN CRITERIO de la lista"
            )
            continue
        try:
            new_id = await repo.propose_criterion(
                conn,
                st.experience_id,
                {
                    "competency_id": st.competency_id,
                    "description": description,
                    "capability_ids": capability_ids,
                },
            )
        except AppError as exc:
            if exc.status < 500:
                reasons.append(f"criterio {i}: {exc.message}")
                continue
            raise
        ids.append(new_id)
        seen_text.add(description.lower())
        covered.update(capability_ids)
    if not ids and items:
        raise InvalidAnswer("ningún criterio se pudo usar: " + "; ".join(reasons))
    if not ids:
        raise InvalidAnswer("la lista criteria vino vacía, pero hay capacidades sin criterio")
    return {"criteria_ids": ids}


_ = plan_repo
