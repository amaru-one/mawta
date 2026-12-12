"""Setup for the director chat's tests: the test school plus the chat's levels
(tests/fixtures_levels.py) in their own database, a scripted model (and router) instead of a real
one, and an HTTP client rooted at /api/v1/chat.

Ana and Beto are the school's two directors; Quispe is a teacher. Sessions are the same cookie as
the rest of the app: there is no chat token.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import nullcontext
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio

from chat.llm import ModelTurn
from chat.router import RouteDecision
from main import create_app
from tests import fixtures, fixtures_levels
from tests.conftest import COOKIE_NAME, FX, Databases, Login, make_settings, migrated_database

ANA = FX.user_ana
BETO = FX.user_beto
QUISPE = FX.user_quispe
SCHOOL = FX.school

# session(user_id, role="director") -> the Cookie header of a live session
Session = Callable[..., Awaitable[dict[str, str]]]


@pytest.fixture(scope="session")
def databases() -> Iterator[Databases]:
    """The chat's own database: the test school plus its levels. Overrides the API tests' one
    (a session fixture is computed once, so overriding only its loaders would not do)."""
    with migrated_database([fixtures.load, fixtures_levels.load]) as dbs:
        yield dbs


class FakeLLM:
    """Plays back scripted turns and records what it was sent: the messages (calls), the system
    prompt (systems) and the names of the tools (tools) of every call."""

    model: str = "fake-model"

    def __init__(self) -> None:
        self.turns: list[ModelTurn | Exception] = []
        self.calls: list[list[dict[str, Any]]] = []
        self.systems: list[str] = []
        self.tools: list[list[str]] = []

    def script(self, *turns: ModelTurn | Exception) -> None:
        self.turns.extend(turns)

    async def respond(
        self,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_text: Callable[[str], None],
        /,
    ) -> ModelTurn:
        self.calls.append([dict(m) for m in messages])
        self.systems.append(system)
        self.tools.append([t["function"]["name"] for t in tools])
        turn = self.turns.pop(0)
        if isinstance(turn, Exception):
            raise turn
        text = turn.message.get("content") or ""
        for start in range(0, len(text), 7):
            on_text(text[start : start + 7])
        return turn


def decision(
    *routes: str,
    mode: str = "broad",
    suggestions: bool = False,
    model: str = "fake-router",
    input_tokens: int = 900,
    output_tokens: int = 15,
) -> RouteDecision:
    """A router's decision, as ModelRouter returns it."""
    return RouteDecision(
        routes=routes,
        response_mode=mode,
        asks_suggestions=suggestions,
        model=model,
        latency_ms=40,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
    )


class FakeRouter:
    """Plays back scripted decisions (or raises a scripted exception), optionally after a delay,
    and records every call as (question, recent)."""

    def __init__(self, delay: float = 0.0) -> None:
        self.decisions: list[RouteDecision | Exception] = []
        self.calls: list[tuple[str, str]] = []
        self.delay = delay

    def script(self, *decisions: RouteDecision | Exception) -> None:
        self.decisions.extend(decisions)

    async def route(self, question: str, recent: str) -> RouteDecision:
        self.calls.append((question, recent))
        if self.delay:
            await asyncio.sleep(self.delay)
        next_decision = self.decisions.pop(0)
        if isinstance(next_decision, Exception):
            raise next_decision
        return next_decision


class _RecordedSpan:
    def __init__(self, record: dict[str, Any]) -> None:
        self.record = record

    def result(self, *args: Any) -> None:
        self.record["result"] = args[0] if len(args) == 1 else args


class RecordedQuestion:
    """One question as a RecordingTracer saw it: its base system prompt, the router's span, every
    tool span and every verdict of the verifier."""

    trace_id: str | None = None

    def __init__(self, question: str, system: str) -> None:
        self.question = question
        self.system = system
        self.routers: list[dict[str, Any]] = []
        self.tools: list[dict[str, Any]] = []
        self.verifications: list[dict[str, Any]] = []

    def tool(self, name: str, tool_input: Any):
        record: dict[str, Any] = {"name": name, "input": tool_input}
        self.tools.append(record)
        return nullcontext(_RecordedSpan(record))

    def router(self, question: str, recent: str):
        record: dict[str, Any] = {"question": question, "recent": recent}
        self.routers.append(record)
        return nullcontext(_RecordedSpan(record))

    def model_turn(self, turn: ModelTurn) -> None:
        return None

    def verification(self, check: dict[str, Any]) -> None:
        self.verifications.append(check)

    def finish(
        self, *, answer: str, blocks: list[dict[str, Any]], latency_ms: int, stop_reason: str
    ) -> None:
        return None


class RecordingTracer:
    """A tracer that keeps every question in memory, for asserting what the graph traced."""

    def __init__(self) -> None:
        self.questions: list[RecordedQuestion] = []

    def question(self, *, thread_key: str, user_id: str, question: str, system: str):
        recorded = RecordedQuestion(question, system)
        self.questions.append(recorded)
        return nullcontext(recorded)

    def score(self, trace_id: str, *, name: str, value: float, comment: str | None = None) -> None:
        return None


def tool_turn(
    tool_id: str = "call_1", arguments: str = "{}", name: str = "datos_del_colegio"
) -> ModelTurn:
    return ModelTurn(
        message={
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": tool_id,
                    "type": "function",
                    "function": {"name": name, "arguments": arguments},
                }
            ],
        },
        stop_reason="tool_calls",
        model="fake-model",
        input_tokens=100,
        output_tokens=10,
    )


def text_turn(text: str) -> ModelTurn:
    return ModelTurn(
        message={"role": "assistant", "content": text},
        stop_reason="stop",
        model="fake-model",
        input_tokens=150,
        output_tokens=20,
    )


@pytest.fixture
def fake_llm() -> FakeLLM:
    return FakeLLM()


@pytest_asyncio.fixture
async def chat_client_for(
    databases: Databases, tmp_path: Any
) -> AsyncIterator[Callable[..., Awaitable[httpx.AsyncClient]]]:
    """chat_client_for(chat_llm, chat_tracer, chat_router, **settings) -> an httpx client at
    /api/v1/chat on a fresh app. The router runs only with chat_router_enabled=True, the verifier
    only with chat_verifier_enabled=True."""
    from contextlib import AsyncExitStack

    async with AsyncExitStack() as stack:

        async def build(
            chat_llm: Any = None,
            chat_tracer: Any = None,
            chat_router: Any = None,
            **overrides: Any,
        ) -> httpx.AsyncClient:
            app = create_app(
                make_settings(databases, tmp_path, **overrides),
                chat_llm=chat_llm,
                chat_tracer=chat_tracer,
                chat_router=chat_router,
            )
            await stack.enter_async_context(app.router.lifespan_context(app))
            return await stack.enter_async_context(
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test/api/v1/chat"
                )
            )

        yield build


@pytest_asyncio.fixture
async def client(
    chat_client_for: Callable[..., Awaitable[httpx.AsyncClient]], fake_llm: FakeLLM
) -> httpx.AsyncClient:
    return await chat_client_for(fake_llm)


@pytest_asyncio.fixture
async def session(login: Login) -> Session:
    async def make(user_id: UUID, role: str = "director") -> dict[str, str]:
        return {"Cookie": f"{COOKIE_NAME}={await login(user_id, role)}"}

    return make
