"""Text embeddings for the voice-note search.

One operation: turn short texts into vectors through the OpenAI-compatible `/v1/embeddings`
endpoint of the model named by EMBEDDING_MODEL ("provider:model", like the agents). The vectors
of the notes are computed from `transcript_redacted` (names already replaced) by the worker; the
director's question is embedded by the chat's search tool. A fake for tests lives below.
"""

import hashlib
import math
import re
from collections.abc import Sequence
from typing import Protocol

from openai import AsyncOpenAI

from agent.llm import LLMError
from agent.llm.openai_compat import classify
from agent.llm.providers import Endpoints, ModelRef, client_for


class Embedder(Protocol):
    """Turns texts into vectors. `name` is what is stored next to each vector
    (voice_note_embeddings.model), so a search only compares vectors of the same model."""

    @property
    def name(self) -> str: ...

    async def embed(self, texts: Sequence[str], *, query: bool = False) -> list[list[float]]: ...


class OpenAICompatEmbedder:
    """An Embedder on any OpenAI-compatible server (llama-swap/llama.cpp on castle, Ollama, vLLM,
    OpenRouter). Some models (Qwen3-Embedding, e5) want an instruction before a query but not
    before a document: `query_prefix` is added only when query=True."""

    def __init__(self, ref: ModelRef, client: AsyncOpenAI, query_prefix: str = "") -> None:
        self.ref = ref
        self.client = client
        self.query_prefix = query_prefix

    @property
    def name(self) -> str:
        return str(self.ref)

    async def embed(self, texts: Sequence[str], *, query: bool = False) -> list[list[float]]:
        if not texts:
            return []
        inputs = [f"{self.query_prefix}{t}" if query else t for t in texts]
        try:
            resp = await self.client.embeddings.create(model=self.ref.model, input=inputs)
        except Exception as exc:  # noqa: BLE001 - sorted into transient/permanent
            raise classify(exc) from None
        vectors = [d.embedding for d in sorted(resp.data, key=lambda d: d.index)]
        if len(vectors) != len(inputs):
            raise LLMError(
                f"embeddings: {len(vectors)} vectors for {len(inputs)} texts", permanent=True
            )
        return vectors


def build_embedder(
    ref: ModelRef, endpoints: Endpoints, timeout: float, query_prefix: str = ""
) -> OpenAICompatEmbedder:
    return OpenAICompatEmbedder(ref, client_for(ref, endpoints, timeout), query_prefix)


_WORD = re.compile(r"\w+", re.UNICODE)


class FakeEmbedder:
    """A deterministic Embedder for tests: hashes each word into one of `dims` buckets and
    normalises, so texts that share words are close and texts that share none are orthogonal.
    Records every call so a test can assert what was embedded."""

    def __init__(self, dims: int = 64, name: str = "local:fake-embedding") -> None:
        self.dims = dims
        self._name = name
        self.calls: list[tuple[list[str], bool]] = []
        self.fail: LLMError | None = None

    @property
    def name(self) -> str:
        return self._name

    def vector(self, text: str) -> list[float]:
        v = [0.0] * self.dims
        for word in _WORD.findall(text.lower()):
            if len(word) < 3:
                continue
            bucket = int(hashlib.md5(word.encode()).hexdigest(), 16) % self.dims
            v[bucket] += 1.0
        norm = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / norm for x in v]

    async def embed(self, texts: Sequence[str], *, query: bool = False) -> list[list[float]]:
        self.calls.append((list(texts), query))
        if self.fail is not None:
            raise self.fail
        return [self.vector(t) for t in texts]


def text_hash(text: str) -> str:
    """The md5 the database compares (md5(voice_notes.transcript_redacted))."""
    return hashlib.md5(text.encode("utf-8")).hexdigest()
