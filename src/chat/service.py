"""The director chat inside the app: its model, its LangGraph graph and checkpointer, and the limit
on questions answered at once.

The chat is available when it has a model (CHAT_MODEL, or one handed in by the tests) and its
memory (LANGGRAPH_DATABASE_URL). Without them the app runs anyway: listing and managing chats
works, asking answers chat_unavailable.

With CHAT_ROUTER_ENABLED, each question goes through the router first (chat/router.py), on
CHAT_ROUTER_MODEL or the chat's own model. A router whose provider is not configured is left out
with a warning: the chat answers without it. With CHAT_VERIFIER_ENABLED, each final answer goes
through the verifier (chat/verifier.py) before the director reads it.
"""

import asyncio
import logging
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from openai import AsyncOpenAI

from agent.llm.embeddings import Embedder, build_embedder
from agent.llm.openai_compat import OpenAICompat
from agent.llm.providers import client_for, configured
from chat.graph import build_graph
from chat.llm import LLM, OpenAICompatLLM
from chat.router import ModelRouter, Router
from chat.tools import ToolDeps
from chat.tracing import LangfuseTracer, NoTracer, Tracer, traced_openai_client
from errors import AppError
from settings import Settings

log = logging.getLogger("mawta.chat")

# Shutdown waits for the answers in flight one model timeout (CHAT_MODEL_TIMEOUT) plus this.
DRAIN_MARGIN = 10.0


def unavailable() -> AppError:
    return AppError(503, "chat_unavailable", "el chat de dirección aún no está disponible")


def daily_limit(asked: int) -> AppError:
    return AppError(
        429,
        "chat_daily_limit",
        f"Hoy ya hiciste {asked} preguntas, el máximo por día. Mañana puedes seguir.",
    )


def answer_in_progress() -> AppError:
    return AppError(
        409,
        "respuesta_en_curso",
        "Mawta todavía está respondiendo la pregunta anterior de este chat",
    )


def busy() -> AppError:
    return AppError(
        429, "chat_busy", "el chat está respondiendo otras preguntas; inténtalo en unos segundos"
    )


@dataclass
class ChatService:
    settings: Settings
    llm: LLM | None = None
    graph: Any = None
    saver: AsyncPostgresSaver | None = None
    # Where each question's trace goes. NoTracer until start() finds LANGFUSE_*; a test
    # hands in its own recorder.
    tracer: Tracer = field(default_factory=NoTracer)
    # The voice-note search's embeddings model (EMBEDDING_MODEL), or one a test hands in. None:
    # buscar_en_notas_de_voz searches by words only.
    embedder: Embedder | None = None
    # The router (CHAT_ROUTER_MODEL), or one a test hands in. Used only with CHAT_ROUTER_ENABLED.
    router: Router | None = None
    # Questions being answered now. The app runs on one event loop and nothing awaits between
    # the check and the increment, so a plain counter is enough.
    answering: int = field(default=0, init=False)
    # The chats with an answer in flight (thread_key of director and chat): one at a time per
    # chat, so a retry or a reload can never start a second answer on the same LangGraph thread.
    # In memory for the same reason as the counter: one process, one event loop.
    answering_threads: set[str] = field(default_factory=set, init=False)
    # The tasks answering them. An answer runs to its end and is saved even when the director's
    # connection is gone (roadmap level 1, item 7); shutdown waits for them.
    tasks: set[asyncio.Task[None]] = field(default_factory=set, init=False)

    @property
    def ready(self) -> bool:
        return self.graph is not None

    async def start(self, stack: AsyncExitStack) -> None:
        """Build the model and open the checkpointer, when the chat has what it needs. The
        checkpointer's connection is closed by `stack` on shutdown."""
        cfg = self.settings
        if isinstance(self.tracer, NoTracer) and cfg.langfuse_ready():
            langfuse = LangfuseTracer.connect(
                host=cfg.langfuse_host,
                public_key=cfg.langfuse_public_key.get_secret_value(),
                secret_key=cfg.langfuse_secret_key.get_secret_value(),
            )
            stack.callback(langfuse.shutdown)
            self.tracer = langfuse
        # With Langfuse, the openai client is its drop-in subclass: each model call becomes
        # a generation under the question's span.
        client_cls: type[AsyncOpenAI] = (
            traced_openai_client() if isinstance(self.tracer, LangfuseTracer) else AsyncOpenAI
        )
        if self.llm is None and cfg.chat_ready():
            ref = cfg.chat_model_ref()
            assert ref is not None
            # The timeout bounds each network operation of a model call (the longest silence
            # from the model), not the whole call.
            self.llm = OpenAICompatLLM(
                client_for(
                    ref, cfg.endpoints(), timeout=cfg.chat_model_timeout, client_cls=client_cls
                ),
                ref,
                max_tokens=cfg.chat_max_tokens,
                reasoning_effort=cfg.chat_reasoning_effort,
                quantizations=cfg.chat_quantizations,
            )
        embedding_ref = cfg.embedding_model_ref()
        if self.embedder is None and embedding_ref is not None and cfg.embedding_ready():
            self.embedder = build_embedder(
                embedding_ref,
                cfg.endpoints(),
                cfg.embedding_timeout,
                cfg.embedding_query_prefix,
            )
        if cfg.chat_router_enabled and self.router is None:
            router_ref = cfg.chat_router_model_ref()
            if router_ref is None or not configured(router_ref, cfg.endpoints()):
                log.warning(
                    "CHAT_ROUTER_ENABLED, but the router's model (CHAT_ROUTER_MODEL or "
                    "CHAT_MODEL) has no configured provider: the chat answers without a router"
                )
            else:
                # No retry: a router that fails mounts every tool instead (fail-open).
                client = client_for(
                    router_ref,
                    cfg.endpoints(),
                    timeout=cfg.chat_router_timeout,
                    client_cls=client_cls,
                    max_retries=0,
                )
                # The router honours CHAT_QUANTIZATIONS like the chat model: on OpenRouter it is
                # served only at those precisions, never by an fp4/int4 provider.
                self.router = ModelRouter(
                    OpenAICompat(
                        router_ref,
                        client,
                        cfg.chat_router_reasoning_effort,
                        quantizations=cfg.chat_quantizations,
                    )
                )
        if self.llm is None or not cfg.langgraph_database_url:
            return
        saver = await stack.enter_async_context(
            AsyncPostgresSaver.from_conn_string(cfg.langgraph_database_url)
        )
        # Creates LangGraph's own tables in schema langgraph the first time.
        await saver.setup()
        self.saver = saver
        self.graph = build_graph(
            self.llm,
            cfg.chat_max_model_calls,
            saver,
            router=self.router if cfg.chat_router_enabled else None,
            router_timeout=cfg.chat_router_timeout,
            verify=cfg.chat_verifier_enabled,
        )

    def tool_deps(self) -> ToolDeps:
        """What the tools get besides the database, for each question's graph config."""
        return ToolDeps(embedder=self.embedder)

    def take_slot(self, key: str) -> None:
        """Claim the chat `key` (its thread_key) and one of the chat_max_concurrent answering
        slots: refuse with respuesta_en_curso while that chat is already being answered, or with
        chat_busy when every slot is taken. The caller must call release_slot(key) when the
        answer ends."""
        if not self.ready:
            raise unavailable()
        if key in self.answering_threads:
            raise answer_in_progress()
        if self.answering >= self.settings.chat_max_concurrent:
            raise busy()
        self.answering_threads.add(key)
        self.answering += 1

    def release_slot(self, key: str) -> None:
        self.answering_threads.discard(key)
        self.answering -= 1

    def is_answering(self, key: str) -> bool:
        return key in self.answering_threads

    def track(self, task: asyncio.Task[None]) -> None:
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def drain(self, timeout: float | None = None) -> None:
        """Wait for the answers in flight (shutdown), by default CHAT_MODEL_TIMEOUT plus
        DRAIN_MARGIN seconds."""
        if timeout is None:
            timeout = self.settings.chat_model_timeout + DRAIN_MARGIN
        if self.tasks:
            await asyncio.wait(list(self.tasks), timeout=timeout)
