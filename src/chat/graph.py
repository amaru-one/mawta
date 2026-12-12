"""The chat's LangGraph graph: one agent with tools, agent <-> tools, until it answers.

It stays a single agent: a classifier or a number verifier is
added only if the evaluation shows the agent needs one. Later levels add nodes
around these two without rewriting them (roadmap principle 4). In one answer the
agent may chain several tool rounds (read silently, then look closer, then show
a block), up to CHAT_MAX_MODEL_CALLS model calls; the system prompt is in
chat/prompt.py.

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
from collections.abc import Callable
from typing import Annotated, Any, Literal, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.config import get_stream_writer
from langgraph.graph import START, StateGraph

from chat.compaction import compact_messages, is_empty_answer, sanitize_messages
from chat.llm import LLM, ModelTurn
from chat.prompt import SchoolContext, build_system_prompt
from chat.scope_text import ScopeTextGuard
from chat.tools import TOOL_STATUS, TOOLS, ToolOutcome, block_requested, run_tool
from chat.tools.resolve import drop_unsaid_stage
from chat.tools.scope import OUT_OF_SCOPE, OUT_OF_SCOPE_TOOL
from chat.tracing import QuestionTrace, no_question

log = logging.getLogger(__name__)

# Bounds per-turn concurrent DB transactions so one multi-tool turn cannot exhaust the pool.
MAX_PARALLEL_TOOLS = 4

CUT_OFF = "La respuesta quedó incompleta. Intenta preguntarlo de forma más breve o por partes."

WRITING = "Redactando la respuesta…"

# Same words as respuesta_fallida (chat/routes.py): to the director both are a failed answer.
EMPTY_ANSWER = "No pudimos responder ahora. Inténtalo de nuevo en unos segundos."

LIMIT_REACHED = (
    "No pude terminar de responder: la pregunta necesitó más consultas de las que "
    "puedo hacer en una sola respuesta. Intenta preguntarlo por partes."
)


class ChatState(TypedDict):
    messages: Annotated[list[dict[str, Any]], operator.add]
    model_calls: int
    stop_reason: str | None


def question_input(question: str) -> dict[str, Any]:
    """The graph's input for one question: the director's message, and every per-question field
    of the state reset."""
    return {
        "messages": [{"role": "user", "content": question}],
        "model_calls": 0,
        "stop_reason": None,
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


def build_graph(llm: LLM, max_model_calls: int, checkpointer: Any):
    async def agent(state: ChatState, config: RunnableConfig) -> dict[str, Any]:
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
        system = build_system_prompt(configurable["school"])
        turn = await llm.respond(system, history, TOOLS, guard.feed)
        turn = hold_turn_text(
            guard.finish(turn),
            "".join(held),
            lambda text: writer({"kind": "text", "delta": text}),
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
            return {"model_calls": state["model_calls"] + 1, "stop_reason": "vacia"}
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
        return {
            "messages": [turn.message],
            "model_calls": state["model_calls"] + 1,
            "stop_reason": turn.stop_reason,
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

        async def run_one(call: dict[str, Any]) -> tuple[dict[str, Any], Any, ToolOutcome]:
            name = call["function"]["name"]
            tool_in, ok = tool_input(call["function"]["arguments"])
            if ok:
                tool_in = drop_unsaid_stage(tool_in, said)
            async with sem:
                with trace.tool(name, tool_in) as span:
                    if not ok:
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
        for call, tool_in, outcome in outcomes:
            name = call["function"]["name"]
            # Only a call that asked to show its block reaches the director (and is saved
            # with the message): the tools already hold theirs back otherwise, and this keeps
            # it so for any tool that forgets.
            if block_requested(tool_in):
                for shown in outcome.blocks:
                    writer({"kind": "block", "block": shown})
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
        return {"messages": results}

    # A tool call is always answered with its tool message, even after a
    # truncated or refused turn: a history with an unanswered tool call is
    # rejected by the API on the next question.
    def after_agent(state: ChatState) -> Literal["tools", "__end__"]:
        if state["stop_reason"] != "limit" and has_tool_calls(state["messages"][-1]):
            return "tools"
        return "__end__"  # END; a Literal, so LangGraph can draw the edge

    def after_tools(state: ChatState) -> Literal["agent", "__end__"]:
        return "__end__" if state["stop_reason"] == "fuera_de_alcance" else "agent"

    graph = StateGraph(ChatState)
    # LangGraph's own signatures leave some generics unresolved (CachePolicy,
    # BaseCheckpointSaver) in parameters this graph does not use.
    graph.add_node("agent", agent)  # pyright: ignore[reportUnknownMemberType]
    graph.add_node("tools", tools)  # pyright: ignore[reportUnknownMemberType]
    graph.add_edge(START, "agent")
    graph.add_conditional_edges("agent", after_agent)
    graph.add_conditional_edges("tools", after_tools)
    return graph.compile(checkpointer=checkpointer)  # pyright: ignore[reportUnknownMemberType]
