"""The experience proposal: shown for review, never saved by the agent (the teacher saves it with
POST /classes/{id}/experiences)."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from agent import InvalidAnswer, Prepared, Spec
from agent.llm import Tool
from agent.planning import (
    clean,
    decode,
    strings_of,
    system,
    text_of,
    unprocessable,
)
from repo import planning_plan as plan_repo


@dataclass
class _State:
    offered: set[UUID]
    chosen: list[UUID]
    term: plan_repo.PlanTerm
    mode: str
    clarification_answer: str


def _tool_for_mode(mode: str) -> Tool:
    """Give each planning mode the smallest response schema it needs."""
    if mode == "conversation":
        return Tool(
            name="orientar_docente",
            description="Ask one helpful question or summarize a learning intention for confirmation.",
            properties={
                "action": {
                    "type": "string",
                    "enum": ["ask", "agreement"],
                    "description": "Whether to ask a follow-up or propose an intention for confirmation.",
                },
                "question": {
                    "type": "string",
                    "description": "One short question for the teacher.",
                },
                "options": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Two to four concrete options for the teacher.",
                },
                "agreement_summary": {
                    "type": "string",
                    "description": "A concise learning intention for the teacher to confirm or adjust.",
                },
            },
            required=["action", "question", "options", "agreement_summary"],
        )
    if mode == "alternative":
        return Tool(
            name="proponer_situacion_alternativa",
            description="Rewrite only the learning situation as requested by the teacher.",
            properties={
                "situation_text": {
                    "type": "string",
                    "description": "The alternative situation, preserving paragraph breaks where useful.",
                }
            },
            required=["situation_text"],
        )
    return Tool(
        name="proponer_experiencia",
        description="Draft a learning experience for the teacher to review.",
        properties={
            "title": {
                "type": "string",
                "description": "A short title of no more than eight words.",
            },
            "situation_text": {
                "type": "string",
                "description": "A meaningful situation of three to six sentences, ending with one or two challenging questions.",
            },
            "competency_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Ids of the curriculum competencies the experience genuinely develops.",
            },
            "starts_on": {"type": "string", "description": "First day as YYYY-MM-DD."},
            "ends_on": {"type": "string", "description": "Last day as YYYY-MM-DD."},
        },
        required=["title", "situation_text", "competency_ids", "starts_on", "ends_on"],
    )


def _status_text(status: str) -> str:
    return {
        "toca": "planned for this term",
        "planificada": "already covered this term",
    }.get(status, "can wait")


async def prepare(conn: AsyncConnection, gen: dict[str, Any]) -> Prepared:
    inp: dict[str, Any] = gen["input"] or {}
    try:
        term_id = UUID(inp["term_id"]) if inp.get("term_id") else None
        competency_ids: list[Any] = inp.get("competency_ids") or []
        chosen = [UUID(s) for s in competency_ids]
        topic_text: Any = inp.get("topic_text") or inp.get("idea_text") or ""
        context_text: Any = inp.get("context_text") or ""
        clarification_answer: Any = inp.get("clarification_text") or ""
        mode: Any = inp.get("mode") or "proposal"
        current_situation: Any = inp.get("current_situation") or ""
        revision_request: Any = inp.get("revision_request") or ""
        conversation: Any = inp.get("conversation") or []
        if not all(
            isinstance(v, str)
            for v in (
                topic_text,
                context_text,
                clarification_answer,
                mode,
                current_situation,
                revision_request,
            )
        ) or not isinstance(conversation, list):
            raise ValueError
        if mode not in {"conversation", "proposal", "alternative"}:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise unprocessable("bad_request", "el pedido de propuesta no es válido") from None

    cur = await plan_repo.get_curriculum(conn, gen["class_id"])
    term = await plan_repo.resolve_plan_term(
        conn, gen["class_id"], term_id or None, datetime.now().date()
    )
    plan = await plan_repo.get_plan(conn, gen["class_id"], term)
    windows = await usable_windows(conn, gen["class_id"], term)
    if mode == "proposal" and not windows:
        raise unprocessable(
            "no_free_weeks", "No quedan semanas libres en este periodo para una experiencia nueva."
        )

    offered = {c["id"] for c in cur["competencies"]}
    for cid in chosen:
        if cid not in offered:
            raise unprocessable(
                "competency_not_in_subject", "esa competencia no es del área de esta clase"
            )
    status = {c["id"]: c["status"] for c in plan["competencies"]}

    ctx = [f'<curriculum grade="{cur["grade"]["code"]}">']
    for c in cur["competencies"]:
        ctx.append(f"Competency id={c['id']}: {c['name']}")
        ctx += [f"  - Capability: {cap['name']}" for cap in c["capabilities"]]
        ctx += [f"  - Grade performance: {p['text']}" for p in c["performances"]]
    ctx.append("</curriculum>")

    pr = [
        f"Term: {term.name}, from {term.public()['starts_on']} through {term.public()['ends_on']}.",
        "",
    ]
    pr.append("Available date windows (no other experience scheduled), including class-day counts:")
    pr += [f"- {w.starts_on} through {w.ends_on}: {w.class_dates} class days" for w in windows]
    if plan["non_teaching_days"]:
        pr += ["", "Non-teaching days (holidays, breaks, and school planning days):"]
        for n in plan["non_teaching_days"]:
            label = n["label"] if n["label"] is not None else n["kind"]
            if n["from"] == n["to"]:
                pr.append(f"- {n['from']}: {label}")
            else:
                pr.append(f"- {n['from']} through {n['to']}: {label}")
    pr += ["", "Annual competency coverage:"]
    pr += [
        f"- id={c['id']} {c['name']}: {_status_text(status.get(c['id'], ''))}"
        for c in cur["competencies"]
    ]
    if chosen:
        pr += [
            "",
            "Competencies selected by the teacher (use these exact ids): "
            + ", ".join(str(i) for i in chosen),
        ]
    elif mode == "proposal":
        pr += [
            "",
            "The teacher did not select competencies. Choose one to three that genuinely fit the topic.",
        ]
    else:
        pr += ["", "No competencies have been selected. Do not choose any in this mode."]
    pr += ["", f"<teacher_topic>\n{topic_text.strip()}\n</teacher_topic>"]
    if clarification_answer.strip():
        pr += [
            "",
            f"<confirmed_learning_intention>\n{clarification_answer.strip()}\n</confirmed_learning_intention>",
        ]
    if context_text.strip():
        pr += ["", f"<teacher_context>\n{context_text.strip()}\n</teacher_context>"]
    else:
        pr += [
            "",
            "The teacher provided no context. Do not invent a school event, celebration, campaign, or social activity.",
        ]
    if mode == "conversation":
        pr += [
            "",
            "Mode: teacher guidance conversation. Write teacher-facing text in clear Peruvian Spanish. Do not draft an experience or choose competencies yet.",
            "Read the full exchange and respond to the teacher's latest message. If the intended student action or learning is still broad or unclear, ask one short, useful follow-up and offer two to four concrete options. Use action=ask. Do not repeat a question the teacher already answered. Once the intention is specific enough, use action=agreement and summarize what students will do or learn so the teacher can confirm or adjust it.",
            "If the conversation is empty, ask what the teacher wants students to do or learn with this topic.",
            "",
            "<conversation>",
        ]
        for turn in conversation:
            if not isinstance(turn, dict):
                raise unprocessable("bad_request", "el diálogo no es válido")
            speaker, message = turn.get("speaker"), turn.get("text")
            if speaker not in {"docente", "mawta"} or not isinstance(message, str):
                raise unprocessable("bad_request", "el diálogo no es válido")
            pr.append(f"{speaker}: {message.strip()}")
        pr.append("</conversation>")
    elif mode == "alternative":
        pr += [
            "",
            "Mode: alternative situation. Write the result in clear Peruvian Spanish and preserve the teacher's topic and confirmed learning intention.",
            "If a current situation is provided, use it as a reference and write a meaningfully different version. If none is provided (for example, the teacher is writing manually), draft a practical first situation from the topic and intention. Follow the requested change exactly when possible, such as moving an activity inside the school and having students work in pairs. If no change is requested, suggest a practical variation within the classroom or school. Do not add an event, outing, or resource the teacher did not mention. Return only the alternative situation; do not change the title, competencies, or dates.",
        ]
        if current_situation.strip():
            pr.append(f"<current_situation>\n{current_situation.strip()}\n</current_situation>")
        if revision_request.strip():
            pr.append(
                f"<teacher_requested_change>\n{revision_request.strip()}\n</teacher_requested_change>"
            )
        if conversation:
            pr += ["<conversation>"]
            for turn in conversation:
                if not isinstance(turn, dict):
                    raise unprocessable("bad_request", "el diálogo no es válido")
                speaker, message = turn.get("speaker"), turn.get("text")
                if speaker not in {"docente", "mawta"} or not isinstance(message, str):
                    raise unprocessable("bad_request", "el diálogo no es válido")
                pr.append(f"{speaker}: {message.strip()}")
            pr.append("</conversation>")
    else:
        pr += [
            "",
            "Mode: experience proposal. Write teacher-facing text in clear Peruvian Spanish. Use the teacher's topic and confirmed learning intention, when provided.",
            "Base the situation on the topic and intention, and use only the selected competencies when any were supplied. Do not ask another question. Propose a practical experience for this class and grade.",
        ]
        if conversation:
            pr += ["", "<teacher_conversation>"]
            for turn in conversation:
                if not isinstance(turn, dict):
                    raise unprocessable("bad_request", "el diálogo no es válido")
                speaker, message = turn.get("speaker"), turn.get("text")
                if speaker not in {"docente", "mawta"} or not isinstance(message, str):
                    raise unprocessable("bad_request", "el diálogo no es válido")
                pr.append(f"{speaker}: {message.strip()}")
            pr.append("</teacher_conversation>")
    return Prepared(
        spec=Spec(
            system=system("experience", "\n".join(ctx)),
            prompt="\n".join(pr) + "\n",
            tool=_tool_for_mode(mode),
            max_tokens=2800 if mode == "proposal" else 900,
        ),
        state=_State(
            offered=offered,
            chosen=chosen,
            term=term,
            mode=mode,
            clarification_answer=clarification_answer.strip(),
        ),
    )


async def apply(conn: AsyncConnection, gen: dict[str, Any], prepared: Prepared, answer: Any) -> Any:
    st: _State = prepared.state
    a = decode(answer)
    if st.mode == "conversation":
        action = text_of(a.get("action"))
        if action == "ask":
            question = text_of(a.get("question")).strip()
            options = [option.strip() for option in strings_of(a.get("options"))]
            options = [option for option in options if option]
            if not question or not 2 <= len(options) <= 4:
                raise InvalidAnswer(
                    "la pregunta debe incluir entre dos y cuatro opciones concretas"
                )
            return {"guidance": {"question": question, "options": options}}
        if action == "agreement":
            summary = text_of(a.get("agreement_summary")).strip()
            if not summary:
                raise InvalidAnswer("agreement_summary no puede ir vacío")
            return {"agreement": {"summary": summary}}
        raise InvalidAnswer("action debe ser ask o agreement")

    if st.mode == "alternative":
        situation = text_of(a.get("situation_text")).strip()
        if not situation:
            raise InvalidAnswer("situation_text no puede ir vacío")
        return {"alternative": {"situation_text": situation}}

    title = clean(text_of(a.get("title")))
    situation = text_of(a.get("situation_text")).strip()
    competency_ids = strings_of(a.get("competency_ids"))
    starts_on, ends_on = text_of(a.get("starts_on")), text_of(a.get("ends_on"))
    if not title or not situation:
        raise InvalidAnswer("title y situation_text son obligatorios y no pueden ir vacíos")

    competencies = list(st.chosen)
    if not competencies:
        seen: set[UUID] = set()
        for s in competency_ids:
            try:
                cid = UUID(s.strip())
            except ValueError:
                continue
            if cid not in st.offered or cid in seen:
                continue
            seen.add(cid)
            competencies.append(cid)
        if not competencies:
            raise InvalidAnswer(
                "competency_ids debe tener al menos un id de competencia de la lista del currículo"
            )

    try:
        start, end = date.fromisoformat(starts_on.strip()), date.fromisoformat(ends_on.strip())
    except ValueError:
        raise InvalidAnswer("starts_on y ends_on deben ser fechas YYYY-MM-DD") from None

    windows = await usable_windows(conn, gen["class_id"], st.term)
    fitted = fit_dates(windows, start, end)
    if fitted is None:
        raise unprocessable(
            "no_free_weeks", "No quedan semanas libres en este periodo para una experiencia nueva."
        )
    start, end = fitted
    return {
        "proposal": {
            "title": title,
            "situation_text": situation,
            "competency_ids": competencies,
            "starts_on": start.isoformat(),
            "ends_on": end.isoformat(),
        }
    }


@dataclass
class Window:
    starts_on: str
    ends_on: str
    class_dates: int
    from_: date
    to: date


async def usable_windows(
    conn: AsyncConnection, class_id: UUID, term: plan_repo.PlanTerm
) -> list[Window]:
    """The term's free stretches that hold at least one class date: an experience in a stretch
    without classes could not be taught."""
    out: list[Window] = []
    for w in await plan_repo.free_windows(conn, class_id, term):
        if w["class_dates"] == 0:
            continue
        out.append(
            Window(
                w["starts_on"],
                w["ends_on"],
                w["class_dates"],
                date.fromisoformat(w["starts_on"]),
                date.fromisoformat(w["ends_on"]),
            )
        )
    return out


def fit_dates(windows: list[Window], start: date, end: date) -> tuple[date, date] | None:
    """Keep the model's dates when they lie inside one free window, and otherwise move them to the
    nearest window, keeping the requested length as far as the window allows. The model picks; the
    server guarantees the proposal can actually be saved (no overlap, inside the term)."""
    if not windows:
        return None
    for w in windows:
        if start >= w.from_ and end <= w.to and end >= start:
            return start, end
    days = (end - start).days + 1
    if days < 1 or days > 60:
        days = 14
    best = windows[0]
    best_dist = _distance(start, best)
    for w in windows[1:]:
        if (d := _distance(start, w)) < best_dist:
            best, best_dist = w, d
    # Stay as close to the requested dates as the window allows: a window before them is used
    # from its end backwards, one after them from its start, one holding the start from that start.
    one = timedelta(days=1)
    if start > best.to:
        e = best.to
        s = e - one * (days - 1)
        if s < best.from_:
            s = best.from_
    elif start < best.from_:
        s = best.from_
        e = s + one * (days - 1)
    else:
        s = start
        e = s + one * (days - 1)
    if e > best.to:
        e = best.to
    return s, e


def _distance(d: date, w: Window) -> float:
    """How far a date is from a window, in days (0 inside it)."""
    if d < w.from_:
        return (w.from_ - d).days
    if d > w.to:
        return (d - w.to).days
    return 0
