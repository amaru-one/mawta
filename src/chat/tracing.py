"""Traces of the director chat: one trace per question, with the system prompt,
every model call, every tool with its input and output, the final answer, latency and tokens.

The chat talks to a small Tracer interface, so the rest of the code never imports Langfuse:
- NoTracer does nothing. It is what runs without LANGFUSE_* (nothing is sent anywhere).
- LangfuseTracer sends to Langfuse Cloud (or any instance LANGFUSE_HOST names). The model calls
  themselves are recorded by Langfuse's wrapper of the openai client (see service.py), nested
  under the question's span because that span is the current OpenTelemetry context while the
  graph runs. The router's call (CHAT_ROUTER_ENABLED) nests the same way under its own span,
  chat.router, a child of the question's. Each verdict of the verifier (CHAT_VERIFIER_ENABLED) is
  a guardrail observation, chat.verifier, and an unresolved one also a score on the trace.

Tests use a recording tracer of their own against this same interface.
"""

import logging
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from typing import Any, Protocol

from chat.llm import ModelTurn

log = logging.getLogger("mawta.chat")

# The characters of a draft a chat.verifier observation keeps.
DRAFT_MAX = 2000


class QuestionTrace(Protocol):
    """One question being answered."""

    @property
    def trace_id(self) -> str | None:
        """Langfuse's id of the trace, or None."""
        ...

    def tool(self, name: str, tool_input: Any) -> AbstractContextManager["ToolSpan"]: ...

    def router(self, question: str, recent: str) -> AbstractContextManager["RouterSpan"]:
        """The router's call for this question (chat/router.py), with what it decided."""
        ...

    def model_turn(self, turn: ModelTurn) -> None: ...

    def verification(self, check: dict[str, Any]) -> None:
        """One verdict of the verifier on the final draft (chat/verifier.py): attempt, outcome
        (passed, repairing, repaired or unresolved), violations, reason and the draft."""
        ...

    def finish(
        self, *, answer: str, blocks: list[dict[str, Any]], latency_ms: int, stop_reason: str
    ) -> None: ...


class ToolSpan(Protocol):
    def result(self, result: Any, is_error: bool) -> None: ...


class RouterSpan(Protocol):
    def result(self, route: dict[str, Any]) -> None:
        """The route the graph took: the router's decision, the tools mounted and why. A route
        with a fallback is a warning: the router failed and every tool was mounted."""
        ...


class Tracer(Protocol):
    def question(
        self, *, thread_key: str, user_id: str, question: str, system: str
    ) -> AbstractContextManager[QuestionTrace]: ...

    def score(
        self,
        trace_id: str,
        *,
        name: str,
        value: float,
        comment: str | None = None,
    ) -> None: ...


# --- nothing -------------------------------------------------------------------------------


class _NoToolSpan:
    def result(self, result: Any, is_error: bool) -> None:
        return None


class _NoRouterSpan:
    def result(self, route: dict[str, Any]) -> None:
        return None


class _NoQuestion:
    trace_id: str | None = None

    def tool(self, name: str, tool_input: Any) -> AbstractContextManager[ToolSpan]:
        return nullcontext(_NoToolSpan())

    def router(self, question: str, recent: str) -> AbstractContextManager[RouterSpan]:
        return nullcontext(_NoRouterSpan())

    def model_turn(self, turn: ModelTurn) -> None:
        return None

    def verification(self, check: dict[str, Any]) -> None:
        return None

    def finish(
        self, *, answer: str, blocks: list[dict[str, Any]], latency_ms: int, stop_reason: str
    ) -> None:
        return None


class NoTracer:
    """Without LANGFUSE_*: the chat behaves exactly as before and sends nothing."""

    def question(
        self, *, thread_key: str, user_id: str, question: str, system: str
    ) -> AbstractContextManager[QuestionTrace]:
        return nullcontext(_NoQuestion())

    def score(
        self,
        trace_id: str,
        *,
        name: str,
        value: float,
        comment: str | None = None,
    ) -> None:
        return None


# --- Langfuse ------------------------------------------------------------------------------


class _LangfuseToolSpan:
    def __init__(self, span: Any) -> None:
        self.span = span

    def result(self, result: Any, is_error: bool) -> None:
        self.span.update(output=result, level="ERROR" if is_error else None)


class _LangfuseRouterSpan:
    def __init__(self, span: Any, question: "_LangfuseQuestion") -> None:
        self.span = span
        self.question = question

    def result(self, route: dict[str, Any]) -> None:
        # The router's call counts in the question's totals like any model turn (its own
        # generation is recorded by Langfuse's openai wrapper).
        if route.get("model") or route.get("input_tokens") or route.get("output_tokens"):
            self.question.model_calls += 1
            self.question.input_tokens += route.get("input_tokens") or 0
            self.question.output_tokens += route.get("output_tokens") or 0
        fallback = route.get("fallback")
        if fallback:
            self.span.update(output=route, level="WARNING", status_message=f"fallback: {fallback}")
        else:
            self.span.update(output=route)


class _LangfuseQuestion:
    def __init__(self, client: Any, span: Any) -> None:
        self.client = client
        self.span = span
        self.model_calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.model: str | None = None

    @property
    def trace_id(self) -> str | None:
        return getattr(self.span, "trace_id", None)

    @contextmanager
    def tool(self, name: str, tool_input: Any) -> Iterator[ToolSpan]:
        with self.client.start_as_current_observation(
            as_type="tool", name=name, input=tool_input
        ) as span:
            yield _LangfuseToolSpan(span)

    @contextmanager
    def router(self, question: str, recent: str) -> Iterator[RouterSpan]:
        with self.client.start_as_current_observation(
            as_type="span", name="chat.router", input={"question": question, "recent": recent}
        ) as span:
            yield _LangfuseRouterSpan(span, self)

    def verification(self, check: dict[str, Any]) -> None:
        # A verdict takes no time of its own: the observation opens and closes around it.
        unresolved = check.get("outcome") == "unresolved"
        reason = str(check.get("reason") or "")
        with self.client.start_as_current_observation(
            as_type="guardrail",
            name="chat.verifier",
            input={"draft": str(check.get("draft") or "")[:DRAFT_MAX]},
            output={k: check.get(k) for k in ("attempt", "outcome", "violations", "reason")},
            level="WARNING" if unresolved else None,
            status_message=f"unresolved: {reason}" if unresolved else None,
        ):
            pass
        if unresolved and self.trace_id is not None:
            try:
                self.client.create_score(
                    trace_id=self.trace_id,
                    name="verifier_unresolved",
                    value=1.0,
                    data_type="BOOLEAN",
                    comment=reason,
                )
            except Exception:
                log.warning("sending score verifier_unresolved to Langfuse failed", exc_info=True)

    def model_turn(self, turn: ModelTurn) -> None:
        # The call itself (prompt, completion, usage) is the generation Langfuse's openai
        # wrapper records; here only the totals of the question.
        self.model_calls += 1
        self.input_tokens += turn.input_tokens
        self.output_tokens += turn.output_tokens
        self.model = turn.model

    def finish(
        self, *, answer: str, blocks: list[dict[str, Any]], latency_ms: int, stop_reason: str
    ) -> None:
        self.span.update(
            output={"answer": answer, "blocks": [b["tipo"] for b in blocks]},
            metadata={
                "model": self.model,
                "model_calls": self.model_calls,
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
                "latency_ms": latency_ms,
                "stop_reason": stop_reason,
            },
        )


class LangfuseTracer:
    """Sends each question to Langfuse as a trace tagged with its thread."""

    def __init__(self, client: Any) -> None:
        self.client = client

    @classmethod
    def connect(cls, *, host: str, public_key: str, secret_key: str) -> "LangfuseTracer":
        from langfuse import Langfuse

        return cls(Langfuse(public_key=public_key, secret_key=secret_key, base_url=host))

    @contextmanager
    def question(
        self, *, thread_key: str, user_id: str, question: str, system: str
    ) -> Iterator[QuestionTrace]:
        from langfuse import propagate_attributes

        with (
            propagate_attributes(session_id=thread_key, user_id=user_id, tags=["chat-director"]),
            self.client.start_as_current_observation(
                as_type="agent",
                name="chat.question",
                input={"question": question, "system": system},
                metadata={"thread": thread_key},
            ) as span,
        ):
            yield _LangfuseQuestion(self.client, span)

    def score(
        self,
        trace_id: str,
        *,
        name: str,
        value: float,
        comment: str | None = None,
    ) -> None:
        try:
            self.client.create_score(
                trace_id=trace_id,
                name=name,
                value=value,
                data_type="BOOLEAN",
                comment=comment,
            )
        except Exception:
            log.warning("sending score %s to Langfuse failed", name, exc_info=True)

    def flush(self) -> None:
        self.client.flush()

    def shutdown(self) -> None:
        self.client.shutdown()


no_question: QuestionTrace = _NoQuestion()


def traced_openai_client() -> type[Any]:
    """Langfuse's drop-in subclass of openai.AsyncOpenAI: same API, every call recorded."""
    from langfuse.openai import (
        AsyncOpenAI as TracedAsyncOpenAI,  # pyright: ignore[reportPrivateImportUsage]
    )

    return TracedAsyncOpenAI
