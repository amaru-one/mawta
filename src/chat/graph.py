"""The chat's LangGraph graph: an agent with tools, agent <-> tools, until it answers, with an
optional router in front of it and an optional verifier after it.

    START -> [router] -> agent | END (out of scope)
    agent -> tools | [verifier] | END
    tools -> agent | END (fuera_de_alcance)
    [verifier] -> agent (one repair) | END

In one answer the agent may chain several tool rounds (read silently, then look closer, then show
a block), up to CHAT_MAX_MODEL_CALLS model calls; the system prompt is in chat/prompt.py. Later
levels add nodes around these without rewriting them (roadmap principle 4).

The router (chat/router.py, CHAT_ROUTER_ENABLED) is one short model call per question that picks
the routes the question needs: the agent then sees only those routes' tools (state tool_names)
and a prompt scoped to them (state route: the response mode). It fails open: a router that fails,
times out or answers outside its schema mounts every tool and the full prompt, the same text as
without a router. A lone out_of_scope on a message with no school word, after an answer that
asked nothing, is answered by the router node itself, with the same events as the tools node's
fuera_de_alcance. Without a router the graph is START -> agent, as before.

The verifier (chat/verifier.py, CHAT_VERIFIER_ENABLED) checks the final draft against the hard
rules of the text (no number the thread's tool results, the director's messages or the calendar
anchor do not hold, no Markdown table, no numbered list of people, no judgement of people, only
the official level names) before the director reads any of it. The agent holds a clean final turn
as state pending_answer instead of emitting it; the verifier emits it and appends it to the
history when it passes. When it breaks a rule and the question has a model call left, the agent
makes one repair call, with no tools, on the draft and an instruction that names what broke
(state repair_note), and its answer is verified again. The second verdict is final: a draft that
still breaks a rule, or a repair that fails, is emitted anyway, and the verdict says why. A cut or
refused turn, an empty one, LIMIT_REACHED and the out-of-scope answers never reach the verifier.
pending_answer and repair_note are UntrackedValue channels: no checkpoint ever holds a draft or
its instruction, so neither the history nor a later question sees a rejected draft. Without the
verifier, the agent emits a final turn as it ends, as before.

The conversation history lives in the graph state, persisted by the
checkpointer in schema langgraph of the school's database, one thread per chat, in the
OpenAI-compatible message shape. It is only ever appended to: assistant
messages are replayed as the model returned them, except that a turn which calls tools keeps no
text (see hold_turn_text).

Nodes report progress through the custom stream (get_stream_writer); the
route turns those reports into protocol v1 events. The question's trace arrives in
configurable["trace"]: each tool run is a span of it, each model turn adds to its totals.

The HTTP route and the evaluation build a question's input and config with the same two helpers
(question_input, question_config), so they never drift apart. configurable["school"] carries the
school (its name or its SchoolContext); the agent builds the system prompt from it.
"""

import asyncio
import dataclasses
import json
import logging
import operator
import time
from collections.abc import Callable
from typing import Annotated, Any, Literal, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.channels import UntrackedValue
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph

from chat.answer_rules import (
    director_requested_full_list,
    director_requested_table,
    director_requested_visual,
    fix_block_position,
    promises_visual_block,
)
from chat.compaction import compact_messages, is_empty_answer, sanitize_messages
from chat.llm import LLM, ModelTurn
from chat.prompt import SchoolContext, build_system_prompt
from chat.router import (
    BASE_TOOLS,
    CLOSING_REPLY,
    RouteDecision,
    Router,
    ends_conversation,
    fallback_reason,
    last_assistant_asked,
    last_turn_clarified,
    may_short_circuit,
    mounted_tools,
    previous_tools,
    recent_turns,
)
from chat.scope_text import ScopeTextGuard
from chat.tools import (
    REGISTRY,
    TOOL_STATUS,
    ToolOutcome,
    block_requested,
    run_tool,
    scoped_tools,
)
from chat.tools.blocks import as_table, is_large_block, visual_suggestions
from chat.tools.resolve import drop_unsaid_stage
from chat.tools.scope import NO_TOOL_TOOL, OUT_OF_SCOPE, OUT_OF_SCOPE_TOOL
from chat.tracing import QuestionTrace, no_question
from chat.verifier import (
    answer_sources,
    correction,
    fix_local_rules,
    strip_correction_preamble,
    verify_answer,
)

_LOCAL_REPAIR_RULES = frozenset({"lista_de_personas", "posicion_de_bloque"})

log = logging.getLogger(__name__)

# Bounds per-turn concurrent DB transactions so one multi-tool turn cannot exhaust the pool.
MAX_PARALLEL_TOOLS = 4

CUT_OFF = "La respuesta quedó incompleta. Intenta preguntarlo de forma más breve o por partes."

WRITING = "Redactando la respuesta…"

REVIEWING = "Revisando la respuesta…"
VISUAL_TOOL_RETRY = (
    "[Sistema] El director pidió explícitamente ver un gráfico o tabla, pero no llamaste a "
    "ninguna herramienta de datos en este turno. Reutilizar cifras de mensajes anteriores no "
    "dibuja ningún bloque en la pantalla. Llama ahora a la herramienta de datos correspondiente "
    "con mostrar_bloque=true."
)

# What starts the repair instruction the model reads after its draft. It goes as a user message
# (Qwen's chat templates reject a system message after the first one), so it says it is not the
# director's.
REVIEW_PREFIX = "Automatic review (not from the director): "

# Turns that end this way are never held for the verifier: their text goes out before their error.
NOT_VERIFIED = ("length", "content_filter")

# Same words as respuesta_fallida (chat/routes.py): to the director both are a failed answer.
EMPTY_ANSWER = "No pudimos responder ahora. Inténtalo de nuevo en unos segundos."

LIMIT_REACHED = (
    "No pude terminar de responder: la pregunta necesitó más consultas de las que "
    "puedo hacer en una sola respuesta. Intenta preguntarlo por partes."
)

# What the model reads when it calls sin_herramienta with a scoped set of tools: the missing data
# may be in a tool it was not shown, so every tool is mounted for its next turn instead.
WIDENED_NOTE = (
    "Not run: every tool is now available. Answer with the data tools; call sin_herramienta "
    "again only if none of them holds that data."
)


@dataclasses.dataclass(frozen=True)
class PendingAnswer:
    """A final answer the verifier has not passed yet: the assistant message as the model returned
    it, the text the director would read, and the turn's stop reason. repair_failure says why a
    repair left this draft as it was (repair_error, repair_length, repair_vacia, …)."""

    message: dict[str, Any]
    text: str
    stop_reason: str | None
    repair_failure: str | None = None


class ChatState(TypedDict):
    # The whole thread.
    messages: Annotated[list[dict[str, Any]], operator.add]
    # Per question (question_input resets them).
    model_calls: int
    stop_reason: str | None
    # The router's route for the question (None without a router), and the tools mounted for the
    # agent (None: every tool). A checkpoint written before they existed has neither, so they are
    # read with state.get.
    route: dict[str, Any] | None
    tool_names: list[str] | None
    # The verifier's repairs of this question: 0, or 1 once it asked for one.
    repair_attempts: int
    # In memory only: an UntrackedValue is never written to a checkpoint, nor are its writes. The
    # final draft the verifier has not passed yet, and the instruction of the repair the agent
    # makes next. Read with state.get: a run that never wrote them has neither.
    pending_answer: Annotated[PendingAnswer | None, UntrackedValue]
    repair_note: Annotated[str | None, UntrackedValue]
    # Per-question visual block accounting (in memory only): how many blocks were already
    # emitted via mostrar_bloque=true and the candidate blocks built by data tools in this turn
    # for deterministic rescue when the director asked for a visual or the text promises one.
    emitted_blocks: Annotated[int, UntrackedValue]
    candidate_blocks: Annotated[list[dict[str, Any]], UntrackedValue]


def question_input(question: str) -> dict[str, Any]:
    """The graph's input for one question: the director's message, and every per-question field
    of the state reset."""
    return {
        "messages": [{"role": "user", "content": question}],
        "model_calls": 0,
        "stop_reason": None,
        "route": None,
        "tool_names": None,
        "repair_attempts": 0,
        "pending_answer": None,
        "repair_note": None,
        "emitted_blocks": 0,
        "candidate_blocks": [],
    }


def question_config(
    *,
    key: str,
    school: str | SchoolContext,
    db: Any,
    ctx: Any,
    trace: QuestionTrace,
    deps: Any,
) -> RunnableConfig:
    """The graph's config for one question: its LangGraph thread (thread_key), the school the
    system prompt is built for, the database and request context the tools run with, the
    question's trace and the tools' dependencies."""
    return {
        "configurable": {
            "thread_id": key,
            "school": school,
            "db": db,
            "ctx": ctx,
            "trace": trace,
            "deps": deps,
        }
    }


def thread_key(user_id: Any, thread_id: Any) -> str:
    """The LangGraph thread id: the checkpoints table has no RLS, so the director is always part
    of the key."""
    return f"{user_id}:{thread_id}"


def has_tool_calls(message: dict[str, Any]) -> bool:
    return message["role"] == "assistant" and bool(message.get("tool_calls"))


def hold_turn_text(turn: ModelTurn, held: str, emit: Callable[[str], None]) -> ModelTurn:
    """Release or drop the text a model turn wrote, once the turn has ended.

    A turn's text is held back while it streams, because only its end says whether it also calls
    tools. Text written next to a tool call is written before the model has seen any data: some
    models fill it with invented figures and then apologise for them after the tool result. So it
    never reaches the director, and the history keeps the call with no content, so the model does
    not re-read those figures on its next turn. A turn without tool calls is the answer: its text
    is released whole. An empty answer is not emitted: the agent reports it as an error.
    """
    if has_tool_calls(turn.message):
        if turn.message.get("content") is None:
            return turn
        return dataclasses.replace(turn, message={**turn.message, "content": None})
    if held.strip():
        emit(held)
    return turn


def tool_input(arguments: str) -> tuple[Any, bool]:
    """A tool call's arguments arrive as a JSON string. Returns (input, ok); an
    empty string is no input, and anything that is not JSON is answered as a
    tool error so the model can try again."""
    if not arguments.strip():
        return {}, True
    try:
        return json.loads(arguments), True
    except ValueError:
        return None, False


def _trace(configurable: dict[str, Any]) -> QuestionTrace:
    return configurable.get("trace") or no_question


def _last_question(messages: list[dict[str, Any]]) -> str:
    for msg in reversed(messages):
        if msg.get("role") == "user" and isinstance(msg.get("content"), str):
            return msg["content"]
    return ""


def _finalize_block(block: dict[str, Any], question: str) -> dict[str, Any]:
    """When the director explicitly asked for a table (and not a chart), convert visual blocks into
    a standalone `tabla` block so tables render directly without chart chrome or toggles."""
    return as_table(block) if director_requested_table(question) else block


def _select_rescued_block(
    question: str,
    answer_text: str,
    candidates: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Deterministically pick the latest eligible candidate block when no block was emitted via
    mostrar_bloque=true, yet the director explicitly requested a visual/full list or the answer
    text promises a chart, table or link below.

    Large lists (>15 rows/groups) are never rescued for plain count/who questions unless the
    director asked for the full list/chart or the assistant text promises the link/table below.
    """
    if not candidates:
        return None
    asked_visual = director_requested_visual(question)
    asked_full = director_requested_full_list(question)
    promised = promises_visual_block(answer_text) is not None
    if not (asked_visual or asked_full or promised):
        return None
    for block in reversed(candidates):
        if is_large_block(block):
            if asked_full or asked_visual or promised:
                return block
        elif asked_visual or promised:
            return block
    return None


def _last_round_without_answer(messages: list[dict[str, Any]]) -> bool:
    """Whether a tool of the question's last round asked to clarify or had no data: the answer is
    then a question or a "no data", not a reading of an earlier candidate block. A clarification
    the model already settled with another call does not count."""
    for message in reversed(messages):
        if message.get("role") != "tool":
            return False
        try:
            result = json.loads(message["content"])
        except ValueError:
            continue
        if isinstance(result, dict) and {"necesita_aclaracion", "sin_datos"} & result.keys():
            return True
    return False


def _suggest_visuals(state: ChatState, emitted: int, writer: Callable[[Any], None]) -> None:
    """After a final answer that showed no block, offer the chart a silent call left behind. It has
    its own kind and leaves emitted_blocks alone: nothing is drawn until the director clicks, so
    neither the verifier nor the evaluation may take it for a shown block. `state` is the one the
    node received: its messages end with the last tool round."""
    if emitted > 0 or _last_round_without_answer(state["messages"]):
        return
    suggestion = visual_suggestions(state.get("candidate_blocks") or [])
    if suggestion is not None:
        writer({"kind": "visual_suggestions", "block": suggestion})


def build_graph(
    llm: LLM,
    max_model_calls: int,
    checkpointer: Any,
    *,
    router: Router | None = None,
    router_timeout: float = 30.0,
    verify: bool = False,
):
    """The compiled graph. With a router, each question goes through it first; router_timeout
    bounds its whole call (CHAT_ROUTER_TIMEOUT). With verify (CHAT_VERIFIER_ENABLED), the final
    draft goes through the verifier node before the director reads it."""

    def system_prompt(state: ChatState, configurable: dict[str, Any]) -> str:
        """The tools the router mounted and the prompt scoped to them; the full prompt without a
        router, when it failed, or when the policy chose the full set."""
        tool_names = state.get("tool_names")
        route = state.get("route") or {}
        if tool_names is None:
            return build_system_prompt(configurable["school"])
        return build_system_prompt(
            configurable["school"],
            tools=tool_names,
            mode=route.get("response_mode"),
            asks_suggestions=route.get("asks_suggestions"),
        )

    def close_conversation(question: str, recent: str, trace: QuestionTrace) -> dict[str, Any]:
        """A closing («no, gracias», «listo») in a thread with earlier turns: the fixed
        CLOSING_REPLY, with no router, agent or tool call."""
        writer = get_stream_writer()
        route = {
            **RouteDecision(routes=(), response_mode=None, asks_suggestions=None).as_dict(),
            "tools": [],
            "full_set": None,
            "short_circuit": True,
            "closing": True,
            "widened": False,
        }
        with trace.router(question, recent) as span:
            span.result(route)
        writer({"kind": "route", **route})
        writer({"kind": "text", "delta": CLOSING_REPLY})
        return {
            "messages": [{"role": "assistant", "content": CLOSING_REPLY}],
            "stop_reason": "cierre",
            "route": route,
            "tool_names": [],
        }

    async def route_question(state: ChatState, config: RunnableConfig) -> dict[str, Any]:
        assert router is not None
        writer = get_stream_writer()
        configurable = config.get("configurable", {})
        trace = _trace(configurable)
        question = str(state["messages"][-1].get("content") or "")
        # Sanitized with the question, so an unanswered question of a failed turn is dropped.
        history = sanitize_messages(state["messages"])[:-1]
        recent = recent_turns(history)
        # A closing («no, gracias») after any earlier turn gets the fixed reply. Any closing
        # question (a clarification or an offer) vetoes the out-of-scope shortcut; only a real
        # clarification carries the earlier turn's tools over.
        last_asked = last_assistant_asked(history)
        clarified = last_turn_clarified(history)
        if history and ends_conversation(question, last_asked=last_asked):
            return close_conversation(question, recent, trace)
        started = time.monotonic()
        with trace.router(question, recent) as span:
            try:
                decision = await asyncio.wait_for(router.route(question, recent), router_timeout)
            except Exception as exc:
                reason = fallback_reason(exc)
                log.warning(
                    "chat router failed (%s): every tool is mounted",
                    reason,
                    exc_info=reason.startswith("error:"),
                )
                decision = RouteDecision.failed(
                    reason, latency_ms=int((time.monotonic() - started) * 1000)
                )
            short_circuit = (
                decision.fallback is None
                and decision.routes == ("out_of_scope",)
                and not last_asked
                and may_short_circuit(question, has_history=bool(history))
            )
            if short_circuit:
                tool_names: list[str] | None = [n for n in REGISTRY if n in BASE_TOOLS]
                full_set: str | None = None
            else:
                tool_names, full_set = mounted_tools(decision, previous_tools(history), clarified)
            route = {
                **decision.as_dict(),
                "tools": tool_names,
                "full_set": full_set,
                "short_circuit": short_circuit,
                "closing": False,
                "widened": False,
            }
            span.result(route)
        writer({"kind": "route", **route})
        if decision.model:
            # The router's call is a model call like the agent's: the route saves its tokens in
            # chat.messages and chat-eval counts them, from this one chunk. The agent's usage
            # comes later, so the message records the chat's model.
            writer(
                {
                    "kind": "usage",
                    "model": decision.model,
                    "input_tokens": decision.input_tokens,
                    "output_tokens": decision.output_tokens,
                }
            )
        if not short_circuit:
            return {"route": route, "tool_names": tool_names}

        # The same events as the tools node's fuera_de_alcance, so the bank, the checks and the
        # stream see one out-of-scope answer whichever node gave it. No model call is made.
        name = OUT_OF_SCOPE_TOOL.name
        tool_in = {"origen": "router"}
        result = {"respuesta": OUT_OF_SCOPE}
        writer({"kind": "status", "texto": TOOL_STATUS.get(name, "Consultando…")})
        with trace.tool(name, tool_in) as tool_span:
            tool_span.result(result, False)
        writer(
            {
                "kind": "tool_call",
                "name": name,
                "input": tool_in,
                "result": result,
                "is_error": False,
            }
        )
        writer({"kind": "text", "delta": OUT_OF_SCOPE})
        return {
            "messages": [{"role": "assistant", "content": OUT_OF_SCOPE}],
            "stop_reason": "fuera_de_alcance",
            "route": route,
            "tool_names": tool_names,
        }

    async def agent(state: ChatState, config: RunnableConfig) -> dict[str, Any]:
        if state.get("repair_note"):
            return await repair(state, config)
        writer = get_stream_writer()
        if state["model_calls"] >= max_model_calls:
            writer({"kind": "text", "delta": LIMIT_REACHED})
            return {
                "messages": [{"role": "assistant", "content": LIMIT_REACHED}],
                "stop_reason": "limit",
            }

        configurable = config.get("configurable", {})
        # The turn's text is held until the turn ends (hold_turn_text). A model that writes
        # «fuera_de_alcance» instead of calling it is answered as if it had called it: the
        # director never reads the tool's name (chat/scope_text.py).
        held: list[str] = []
        guard = ScopeTextGuard(held.append)
        if state["model_calls"] > 0:
            # After a tool round the model reads the results and writes: say so, instead of
            # leaving the last tool's status on screen while it works.
            writer({"kind": "status", "texto": WRITING})
        # Sanitize first, so the compaction counts only real turns.
        history = compact_messages(sanitize_messages(state["messages"]))
        system = system_prompt(state, configurable)
        available_tools = scoped_tools(state.get("tool_names"))
        turn = await llm.respond(system, history, available_tools, guard.feed)
        turn = guard.finish(turn)
        calls_used = 1
        held_text = "".join(held)
        question = _last_question(state["messages"])
        # If the director explicitly asked for a chart/table and the model answered on turn 0
        # without calling any tool (e.g. recycling numbers from earlier turns), nudge once so
        # it invokes a data tool with mostrar_bloque=true. Clarifying questions without a chart
        # promise pass through untouched.
        if (
            state["model_calls"] == 0
            and state["model_calls"] + 1 < max_model_calls
            and bool(available_tools)
            and not has_tool_calls(turn.message)
            and turn.stop_reason not in NOT_VERIFIED
            and not is_empty_answer(turn.message)
            and director_requested_visual(question)
            and (promises_visual_block(held_text) is not None or "?" not in held_text)
        ):
            _trace(configurable).model_turn(turn)
            writer(
                {
                    "kind": "usage",
                    "model": turn.model,
                    "input_tokens": turn.input_tokens,
                    "output_tokens": turn.output_tokens,
                }
            )
            held = []
            guard = ScopeTextGuard(held.append)
            retry_history = [
                *history,
                turn.message,
                {"role": "user", "content": VISUAL_TOOL_RETRY},
            ]
            turn = await llm.respond(system, retry_history, available_tools, guard.feed)
            turn = guard.finish(turn)
            held_text = "".join(held)
            calls_used += 1
        # With the verifier, a final answer is released into `released` instead of the stream:
        # the verifier emits it once it passes. A cut or refused turn is never held, so its text
        # still goes out before its error.
        released: list[str] = []
        defer = verify and turn.stop_reason not in NOT_VERIFIED
        emitted = state.get("emitted_blocks") or 0
        rescued_now: dict[str, Any] | None = None
        if not defer and not has_tool_calls(turn.message) and turn.stop_reason not in NOT_VERIFIED:
            if emitted == 0:
                rescued_now = _select_rescued_block(
                    question,
                    held_text,
                    state.get("candidate_blocks") or [],
                )
                if rescued_now is not None:
                    rescued_now = _finalize_block(rescued_now, question)
            if emitted > 0 or rescued_now is not None:
                fixed_text = fix_block_position(held_text)
                if fixed_text != held_text:
                    held_text = fixed_text
                    turn = dataclasses.replace(
                        turn, message={**turn.message, "content": fixed_text}
                    )
        turn = hold_turn_text(
            turn,
            held_text,
            released.append if defer else lambda text: writer({"kind": "text", "delta": text}),
        )
        _trace(configurable).model_turn(turn)
        writer(
            {
                "kind": "usage",
                "model": turn.model,
                "input_tokens": turn.input_tokens,
                "output_tokens": turn.output_tokens,
            }
        )
        if is_empty_answer(turn.message):
            # An empty stream is a failure, not an answer: the director gets the error and
            # «Reintentar», the bank marks it parcial, and the history keeps no empty message.
            writer({"kind": "error", "codigo": "respuesta_vacia", "mensaje": EMPTY_ANSWER})
            return {"model_calls": state["model_calls"] + calls_used, "stop_reason": "vacia"}
        if defer and not has_tool_calls(turn.message):
            # The final draft waits for the verifier; the history gets it only from there.
            return {
                "pending_answer": PendingAnswer(turn.message, "".join(released), turn.stop_reason),
                "model_calls": state["model_calls"] + calls_used,
                "stop_reason": turn.stop_reason,
            }
        if turn.stop_reason == "content_filter":
            writer(
                {
                    "kind": "error",
                    "codigo": "rechazada",
                    "mensaje": "No puedo responder esa pregunta.",
                }
            )
        elif turn.stop_reason == "length" and not has_tool_calls(turn.message):
            writer({"kind": "error", "codigo": "cortada", "mensaje": CUT_OFF})
        if rescued_now is not None:
            writer({"kind": "block", "block": rescued_now})
            emitted = 1
        if not has_tool_calls(turn.message) and turn.stop_reason not in NOT_VERIFIED:
            _suggest_visuals(state, emitted, writer)
        return {
            "messages": [turn.message],
            "model_calls": state["model_calls"] + calls_used,
            "stop_reason": turn.stop_reason,
            "emitted_blocks": emitted,
        }

    async def repair(state: ChatState, config: RunnableConfig) -> dict[str, Any]:
        """The verifier's one repair: the model reads its draft and the instruction that names
        what broke, with no tools, and writes the whole answer again. A clean turn becomes the
        new draft; anything else (an error, a cut or refused turn, an empty one, a tool call)
        keeps the original draft, with why."""
        writer = get_stream_writer()
        configurable = config.get("configurable", {})
        pending = state.get("pending_answer")
        assert pending is not None
        note = state.get("repair_note") or ""
        writer({"kind": "status", "texto": REVIEWING})
        if state["model_calls"] >= max_model_calls:
            return {
                "repair_note": None,
                "pending_answer": dataclasses.replace(pending, repair_failure="sin_presupuesto"),
            }
        history = compact_messages(sanitize_messages(state["messages"]))
        messages = [*history, pending.message, {"role": "user", "content": REVIEW_PREFIX + note}]
        collect: list[str] = []
        try:
            turn = await llm.respond(
                system_prompt(state, configurable), messages, [], collect.append
            )
        except Exception:
            log.warning("the repair of a draft failed: the draft goes out as it was", exc_info=True)
            return {
                "repair_note": None,
                "pending_answer": dataclasses.replace(pending, repair_failure="repair_error"),
                "model_calls": state["model_calls"] + 1,
            }
        _trace(configurable).model_turn(turn)
        writer(
            {
                "kind": "usage",
                "model": turn.model,
                "input_tokens": turn.input_tokens,
                "output_tokens": turn.output_tokens,
            }
        )
        if has_tool_calls(turn.message):
            failure: str | None = "repair_tool_calls"
        elif is_empty_answer(turn.message):
            failure = "repair_vacia"
        elif turn.stop_reason in NOT_VERIFIED:
            failure = f"repair_{turn.stop_reason}"
        else:
            failure = None
        if failure is not None:
            log.warning("the repair of a draft ended %s: the draft goes out as it was", failure)
            fixed = dataclasses.replace(pending, repair_failure=failure)
        else:
            # A repair that kept its draft and appended «Corrección: …» goes out as the
            # corrected answer only.
            text = strip_correction_preamble("".join(collect))
            message = (
                turn.message if text == "".join(collect) else {**turn.message, "content": text}
            )
            fixed = PendingAnswer(message, text, turn.stop_reason)
        return {
            "pending_answer": fixed,
            "repair_note": None,
            "model_calls": state["model_calls"] + 1,
        }

    async def verifier(state: ChatState, config: RunnableConfig) -> dict[str, Any]:
        """The final draft against the hard rules of the text. It passes: emitted and appended.
        It breaks a rule, before any repair and with a model call left: one repair. Otherwise it
        is emitted and appended anyway, and the verdict says why it was not resolved."""
        writer = get_stream_writer()
        configurable = config.get("configurable", {})
        pending = state.get("pending_answer")
        assert pending is not None
        attempt = state.get("repair_attempts") or 0
        emitted = state.get("emitted_blocks") or 0
        candidates = state.get("candidate_blocks") or []
        question = _last_question(state["messages"])
        rescued = None if emitted > 0 else _select_rescued_block(question, pending.text, candidates)
        if rescued is not None:
            rescued = _finalize_block(rescued, question)
        results, sources = answer_sources(state["messages"], configurable.get("school"))
        has_block = bool(emitted > 0 or rescued is not None)
        violations = verify_answer(
            pending.text, results=results, sources=sources, has_block=has_block
        )
        local = False
        if violations and all(v.rule in _LOCAL_REPAIR_RULES for v in violations):
            # Numbered lists of people and "se muestra arriba" block-position slips are fixed
            # deterministically without another model call.
            text = fix_local_rules(pending.text, violations)
            if not verify_answer(text, results=results, sources=sources, has_block=has_block):
                first = {
                    "attempt": attempt,
                    "outcome": "repairing_locally",
                    "violations": [v.as_dict() for v in violations],
                    "reason": None,
                }
                _trace(configurable).verification({**first, "draft": pending.text})
                writer({"kind": "verification", **first})
                message = {**pending.message, "content": text}
                pending = dataclasses.replace(pending, message=message, text=text)
                violations = []
                local = True
        reason: str | None = None
        if not violations:
            outcome = "repaired" if attempt or local else "passed"
        elif attempt == 0 and state["model_calls"] < max_model_calls:
            outcome = "repairing"
        else:
            outcome = "unresolved"
            reason = pending.repair_failure or ("sigue_fallando" if attempt else "sin_presupuesto")
        check: dict[str, Any] = {
            "attempt": attempt,
            "outcome": outcome,
            "violations": [v.as_dict() for v in violations],
            "reason": reason,
            **({"local": True} if local else {}),
        }
        _trace(configurable).verification({**check, "draft": pending.text})
        writer({"kind": "verification", **check})
        if outcome == "repairing":
            return {"repair_attempts": 1, "repair_note": correction(violations)}
        if emitted == 0 and rescued is not None:
            writer({"kind": "block", "block": rescued})
            emitted = 1
        writer({"kind": "text", "delta": pending.text})
        _suggest_visuals(state, emitted, writer)
        return {
            "messages": [pending.message],
            "pending_answer": None,
            "stop_reason": pending.stop_reason,
            "emitted_blocks": emitted,
        }

    async def tools(state: ChatState, config: RunnableConfig) -> dict[str, Any]:
        writer = get_stream_writer()
        configurable = config.get("configurable", {})
        calls: list[dict[str, Any]] = state["messages"][-1]["tool_calls"]
        # A stage the director never named is dropped from the arguments: the tool then offers
        # primaria and secundaria and the chat asks (chat/tools/resolve.py).
        said = " ".join(
            m["content"]
            for m in state["messages"]
            if m["role"] == "user" and isinstance(m.get("content"), str)
        )
        trace = _trace(configurable)

        if any(call["function"]["name"] == OUT_OF_SCOPE_TOOL.name for call in calls):
            # Short-circuit: run no database queries and emit no blocks, while still answering
            # every tool_call_id so later turns never see an orphaned tool call.
            writer(
                {
                    "kind": "status",
                    "texto": TOOL_STATUS.get(OUT_OF_SCOPE_TOOL.name, "Consultando…"),
                }
            )
            results: list[dict[str, Any]] = []
            for call in calls:
                name = call["function"]["name"]
                tool_in, ok = tool_input(call["function"]["arguments"])
                if ok:
                    tool_in = drop_unsaid_stage(tool_in, said)
                with trace.tool(name, tool_in) as span:
                    outcome = (
                        ToolOutcome(result={"respuesta": OUT_OF_SCOPE})
                        if name == OUT_OF_SCOPE_TOOL.name
                        else ToolOutcome(result={"omitido": "fuera_de_alcance"})
                    )
                    span.result(outcome.result, outcome.is_error)
                writer(
                    {
                        "kind": "tool_call",
                        "name": name,
                        "input": tool_in,
                        "result": outcome.result,
                        "is_error": outcome.is_error,
                    }
                )
                results.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": json.dumps(outcome.result, ensure_ascii=False, default=str),
                    }
                )
            # The fixed answer is the code's, word for word: the model writes nothing.
            writer({"kind": "text", "delta": OUT_OF_SCOPE})
            return {
                "messages": [*results, {"role": "assistant", "content": OUT_OF_SCOPE}],
                "stop_reason": "fuera_de_alcance",
            }

        last_status: str | None = None
        for call in calls:
            status = TOOL_STATUS.get(call["function"]["name"], "Consultando…")
            if status != last_status:
                writer({"kind": "status", "texto": status})
                last_status = status

        sem = asyncio.Semaphore(MAX_PARALLEL_TOOLS)
        db = configurable["db"]
        ctx = configurable["ctx"]
        # With a scoped set of tools, sin_herramienta may only mean the model was not shown the
        # tool it needed. Unless the router said the data is missing, it is not run (and not
        # reported, so the bank does not record a missing tool): the model reads WIDENED_NOTE and
        # gets every tool and the full prompt on its next turn.
        route = state.get("route") or {}
        widen = state.get("tool_names") is not None and "missing_data" not in (
            route.get("routes") or []
        )
        widened = False

        async def run_one(call: dict[str, Any]) -> tuple[dict[str, Any], Any, ToolOutcome]:
            name = call["function"]["name"]
            tool_in, ok = tool_input(call["function"]["arguments"])
            if ok:
                tool_in = drop_unsaid_stage(tool_in, said)
            async with sem:
                with trace.tool(name, tool_in) as span:
                    if widen and name == NO_TOOL_TOOL.name:
                        outcome = ToolOutcome(result={"nota": WIDENED_NOTE})
                    elif not ok:
                        outcome = ToolOutcome(
                            result={"error": "the arguments are not valid JSON"}, is_error=True
                        )
                    else:
                        try:
                            # Each parallel call opens its own read-only transaction as mawta_chat:
                            # whatever the model asks for can only read chat_api.
                            async with db.chat_tx(ctx) as conn:
                                outcome = await run_tool(
                                    name, tool_in, conn, configurable.get("deps")
                                )
                        except Exception:
                            log.exception("tool %s failed", name)
                            outcome = ToolOutcome(
                                result={"error": "the query failed"}, is_error=True
                            )
                    span.result(outcome.result, outcome.is_error)
            return call, tool_in, outcome

        outcomes = await asyncio.gather(*(run_one(call) for call in calls))

        results = []
        emitted = state.get("emitted_blocks") or 0
        candidates = list(state.get("candidate_blocks") or [])
        question = _last_question(state["messages"])
        for call, tool_in, outcome in outcomes:
            name = call["function"]["name"]
            # Only a call that asked to show its block reaches the director immediately; blocks
            # built by silent calls are kept in candidate_blocks for deterministic rescue if the
            # director asked for a visual or the final answer promises one below.
            if block_requested(tool_in) and outcome.blocks:
                for shown in outcome.blocks:
                    writer({"kind": "block", "block": _finalize_block(shown, question)})
                emitted += len(outcome.blocks)
            elif outcome.candidate_blocks:
                candidates.extend(outcome.candidate_blocks)
            if widen and name == NO_TOOL_TOOL.name:
                widened = True
            else:
                writer(
                    {
                        "kind": "tool_call",
                        "name": name,
                        "input": tool_in,
                        "result": outcome.result,
                        "is_error": outcome.is_error,
                    }
                )
            # An error is said in the content itself: the format has no
            # is_error flag.
            results.append(
                {
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": json.dumps(outcome.result, ensure_ascii=False, default=str),
                }
            )
        if not widened:
            return {
                "messages": results,
                "emitted_blocks": emitted,
                "candidate_blocks": candidates,
            }
        route = {**route, "tools": None, "full_set": "widened", "widened": True}
        writer({"kind": "route", **route})
        return {
            "messages": results,
            "route": route,
            "tool_names": None,
            "emitted_blocks": emitted,
            "candidate_blocks": candidates,
        }

    # A tool call is always answered with its tool message, even after a
    # truncated or refused turn: a history with an unanswered tool call is
    # rejected by the API on the next question.
    def after_agent(state: ChatState) -> Literal["tools", "verifier", "__end__"]:
        if state.get("pending_answer") is not None:
            return "verifier"
        if state["stop_reason"] != "limit" and has_tool_calls(state["messages"][-1]):
            return "tools"
        return "__end__"  # END; a Literal, so LangGraph can draw the edge

    def after_verifier(state: ChatState) -> Literal["agent", "__end__"]:
        return "agent" if state.get("repair_note") else "__end__"

    def after_tools(state: ChatState) -> Literal["agent", "__end__"]:
        return "__end__" if state["stop_reason"] == "fuera_de_alcance" else "agent"

    def after_router(state: ChatState) -> Literal["agent", "__end__"]:
        return "__end__" if state["stop_reason"] in ("fuera_de_alcance", "cierre") else "agent"

    graph = StateGraph(ChatState)
    # LangGraph's own signatures leave some generics unresolved (CachePolicy,
    # BaseCheckpointSaver) in parameters this graph does not use.
    graph.add_node("agent", agent)  # pyright: ignore[reportUnknownMemberType]
    graph.add_node("tools", tools)  # pyright: ignore[reportUnknownMemberType]
    if router is None:
        graph.add_edge(START, "agent")
    else:
        graph.add_node("router", route_question)  # pyright: ignore[reportUnknownMemberType]
        graph.add_edge(START, "router")
        graph.add_conditional_edges("router", after_router, ["agent", END])
    if verify:
        graph.add_node("verifier", verifier)  # pyright: ignore[reportUnknownMemberType]
        graph.add_conditional_edges("agent", after_agent, ["tools", "verifier", END])
        graph.add_conditional_edges("verifier", after_verifier, ["agent", END])
    else:
        graph.add_conditional_edges("agent", after_agent, ["tools", END])
    graph.add_conditional_edges("tools", after_tools, ["agent", END])
    return graph.compile(checkpointer=checkpointer)  # pyright: ignore[reportUnknownMemberType]
