<p align="center">
  <a href="https://www.mawta.cc"><img src="docs/assets/mawta-icon.svg" alt="Mawta" width="112" height="112"></a>
</p>

<h1 align="center">Mawta</h1>

<p align="center">
  <strong>The open-source platform for competency-based teaching in Peru. It works with the teacher to plan, observe and assess.</strong>
</p>

<p align="center">
  <a href="https://www.mawta.cc">Website</a> ·
  <a href="#running-it-locally">Run it locally</a> ·
  <a href="#architecture">Architecture</a> ·
  <a href="#contributing">Contributing</a>
</p>

[![CI](https://github.com/amaru-one/mawta/actions/workflows/ci.yml/badge.svg)](https://github.com/amaru-one/mawta/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.14](https://img.shields.io/badge/python-3.14-3776AB?logo=python&logoColor=white)
![PostgreSQL 16](https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white)
![SQLAlchemy Core](https://img.shields.io/badge/SQLAlchemy-Core-D71F00)
![LangGraph](https://img.shields.io/badge/LangGraph-agents-1C3C3C)

In Peru, the national curriculum (CNEB) is organized by **competencies**: what a student can do with
what they learn, such as inquiring with scientific methods or communicating orally. Teachers do not
average marks. For each competency, they judge how far the student has come.

Mawta is built around that. The competency is the thread that joins a term's work:

1. The **learning experience** sets the competencies the class will work on.
2. The **criteria** say what to look for in each competency.
3. The **evidence** and the teacher's **voice notes** show what each student does.
4. The **achievement level** (AD, A, B or C) is the teacher's judgement of the competency.
5. The **descriptive conclusion** explains it: progress, difficulties and recommendations.

AI helps along the way, so teachers get back time to teach. The level is always the teacher's.
[www.mawta.cc](https://www.mawta.cc) shows how it works, in Spanish, and is where a school can ask for
access to the demo of the director chat.

## What it does

**For teachers**
- **Plan** from an idea such as "Cuidar el agua, 3 semanas": the competencies to work on, their
  criteria, the evidence and a session outline.
- **Run the class**: start and end the session, take attendance and mark what was done of the plan.
- **Observe**: record a voice note about a student, which Mawta transcribes.
- **Assess** each competency: score the evidence and set the level.
- **Conclude**: get help writing the descriptive conclusion, with the sources of every point.

**For the school's leadership**
- **Ask** in Spanish about achievement levels, attendance, planning or one student, and get an answer
  built from the school's data. The chat only reads: it changes nothing in the gradebook.

This repository is the backend: one Python service per school. It holds the API, the job worker,
the agents, the director's chat, and the database schema with its migrations.

## Where AI helps

Each agent helps with one part of the work. What it suggests counts only when the teacher accepts it,
and no agent ever sets a student's level.

| Agent | What it helps with | Its guardrail |
|---|---|---|
| **Planning** | Turning the teacher's idea into a learning experience based on the CNEB's competencies: criteria, planned evidence and a session outline | It cites only the curriculum the school has loaded. Proposals stay pending until the teacher accepts them. It receives no student data |
| **Descriptive conclusions** | Writing a student's descriptive conclusion (*conclusión descriptiva*) for one competency and term, from their evidence and voice notes | Every point must cite the evidence or voice note it rests on. The level belongs to the teacher, who sets it first |
| **Name sweep** | Finding every person mentioned in a voice-note transcript, misspellings and nicknames included | The names are replaced before the conclusions agent reads the note |
| **Director chat** | Answering the school leadership's questions, in Spanish: achievement levels, students at risk, promotion projections, attendance, planning, voice notes, one student's history | A LangGraph agent with 20 read-only data tools. Tables and charts come straight from the database, never retyped by the model. An optional verifier checks the final answer's figures against the tool results |

## Built for local models

Every agent talks to an OpenAI-compatible API, and each one picks its model with a single
variable, `provider:model`:

```sh
PLANNING_AGENT_MODEL=local:gemma4:12b-it-qat     # Ollama on a laptop, or Ollama/vLLM on a school's GPU server
REDACTION_AGENT_MODEL=local:qwen3:4b              # a small model is enough for the name sweep
CHAT_MODEL=openrouter:openai/gpt-oss-120b         # or a hosted open model through OpenRouter
```

For the provider `local` the answer's JSON schema also goes in the instructions, not only in
`response_format`: some servers, `mlx_lm.server` among them, ignore that parameter without a word.

The goal is that a school can run Mawta on hardware it controls, with open models and no
per-question subscription. An agent without a model is simply unavailable, and the teacher works
by hand. One piece is not local yet: voice notes are always transcribed through OpenRouter
(Whisper), so their audio leaves the school's hardware.

## Domain rules as tested code

The chat's definitions live inside its tools, not in a prompt:
- what counts as "at risk";
- how a streak of C levels in one competency is counted;
- who would go to recovery under the national promotion rules (RVM 048-2024).

Each rule has its own test case. The tools are also checked against a demo school whose expected
answers are written down in advance.

## Architecture

```mermaid
flowchart LR
    teacher([Teacher]) --> ui
    director([School director]) --> ui
    ui["Web app<br/>SvelteKit · Svelte 5"] -->|"REST and SSE<br/>(same origin, session cookie)"| app
    subgraph app ["mawta: one service per school"]
        api["API<br/>Starlette"]
        worker["Job worker<br/>agents: planning · conclusions · name sweep<br/>voice notes: transcription · embeddings<br/>automatic close of class sessions"]
        chat["Director chat<br/>LangGraph: agent and tools<br/>router and verifier (optional)"]
    end
    app -->|"SQLAlchemy Core"| db[("PostgreSQL<br/>one database per school")]
    worker --> llm{{"OpenAI-compatible API"}}
    chat --> llm
    llm --> local["Local: Ollama / vLLM"]
    llm --> openrouter["OpenRouter"]
    worker -->|"transcription, always"| openrouter
```

- **One school, one database.** No row names its school: the `school` table holds exactly one
  row. A `pg_dump` backs up a whole school, the chat's memory and the voice notes' audio included.
- **One process.** The API, the worker and the chat run in the same service and share the
  session cookie. A director's chat is just another route under `/api/v1/chat/`.
- **The chat's boundary is in the database.** The chat's tools run their SQL as the role
  `mawta_chat`, which can read only the `chat_api` views. The app reaches that role with
  `SET LOCAL ROLE` inside the transaction, so a tool cannot see the rest of the tables even if
  the model asks it to. Row-level security also keeps each director's chats private.
- **The schema is Python.** The tables are typed SQLAlchemy models. Functions, triggers, views and
  policies are [alembic_utils](https://github.com/olirice/alembic_utils) entities. The Alembic
  migrations are generated from them and checked in CI ([docs/schema.md](docs/schema.md)).
  Queries use SQLAlchemy Core, not an ORM.

## Repository layout

| Path | What is inside |
|---|---|
| `src/main.py`, `web.py`, `settings.py`, `db.py`, `errors.py`, `applog.py`, `domain.py`, `jsonutil.py` | App factory, configuration, transactions, logging, the schema's constants and the JSON encoding |
| `src/routes/`, `src/repo/` | HTTP handlers, and their queries in SQLAlchemy Core (one module per area) |
| `src/auth/`, `src/authz.py` | Sessions, and the guards for each class and role |
| `src/agent/`, `src/worker/`, `src/stt.py`, `src/media.py` | The agents, the Postgres-backed job queue, speech-to-text and ffmpeg |
| `src/chat/` | The director chat: graph, tools, router, verifier, SSE protocol and routes, with their own queries ([docs/director-chat.md](docs/director-chat.md)). Its evaluation is in `src/chat/eval/` |
| `src/mawta_schema/` | The database schema in Python |
| `migrations/` | Alembic |
| `src/onboarding/`, `src/curriculum/`, `onboarding/` | The school installer, the CNEB catalog (data) and the onboarding template |
| `src/cli/` | The commands: `onboard`, `useradd`, `embed-notes`, `chat-eval` and `chat-review` |
| `tests/` | pytest against a real Postgres: the API, `tests/chat/` and `tests/schema/` |
| `docs/` | The guides: local setup, onboarding, the schema, the director chat and the conclusions API |
| `.github/workflows/` | CI on every pull request, and the release of `main` |

The web app, the deployment and the demo school live in their own repositories, which are not public
today. What is open here is the whole backend, and its API works without them.

## Running it locally

You need Docker, [`uv`](https://docs.astral.sh/uv/) and `ffmpeg`. For local models you also need
[Ollama](https://ollama.com). The steps:

1. Start Postgres 16 with [pgvector](https://github.com/pgvector/pgvector) and migrate it ([docs/local-postgres-setup.md](docs/local-postgres-setup.md)).
2. Install a school from its JSON file ([docs/school-onboarding.md](docs/school-onboarding.md)).
3. Copy `.env.example` to `.env` and pick a model for each agent and for the chat.
4. Start the app:

   ```sh
   uv sync
   uv run mawta                  # HTTP_ADDR, default :8080; the worker runs in the same process
   curl localhost:8080/healthz
   ```

| Command | What it does |
|---|---|
| `uv run mawta` | The server, plus the worker when `WORKER_ENABLED` (the default) |
| `uv run alembic upgrade head` | Migrates the database in `MAWTA_MIGRATIONS_URL` (or `ADMIN_DATABASE_URL`) |
| `uv run onboard -file colegio.json [-dry-run]` | Installs a whole school. `-sync -modular <code> -grado 1S=1S` updates its curriculum |
| `uv run useradd -username … -role teacher\|director …` | Creates one account, or resets its password with `-reset-password` |

The image (`Dockerfile`) has the same commands. Its default command is `mawta`, and it also
contains `alembic.ini` and `migrations/`.

## Tests

```sh
uv run ruff check . && uv run ruff format --check .
uv run pyright
MAWTA_TEST_ADMIN_URL=postgres://postgres:<password>@127.0.0.1:5432/postgres uv run pytest -rs
```

The tests create and drop their own databases. They migrate them with Alembic and load the test
school from `tests/fixtures.py`. The chat's tests replace the model with a scripted fake, so no
test ever calls a provider. Without `MAWTA_TEST_ADMIN_URL` the database tests are skipped, and
`-rs` shows them. CI fails if any test is skipped.

The director chat also has a question bank with known answers (`uv run chat-eval`, in
`src/chat/eval/`). It runs against a real model and needs the demo school's data, which is not
public, so contributors are not expected to run it.

## Logging

The app writes one JSON object per line to stdout, always with `service: "mawta-server"`. The
events are:
- `http.request`: one per request, with `request_id`, `route`, `status` and `duration_ms`;
- `worker.job_started` and `worker.job_outcome`;
- `stt.usage` and `agent.usage`.

No entry contains passwords, cookies, API keys, audio, transcripts or student data. Request
bodies are logged only through the opt-in `REQUEST_BODY_CAPTURE` allowlist.

## Status

Mawta is in active development, and runs today as a demo with a fictional school. In place:
- the teacher's workflow: planning, class sessions, attendance, voice notes, evidence, levels and
  conclusions;
- the director chat, with its router and verifier, both optional and off by default.

The API and the schema can still change between commits; there are no versioned releases yet.

## Contributing

Issues and pull requests are welcome, in English or Spanish.

1. For anything larger than a small fix, open an
   [issue](https://github.com/amaru-one/mawta/issues) first to agree on the approach.
2. Read [AGENTS.md](AGENTS.md): it has the conventions for the schema, the queries and the
   language of each text.
3. Run the linters and the tests ([Tests](#tests)). Every pull request runs the same checks in CI.
4. Write commit messages as [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/),
   for example `fix(chat): name the period in every answer`.

Never put real student data, names or credentials in an issue, a test or a commit. Completed school
files belong in `onboarding/colegios/`, which Git ignores.

## License

[MIT](LICENSE) © 2026 The Mawta Authors
