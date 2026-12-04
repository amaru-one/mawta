"""Compute the search vectors of the voice notes.

    uv run embed-notes              # the swept notes with no current vector of EMBEDDING_MODEL
    uv run embed-notes --all        # every swept note again (after changing EMBEDDING_MODEL)

New notes get their vector from the worker once their name sweep ends; this command is for the
notes recorded before the search existed, a change of model, and a freshly loaded database. It
reads DATABASE_URL, EMBEDDING_MODEL and the provider's address from the environment (or .env).
"""

import argparse
import asyncio
import sys

from agent.llm import LLMError
from agent.llm.embeddings import build_embedder
from db import Database
from settings import Settings
from worker.handlers.embed import backfill


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="embed-notes", description=(__doc__ or "").split("\n\n")[0])
    p.add_argument("--all", action="store_true", help="recalcula todas las notas barridas")
    p.add_argument("--batch", type=int, default=64, help="textos por llamada al modelo (64)")
    return p


async def _run(cfg: Settings, everything: bool, batch: int) -> int:
    ref = cfg.embedding_model_ref()
    if ref is None or not cfg.embedding_ready():
        raise SystemExit("embed-notes: falta EMBEDDING_MODEL (o la dirección de su proveedor)")
    embedder = build_embedder(ref, cfg.endpoints(), cfg.agent_timeout)
    db = Database(cfg.database_url, pool_size=1, max_overflow=0)
    try:
        return await backfill(db, embedder, everything=everything, batch=batch)
    finally:
        await db.close()


def run(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.batch < 1:
        raise SystemExit("embed-notes: --batch debe ser 1 o más")
    cfg = Settings()  # pyright: ignore[reportCallIssue]
    done = asyncio.run(_run(cfg, args.all, args.batch))
    print(f"embed-notes: {done} notas con vector nuevo")
    return 0


def main() -> None:
    try:
        sys.exit(run())
    except LLMError as exc:
        print(f"embed-notes: {exc}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
