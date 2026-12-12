"""Runs the question bank through the chat graph, in-process and with the real model, and judges
each answer with the checks.

The database is a throwaway one: migrated with Alembic, the demo school installed with the same
loader `onboard` uses, and the lived year loaded from `seed_demo.sql`. Each case runs `repeat`
times, because the model is not deterministic. With Langfuse configured, the bank is the dataset
`chat-director-bank`, each repetition is a dataset run, every answer is a trace (the chat's own
tracer) and every check is a score on it.

With the router on (CHAT_ROUTER_ENABLED, or --router), each run also records the route it took
and whether it mounted the tools the case expects; the summary adds the router's figures. With
the verifier on (CHAT_VERIFIER_ENABLED, or --verifier), each run records its verdicts (passed,
repaired or unresolved, and the rules the draft broke); the summary adds the verifier's figures.
"""

import json
import logging
import math
import secrets
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from typing import Any

import psycopg
from alembic import command
from alembic.config import Config
from psycopg import sql
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

import curriculum
from chat import repo
from chat.eval.bank import BROAD_WORDS, PRECISE_WORDS, Case
from chat.eval.checks import (
    Answer,
    CheckResult,
    ToolCall,
    data_calls,
    failures,
    passed,
    run_checks,
    word_count,
)
from chat.graph import question_config, question_input
from chat.llm import LLM
from chat.prompt import SchoolContext, build_system_prompt, calendar_anchor
from chat.router import Router
from chat.service import ChatService
from chat.tools import REGISTRY
from chat.tracing import LangfuseTracer
from db import Database, RequestCtx, admin_engine, sa_url
from onboarding import load as loader
from onboarding import spec as spec_mod
from onboarding.validate import validate
from settings import Settings
from worker.handlers.embed import backfill

log = logging.getLogger("mawta.chat-eval")

ROOT = Path(__file__).resolve().parents[3]
DATASET = "chat-director-bank"
Log = Callable[[str], None]


def _with_options(url: str, options: str) -> str:
    return f"{url}?options={options.replace(' ', '%20').replace('=', '%3D')}"


@dataclass
class EvalDatabase:
    """A throwaway database with San Felipe frozen in it."""

    name: str
    admin_url: str  # the superuser, on this database
    app_url: str  # the superuser running as mawta_app (so SET ROLE mawta_chat works)
    langgraph_url: str  # the superuser, search_path langgraph
    cluster_url: str  # the superuser, on the cluster's own database: to drop this one

    @classmethod
    def create(cls, admin_url: str, demo_dir: Path, log_line: Log = print) -> "EvalDatabase":
        for name in ("ejemplo-san-felipe.json", "seed_demo.sql"):
            if not (demo_dir / name).is_file():
                raise FileNotFoundError(f"{demo_dir / name} (the mawta-demo checkout)")
        name = f"mawta_eval_{secrets.token_hex(4)}"
        with psycopg.connect(admin_url, autocommit=True) as conn:
            conn.execute(sql.SQL("create database {}").format(sql.Identifier(name)))
        db_url = make_url(admin_url).set(database=name).render_as_string(hide_password=False)
        log_line(f"base {name}: migraciones…")
        engine = create_engine(sa_url(db_url))
        cfg = Config(str(ROOT / "alembic.ini"))
        cfg.attributes["skip_logging"] = True
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "head")
        engine.dispose()
        log_line("colegio (ejemplo-san-felipe.json)…")
        cat = curriculum.load()
        spec = spec_mod.decode((demo_dir / "ejemplo-san-felipe.json").read_text(encoding="utf-8"))
        validate(spec, cat)
        owner = admin_engine(db_url)
        with owner.connect() as conn:
            loader.load(conn, spec, cat, bcrypt_cost=4)
            conn.commit()
        owner.dispose()
        log_line("año vivido (seed_demo.sql)…")
        with psycopg.connect(db_url) as conn:
            conn.execute((demo_dir / "seed_demo.sql").read_bytes())
            conn.commit()
        return cls(
            name=name,
            admin_url=db_url,
            app_url=_with_options(db_url, "-c role=mawta_app"),
            langgraph_url=_with_options(db_url, "-c search_path=langgraph"),
            cluster_url=admin_url,
        )

    def drop(self) -> None:
        with psycopg.connect(self.cluster_url, autocommit=True) as conn:
            conn.execute(
                sql.SQL("drop database if exists {} with (force)").format(sql.Identifier(self.name))
            )


@dataclass
class CaseRun:
    case: Case
    repeat: int
    answer: Answer
    checks: list[CheckResult]
    latency_ms: int
    trace_id: str | None = None

    @property
    def passed(self) -> bool:
        return passed(self.checks)

    @property
    def failures(self) -> list[str]:
        return failures(self.checks)

    @property
    def words(self) -> int:
        return word_count(self.answer)

    @property
    def data_calls(self) -> int:
        return data_calls(self.answer)

    @property
    def failed_answer(self) -> bool:
        """The answer did not arrive (an error, no text, the limit of model calls): its words
        and data calls say nothing about conciseness, so the summary leaves them out."""
        return self.answer.error is not None or any(
            c.name == "sin_error" and not c.passed for c in self.checks
        )

    @property
    def router(self) -> dict[str, Any] | None:
        """The route the run took, judged against the case: hit (every tool the case expects
        was mounted; the full set always is), false_out_of_scope (the router named
        out_of_scope for a question in scope), and the mode and suggestions the case implies.
        None without a router."""
        route = self.answer.route
        if route is None:
            return None
        mounted = route.get("tools")
        expected = {t for t in self.case.tools if t is not None}
        return {
            **route,
            "hit": mounted is None or expected <= set(mounted),
            "false_out_of_scope": "out_of_scope" in (route.get("routes") or [])
            and not self.case.out_of_scope,
            "mode_expected": expected_mode(self.case),
            "suggestions_expected": self.case.asks_suggestions,
        }

    @property
    def verifier(self) -> dict[str, Any] | None:
        """The verifier's verdict on the run: its final outcome (passed, repaired or
        unresolved), the repairs it asked for (0 or 1), the rules the first draft broke and
        those the emitted answer still breaks, and why it was unresolved. None without the
        verifier, or when no draft reached it (an error, a cut answer, out of scope)."""
        checks = self.answer.verification
        if not checks:
            return None
        first, final = checks[0], checks[-1]
        return {
            "outcome": final["outcome"],
            "attempts": max(int(c["attempt"]) for c in checks),
            "violations": first["violations"],
            "final_violations": final["violations"],
            "reason": final.get("reason"),
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "case": self.case.id,
            "category": self.case.category,
            "repeat": self.repeat,
            "passed": self.passed,
            "failures": self.failures,
            "checks": [
                {"name": c.name, "passed": c.passed, "detail": c.detail} for c in self.checks
            ],
            "latency_ms": self.latency_ms,
            "palabras": self.words,
            "consultas": self.data_calls,
            "excluida_de_concision": self.failed_answer,
            "trace_id": self.trace_id,
            "answer": self.answer.text,
            "tool_calls": [
                {"name": c.name, "input": c.input, "is_error": c.is_error}
                for c in self.answer.tool_calls
            ],
            "error": self.answer.error,
            "router": self.router,
            "verifier": self.verifier,
            "llamadas_modelo": self.answer.model_calls,
            "tokens_entrada": self.answer.input_tokens,
            "tokens_salida": self.answer.output_tokens,
        }


def expected_mode(case: Case) -> str | None:
    """The response mode a case implies: clarify for a clarification, precise or broad for a
    case with that word limit; None when the case does not say."""
    if case.clarify:
        return "clarify"
    if case.max_words == PRECISE_WORDS:
        return "precise"
    if case.max_words == BROAD_WORDS:
        return "broad"
    return None


async def ask(
    service: ChatService,
    db: Database,
    ctx: RequestCtx,
    school: str | SchoolContext,
    key: str,
    question: str,
) -> tuple[Answer, str | None, int]:
    """One question through the graph, as the route does it, collecting what the checks need.
    Returns the answer, the Langfuse trace id (if any) and the latency."""
    assert ctx.actor_id is not None
    context_text = calendar_anchor(school) if isinstance(school, SchoolContext) else ""
    text: list[str] = []
    calls: list[ToolCall] = []
    blocks: list[dict[str, Any]] = []
    error: str | None = None
    route: dict[str, Any] | None = None
    verification: list[dict[str, Any]] = []
    model_calls = input_tokens = output_tokens = 0
    started = time.monotonic()
    with service.tracer.question(
        thread_key=key,
        user_id=str(ctx.actor_id),
        question=question,
        system=build_system_prompt(school),
    ) as trace:
        config = question_config(
            key=key, school=school, db=db, ctx=ctx, trace=trace, deps=service.tool_deps()
        )
        try:
            async for chunk in service.graph.astream(
                question_input(question), config, stream_mode="custom"
            ):
                kind = chunk["kind"]
                if kind == "text":
                    text.append(chunk["delta"])
                elif kind == "block":
                    blocks.append(chunk["block"])
                elif kind == "tool_call":
                    calls.append(
                        ToolCall(
                            chunk["name"],
                            dict(chunk["input"] or {}),
                            chunk["result"],
                            bool(chunk["is_error"]),
                        )
                    )
                elif kind == "error":
                    error = chunk["codigo"]
                elif kind == "usage":
                    model_calls += 1
                    input_tokens += chunk["input_tokens"]
                    output_tokens += chunk["output_tokens"]
                elif kind == "verification":
                    verification.append({k: v for k, v in chunk.items() if k != "kind"})
                elif kind == "route":
                    if route is None:
                        route = {k: v for k, v in chunk.items() if k != "kind"}
                    elif chunk.get("widened"):
                        # sin_herramienta widened the tools: the route keeps what the router
                        # mounted, and says it was widened.
                        route["widened"] = True
        except Exception:
            log.exception("case %s failed", key)
            error = "respuesta_fallida"
        latency_ms = int((time.monotonic() - started) * 1000)
        if route is not None and not route.get("short_circuit"):
            # The router's call is no usage chunk unless it answered the question itself.
            model_calls += 1
            input_tokens += route.get("input_tokens") or 0
            output_tokens += route.get("output_tokens") or 0
        answer = Answer(
            "".join(text),
            calls,
            blocks,
            error,
            context=context_text,
            route=route,
            model_calls=model_calls,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            verification=verification,
        )
        trace.finish(
            answer=answer.text,
            blocks=blocks,
            latency_ms=latency_ms,
            stop_reason=f"error:{error}" if error else "ok",
        )
        return answer, trace.trace_id, latency_ms


def ensure_dataset(client: Any, cases: Sequence[Case]) -> None:
    """The bank as a Langfuse dataset, every case upserted by its id."""
    try:
        client.get_dataset(DATASET)
    except Exception:
        client.create_dataset(
            name=DATASET,
            description="Banco de preguntas del chat del director. "
            "Las respuestas esperadas salen de mawta-demo (San Felipe).",
        )
    for case in cases:
        client.create_dataset_item(
            dataset_name=DATASET,
            id=case.id,
            input={"question": case.question},
            expected_output={
                "tools": list(case.tools),
                "args": {k: list(v) for k, v in case.args.items()},
                "no_args": list(case.no_args),
                "facts": list(case.facts),
                "period": case.period,
                "clarify": case.clarify,
                "out_of_scope": case.out_of_scope,
            },
            metadata={"category": case.category, "source": case.source},
        )


def record(client: Any, run_name: str, run: CaseRun, metadata: dict[str, str]) -> None:
    """Each check as a BOOLEAN score on the answer's trace, and the trace linked to the dataset
    item under the run."""
    if run.trace_id is None:
        return
    for check in run.checks:
        client.create_score(
            name=check.name,
            value=1.0 if check.passed else 0.0,
            trace_id=run.trace_id,
            data_type="BOOLEAN",
            comment=check.detail,
        )
    for name, value in (("palabras", run.words), ("consultas", run.data_calls)):
        client.create_score(
            name=name, value=float(value), trace_id=run.trace_id, data_type="NUMERIC"
        )
    client.create_score(
        name="pasa_todo",
        value=1.0 if run.passed else 0.0,
        trace_id=run.trace_id,
        data_type="BOOLEAN",
        comment=", ".join(run.failures) or "todas las comprobaciones",
    )
    client.api.dataset_run_items.create(
        run_name=run_name,
        dataset_item_id=run.case.id,
        trace_id=run.trace_id,
        metadata={**metadata, "repeat": str(run.repeat)},
    )


async def run_bank(
    settings: Settings,
    cases: Sequence[Case],
    *,
    repeat: int = 3,
    run_name: str = "chat-eval",
    langfuse: bool = True,
    llm: LLM | None = None,
    router: Router | None = None,
    verify: bool | None = None,
    log_line: Log = print,
) -> list[CaseRun]:
    """Every case `repeat` times through the chat graph on settings.database_url. `llm` replaces
    the model and `router` the router (tests; the router runs only with CHAT_ROUTER_ENABLED).
    `verify` turns the verifier on or off whatever CHAT_VERIFIER_ENABLED says. Returns one CaseRun
    per case and repetition."""
    if verify is not None:
        settings = settings.model_copy(update={"chat_verifier_enabled": verify})
    db = Database(settings.database_url)
    service = ChatService(settings, llm=llm, router=router)
    runs: list[CaseRun] = []
    async with AsyncExitStack() as stack:
        await service.start(stack)
        if not service.ready:
            raise RuntimeError(
                "the chat has no model: check CHAT_MODEL, its provider's key or URL, and "
                "LANGGRAPH_DATABASE_URL"
            )
        client = (
            service.tracer.client
            if langfuse and isinstance(service.tracer, LangfuseTracer)
            else None
        )
        if client is not None:
            ensure_dataset(client, cases)
        if service.embedder is not None:
            # The demo's notes arrive already swept but without vectors: embed them once, so
            # buscar_en_notas_de_voz searches by meaning as it does in the app.
            log_line("vectores de las notas de voz (EMBEDDING_MODEL)…")
            await backfill(db, service.embedder, log=lambda _line: None)
        actor = uuid.uuid4()
        ctx = RequestCtx(actor_id=actor, request_id="chat-eval", role="director")
        async with db.chat_tx(ctx) as conn:
            school = await repo.school_context(conn)
        metadata = {"model": settings.chat_model, "run": run_name}
        if settings.chat_router_enabled:
            router_ref = settings.chat_router_model_ref()
            metadata["router"] = str(router_ref) if router_ref is not None else ""
        if settings.chat_verifier_enabled:
            metadata["verifier"] = "on"
        batch = secrets.token_hex(3)
        for rep in range(1, repeat + 1):
            rep_name = f"{run_name} · corrida {rep}/{repeat}" if repeat > 1 else run_name
            for case in cases:
                key = f"eval:{batch}:{case.id}:{rep}"
                answer, trace_id, latency_ms = await ask(
                    service, db, ctx, school, key, case.question
                )
                run = CaseRun(case, rep, answer, run_checks(case, answer), latency_ms, trace_id)
                runs.append(run)
                if client is not None:
                    record(client, rep_name, run, metadata)
                mark = "ok  " if run.passed else "FALLA"
                detail = ", ".join(run.failures) if run.failures else f"{latency_ms} ms"
                log_line(f"  [{rep}/{repeat}] {mark} {case.id}: {detail}")
        if isinstance(service.tracer, LangfuseTracer):
            service.tracer.flush()
        await db.close()
    return runs


def pass_rate(runs: Sequence[CaseRun]) -> float:
    """Runs where every check passed, over all runs (the exit gate asks for ≥ 90 %)."""
    return 100.0 * sum(r.passed for r in runs) / len(runs) if runs else 0.0


def percentile(values: Iterable[int], p: float) -> int:
    """The nearest-rank percentile p (0-100] of the values; 0 when there are none."""
    ordered = sorted(values)
    if not ordered:
        return 0
    return ordered[max(1, math.ceil(p / 100 * len(ordered))) - 1]


def _share(part: int, whole: int) -> str:
    return f"{part}/{whole} ({100.0 * part / whole:.1f} %)" if whole else "0/0"


def router_summary(runs: Sequence[CaseRun]) -> list[str]:
    """The router's figures over the runs that went through it; no lines without a router."""
    routed = [(r, r.router) for r in runs if r.router is not None]
    if not routed:
        return []
    n = len(routed)
    lines = ["Router:"]
    hits = sum(bool(route["hit"]) for _, route in routed)
    lines.append(f"  {'aciertos (herramientas esperadas montadas)':44} {_share(hits, n)}")
    fallbacks = [str(route["fallback"]) for _, route in routed if route.get("fallback")]
    reasons = ", ".join(f"{k}×{fallbacks.count(k)}" for k in sorted(set(fallbacks)))
    lines.append(
        f"  {'fallbacks':44} {_share(len(fallbacks), n)}" + (f"  ({reasons})" if reasons else "")
    )
    policy = [
        str(route["full_set"])
        for _, route in routed
        if route.get("full_set") and route["full_set"] != "fallback"
    ]
    detail = ", ".join(f"{k}×{policy.count(k)}" for k in sorted(set(policy)))
    lines.append(
        f"  {'conjunto completo por política':44} {len(policy)}"
        + (f"  ({detail})" if detail else "")
    )
    out_cases = [route for r, route in routed if r.case.out_of_scope]
    right = sum(bool(route.get("short_circuit")) for route in out_cases)
    false = [route for _, route in routed if route["false_out_of_scope"]]
    false_short = sum(bool(route.get("short_circuit")) for route in false)
    lines.append(
        f"  {'fuera de alcance: atajos correctos':44} {right}/{len(out_cases)}; falsos "
        f"out_of_scope {len(false)} (con atajo {false_short})"
    )
    with_mode = [route for _, route in routed if route["mode_expected"] is not None]
    mode_hits = sum(route["response_mode"] == route["mode_expected"] for route in with_mode)
    lines.append(f"  {'modo de respuesta':44} {_share(mode_hits, len(with_mode))}")
    suggestion_hits = sum(
        route["asks_suggestions"] == route["suggestions_expected"]
        for _, route in routed
        if not route.get("fallback")
    )
    decided = sum(not route.get("fallback") for _, route in routed)
    lines.append(f"  {'pide sugerencias':44} {_share(suggestion_hits, decided)}")
    widened = sum(bool(route.get("widened")) for _, route in routed)
    lines.append(f"  {'ampliadas por sin_herramienta':44} {widened}")
    mounted = [
        len(route["tools"]) if route.get("tools") is not None else len(REGISTRY)
        for _, route in routed
    ]
    lines.append(f"  {'herramientas montadas (mediana)':44} {median(mounted):.0f}")
    latencies = [int(route.get("latency_ms") or 0) for _, route in routed]
    lines.append(
        f"  {'latencia del router':44} p50 {percentile(latencies, 50)} ms, "
        f"p90 {percentile(latencies, 90)} ms"
    )
    return lines


def verifier_summary(runs: Sequence[CaseRun]) -> list[str]:
    """The verifier's figures over the runs whose draft reached it; no lines without it."""
    verdicts = [v for r in runs if (v := r.verifier) is not None]
    if not verdicts:
        return []
    n = len(verdicts)
    lines = ["Verificador:"]
    lines.append(f"  {'respuestas verificadas':44} {n}")
    clean = sum(v["outcome"] == "passed" for v in verdicts)
    lines.append(f"  {'pasan sin reparar':44} {_share(clean, n)}")
    repaired = [v for v in verdicts if v["attempts"]]
    lines.append(f"  {'reparadas (una llamada más)':44} {_share(len(repaired), n)}")
    resolved = sum(v["outcome"] == "repaired" for v in repaired)
    lines.append(f"  {'  resueltas':44} {resolved}/{len(repaired)}")
    reasons = [str(v["reason"]) for v in verdicts if v["outcome"] == "unresolved"]
    detail = ", ".join(f"{k}×{reasons.count(k)}" for k in sorted(set(reasons)))
    lines.append(
        f"  {'no resueltas (se emiten igual)':44} {_share(len(reasons), n)}"
        + (f"  ({detail})" if detail else "")
    )
    lines.append(f"  {'sin presupuesto para reparar':44} {reasons.count('sin_presupuesto')}")
    rules = [str(x["rule"]) for v in verdicts for x in v["violations"]]
    histogram = ", ".join(f"{k}×{rules.count(k)}" for k in sorted(set(rules))) or "—"
    lines.append(f"  {'violaciones (primer borrador)':44} {histogram}")
    return lines


def summary(runs: Sequence[CaseRun]) -> str:
    """Per case, per check and per category, plus the overall pass rate, the latency and the
    tokens, and the router's and the verifier's figures when they ran."""
    lines: list[str] = []
    by_case: dict[str, list[CaseRun]] = {}
    for run in runs:
        by_case.setdefault(run.case.id, []).append(run)
    lines.append("Por caso:")
    for case_id, case_runs in by_case.items():
        ok = sum(r.passed for r in case_runs)
        failed: dict[str, int] = {}
        for r in case_runs:
            for name in r.failures:
                failed[name] = failed.get(name, 0) + 1
        detail = ", ".join(f"{k}×{v}" for k, v in sorted(failed.items())) or "—"
        lines.append(f"  {case_id:28} {ok}/{len(case_runs)}  {detail}")
    lines.append("Por comprobación:")
    totals: dict[str, list[int]] = {}
    for run in runs:
        for check in run.checks:
            t = totals.setdefault(check.name, [0, 0])
            t[0] += check.passed
            t[1] += 1
    for name, (ok, n) in totals.items():
        lines.append(f"  {name:28} {ok}/{n}")
    lines.append("Por categoría:")
    by_cat: dict[str, list[CaseRun]] = {}
    for run in runs:
        by_cat.setdefault(run.case.category, []).append(run)
    for category, cat_runs in by_cat.items():
        lines.append(f"  {category:28} {pass_rate(cat_runs):5.1f} %")
    lines.append(
        "Concisión por categoría (mediana de palabras, consultas por respuesta; sin las "
        "respuestas fallidas):"
    )
    for category, cat_runs in by_cat.items():
        answered = [r for r in cat_runs if not r.failed_answer]
        excluded = len(cat_runs) - len(answered)
        note = f"  (excluidas por error: {excluded})" if excluded else ""
        if not answered:
            lines.append(f"  {category:28}      — palabras     — consultas{note}")
            continue
        words = median(r.words for r in answered)
        calls = sum(r.data_calls for r in answered) / len(answered)
        lines.append(f"  {category:28} {words:6.0f} palabras  {calls:4.1f} consultas{note}")
    latencies = [r.latency_ms for r in runs]
    lines.append(
        f"Latencia: p50 {percentile(latencies, 50)} ms, p90 {percentile(latencies, 90)} ms, "
        f"máx {max(latencies, default=0)} ms"
    )
    if runs:
        tokens = median(r.answer.input_tokens for r in runs)
        calls = median(r.answer.model_calls for r in runs)
        lines.append(
            f"Por respuesta (mediana): {tokens:.0f} tokens de entrada, {calls:.0f} llamadas al "
            "modelo"
        )
    lines.extend(router_summary(runs))
    lines.extend(verifier_summary(runs))
    lines.append(
        f"Total: {sum(r.passed for r in runs)}/{len(runs)} corridas pasan todas las "
        f"comprobaciones ({pass_rate(runs):.1f} %)"
    )
    return "\n".join(lines)


def to_json(runs: Sequence[CaseRun], model: str, run_name: str) -> str:
    return json.dumps(
        {
            "model": model,
            "run": run_name,
            "pass_rate": pass_rate(runs),
            "runs": [r.as_dict() for r in runs],
        },
        ensure_ascii=False,
        indent=2,
        default=str,
    )
