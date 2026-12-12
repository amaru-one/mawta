"""The OpenAI-compatible client and the model settings, without a database."""

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any, cast, final

import pytest
from openai import AsyncOpenAI
from openai.types.chat import ChatCompletionChunk
from pydantic import SecretStr, ValidationError

from agent.llm.providers import parse
from chat.eval.runner import EvalDatabase
from chat.llm import OpenAICompatLLM
from chat.service import ChatService
from cli import chat_eval
from settings import Settings

BASE: dict[str, Any] = {
    "_env_file": None,
    "database_url": "postgres://x",
    "langgraph_database_url": "postgres://y",
}


def chunk(
    delta: dict[str, Any], finish: str | None = None, usage: Any = None
) -> ChatCompletionChunk:
    return ChatCompletionChunk.model_validate(
        {
            "id": "c",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "m",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            "usage": usage,
        }
    )


def usage_chunk() -> ChatCompletionChunk:
    return ChatCompletionChunk.model_validate(
        {
            "id": "c",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "m",
            "choices": [],
            "usage": {"prompt_tokens": 50, "completion_tokens": 7, "total_tokens": 57},
        }
    )


@final
class FakeCompletions:
    def __init__(self, chunks: list[ChatCompletionChunk]) -> None:
        self.chunks = chunks
        self.kwargs: dict[str, Any] = {}

    async def create(self, **kwargs: Any) -> AsyncIterator[ChatCompletionChunk]:
        self.kwargs = kwargs

        async def stream() -> AsyncIterator[ChatCompletionChunk]:
            for c in self.chunks:
                yield c

        return stream()


@final
class FakeClient:
    def __init__(self, chunks: list[ChatCompletionChunk]) -> None:
        self.completions = FakeCompletions(chunks)
        self.chat = self


async def test_stream_assembles_text_and_tool_calls():
    chunks = [
        chunk({"role": "assistant", "content": "Un "}),
        chunk({"content": "momento."}),
        chunk(
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_9",
                        "type": "function",
                        "function": {"name": "secciones_", "arguments": '{"a"'},
                    }
                ]
            }
        ),
        chunk(
            {"tool_calls": [{"index": 0, "function": {"name": "del_colegio", "arguments": ": 1}"}}]}
        ),
        chunk({}, finish="tool_calls"),
        usage_chunk(),
    ]
    fake = FakeClient(chunks)
    llm = OpenAICompatLLM(
        cast(AsyncOpenAI, cast(object, fake)), parse("openrouter:qwen/qwen3"), max_tokens=100
    )
    seen: list[str] = []

    turn = await llm.respond("sys", [{"role": "user", "content": "hola"}], [], seen.append)

    assert seen == ["Un ", "momento."]
    assert turn.message["content"] == "Un momento."
    assert turn.message["tool_calls"] == [
        {
            "id": "call_9",
            "type": "function",
            "function": {"name": "secciones_del_colegio", "arguments": '{"a": 1}'},
        }
    ]
    assert turn.stop_reason == "tool_calls"
    assert (turn.model, turn.input_tokens, turn.output_tokens) == ("openrouter:qwen/qwen3", 50, 7)
    sent = fake.completions.kwargs
    assert sent["model"] == "qwen/qwen3"
    assert sent["messages"][0] == {"role": "system", "content": "sys"}
    assert sent["extra_body"] == {"provider": {"require_parameters": True}}


async def test_a_plain_answer_has_no_tool_calls():
    fake = FakeClient([chunk({"content": "Hola"}, finish="stop")])
    llm = OpenAICompatLLM(
        cast(AsyncOpenAI, cast(object, fake)), parse("local:gemma4:12b-it-qat"), 10
    )

    turn = await llm.respond("s", [], [], lambda _: None)

    assert turn.message == {"role": "assistant", "content": "Hola"}
    assert fake.completions.kwargs["model"] == "gemma4:12b-it-qat"
    assert fake.completions.kwargs["extra_body"] is None


async def test_reasoning_effort_is_sent_only_when_set():
    fake = FakeClient([chunk({"content": "Hola"}, finish="stop")])
    llm = OpenAICompatLLM(cast(AsyncOpenAI, cast(object, fake)), parse("local:m"), 10, "none")

    await llm.respond("s", [], [], lambda _: None)

    assert fake.completions.kwargs["extra_body"] == {
        "reasoning_effort": "none",
        "chat_template_kwargs": {"enable_thinking": False},
    }


async def test_openrouter_is_kept_to_the_precisions_configured():
    fake = FakeClient([chunk({"content": "Hola"}, finish="stop")])
    llm = OpenAICompatLLM(
        cast(AsyncOpenAI, cast(object, fake)), parse("openrouter:z-ai/m"), 10, "", ("fp8",)
    )

    await llm.respond("s", [], [], lambda _: None)

    assert fake.completions.kwargs["extra_body"] == {
        "provider": {"require_parameters": True, "quantizations": ["fp8"], "sort": "price"}
    }


def test_chat_quantizations_are_a_comma_list_of_known_precisions(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CHAT_QUANTIZATIONS", "fp8, bf16")
    assert Settings(**BASE).chat_quantizations == ["fp8", "bf16"]
    monkeypatch.delenv("CHAT_QUANTIZATIONS")
    assert Settings(**BASE).chat_quantizations == []
    monkeypatch.setenv("CHAT_QUANTIZATIONS", "fp9")
    with pytest.raises(ValidationError, match="unknown"):
        Settings(**BASE)


def test_chat_model_must_be_provider_model():
    cfg = Settings(**BASE, chat_model="local:gemma4:12b-it-qat")
    assert str(cfg.chat_model_ref()) == "local:gemma4:12b-it-qat"
    for bad in ("gemma4", "anthropic:claude"):
        with pytest.raises(ValidationError):
            Settings(**BASE, chat_model=bad)


def test_openrouter_needs_its_key():
    # Without the key the app still starts; the chat is just not ready (asking answers
    # chat_unavailable, see test_boundaries), the same as the agents.
    assert not Settings(**BASE, chat_model="openrouter:qwen/qwen3").chat_ready()
    cfg = Settings(**BASE, chat_model="openrouter:qwen/qwen3", openrouter_api_key=SecretStr("k"))
    assert cfg.chat_ready()
    ref = cfg.chat_model_ref()
    assert ref is not None and ref.provider == "openrouter"


def test_a_chat_model_needs_its_memory():
    with pytest.raises(ValidationError, match="LANGGRAPH_DATABASE_URL"):
        Settings(**{**BASE, "langgraph_database_url": ""}, chat_model="local:gemma4")


def test_chat_model_timeout_is_120s_unless_the_environment_says_otherwise(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.delenv("CHAT_MODEL_TIMEOUT", raising=False)
    assert Settings(**BASE).chat_model_timeout == 120.0
    monkeypatch.setenv("CHAT_MODEL_TIMEOUT", "300")
    assert Settings(**BASE).chat_model_timeout == 300.0
    monkeypatch.setenv("CHAT_MODEL_TIMEOUT", "5m")
    assert Settings(**BASE).chat_model_timeout == 300.0
    for bad in ("0", "soon"):
        monkeypatch.setenv("CHAT_MODEL_TIMEOUT", bad)
        with pytest.raises(ValidationError):
            Settings(**BASE)


async def _chat_client(**settings: Any) -> AsyncOpenAI:
    """The model client ChatService.start builds. Without LANGGRAPH_DATABASE_URL it builds the
    model and stops before opening the checkpointer, so no database is needed; the validator
    that asks for it is skipped by model_copy."""
    cfg = Settings(
        **BASE,
        chat_model="local:qwen",
        local_llm_url="http://127.0.0.1:9/v1",
        embedding_model="",
        langfuse_host="",
        **settings,
    ).model_copy(update={"langgraph_database_url": ""})
    service = ChatService(cfg)
    async with AsyncExitStack() as stack:
        await service.start(stack)
    assert isinstance(service.llm, OpenAICompatLLM) and not service.ready
    return service.llm.client


async def test_the_chat_gives_its_model_client_the_configured_timeout(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.delenv("CHAT_MODEL_TIMEOUT", raising=False)
    client = await _chat_client()
    assert client.timeout == 120.0
    assert client.max_retries == 1

    client = await _chat_client(chat_model_timeout=300.0)
    assert client.timeout == 300.0


def test_chat_eval_takes_the_model_timeout_from_the_flag_or_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.chdir(tmp_path)  # no .env: only what this test sets
    monkeypatch.delenv("CHAT_MODEL_TIMEOUT", raising=False)
    db = EvalDatabase("x", "postgres://a", "postgres://b", "postgres://c", "postgres://d")

    def timeout(*argv: str) -> float:
        args = chat_eval._parser().parse_args(["--model", "local:qwen", *argv])  # pyright: ignore[reportPrivateUsage]
        return chat_eval.eval_settings(args, db).chat_model_timeout

    assert timeout() == 120.0
    monkeypatch.setenv("CHAT_MODEL_TIMEOUT", "240")
    assert timeout() == 240.0
    assert timeout("--model-timeout", "10m") == 600.0


async def test_a_call_without_tools_sends_no_tools_key():
    fake = FakeClient([chunk({"content": "Hola"}, finish="stop")])
    llm = OpenAICompatLLM(cast(AsyncOpenAI, cast(object, fake)), parse("local:m"), 10)

    await llm.respond("s", [{"role": "user", "content": "hola"}], [], lambda _: None)
    assert "tools" not in fake.completions.kwargs

    tool = {"type": "function", "function": {"name": "t", "parameters": {"type": "object"}}}
    await llm.respond("s", [{"role": "user", "content": "hola"}], [tool], lambda _: None)
    assert fake.completions.kwargs["tools"] == [tool]
