# The director chat

A school director asks questions about their school, in Spanish, and gets answers built from
Mawta's data, streamed over Server-Sent Events. The chat is part of the app (`src/chat/`), not a
separate service. It uses the same session cookie as the rest of the app, and only the director
role may use it.

It is a LangGraph agent and a copilot for the school's leadership: the model reads the question,
chains as many read-only tools as it needs, and writes the answer. It can explain what the data
shows, suggest actions of management or pedagogical support (kept apart from the facts, with the
decision left to the director) and draft practical texts such as a meeting agenda. The numbers,
names and tables come from the tools, never from the model's memory, and it never ranks, praises
or criticises students or teachers.

The system prompt (`src/chat/prompt.py`) is built from named sections: role, a per-request
calendar anchor (`SchoolContext`: today's date in the school's timezone, active academic year and
current period, used to resolve relative time phrases without skipping tool calls), data accuracy,
the CNEB rules (RVM 048-2024), people, tools and the fewest calls that answer, charts and tables,
follow-up questions, analysis and suggestions, scope, ambiguity and the answer. Its list of what
the chat can look up comes from each registered tool's `topic`, so a new tool joins the list by
being registered in `src/chat/tools/__init__.py`.

The answer is direct-first and concise. A precise question (a count, a name, a date, a status,
one group's figure) gets the figure, its scope and its period in one or two sentences (about 40
words at most). A broad one (how the school, a grade, an área, a student or a period is doing)
gets about 90 words at most: the headline figures exactly as the tool gives them (never a total
the model adds up), at most two one-line findings and one closing question with two or three
next steps (filter, see the students, a chart, a draft). A very specific question, one that asks
for a breakdown, a list or a detail, gets exactly that detail however long, and nothing else; a
short list of names goes in one line; a precise question whose answer is a large list may reach
the broad limit for its notice and closing question. Each rule lives in one section of the
prompt (the tool-first rule, "call the tool first, even when the answer will be one sentence",
in data accuracy). The prompt carries one example of each shape, each showing the tool call
before the answer, with bracketed placeholders instead of figures. The chat chains a second tool only when
the question needs both, writes analysis, suggestions and drafts only when the director asks for
them or accepts an offered next step, and never writes Markdown tables (the UI does not render
them; the tool's block does that job). It writes only Spanish, with no English words, keeping
literal identifiers and names as they are.

## The graph

`src/chat/graph.py` builds the LangGraph graph:

```text
START → [router] → agent | END (out of scope)
agent → tools | [verifier] | END
tools → agent | END (fuera_de_alcance)
[verifier] → agent (one repair) | END
```

Without the router (`CHAT_ROUTER_ENABLED=false`, the default) the graph starts at the agent, as
it always did; without the verifier (`CHAT_VERIFIER_ENABLED=false`, the default) the agent's final
answer ends the graph, as it always did. The route (`src/chat/routes.py`) and `chat-eval` build each question's input and
config with the same helpers (`question_input`, `question_config`), so they cannot drift apart.
The config carries the school (`SchoolContext`), and the agent builds the system prompt from it.

**The router** (`src/chat/router.py`) is one short structured call per question, on
`CHAT_ROUTER_MODEL` (or the chat's model), before the agent. It sees the question and a digest of
the last two turns (`recent_turns`, about 1,500 characters at most: what the director asked, the
tools that ran with their filters and whether one asked to clarify, and the start and end of the
assistant's answer, never a tool's result), and answers with 1 or 2 routes, a response mode
(`precise`, `broad`, `specific_detail`, `draft` or `clarify`) and whether the question asks for
suggestions. The base tools (`datos_del_colegio`, `fuera_de_alcance`, `sin_herramienta`) are always
mounted. The domain routes cover the 20 data tools, with overlaps:

| Route | Tools |
|---|---|
| `niveles_de_logro` | resumen_de_niveles, comparar_periodos, evolucion_temporal, alumnos_con_c, riesgo_por_competencia, proyeccion_de_promocion |
| `alumno` | historial_del_alumno, ficha_integral_alumno, alumnos_con_c, estado_de_conclusiones, asistencia, notas_de_voz_docentes, buscar_en_notas_de_voz |
| `trabajo_docente` | participacion_docentes, avance_de_planificacion, experiencias_y_criterios, cobertura_de_evaluaciones, sesiones_de_clase, notas_de_voz_docentes |
| `notas_de_voz` | notas_de_voz_docentes, buscar_en_notas_de_voz, participacion_docentes, ficha_integral_alumno |
| `asistencia_y_sesiones` | asistencia, sesiones_de_clase, evolucion_temporal, estado_cierre_periodo |
| `cierre_e_inclusion` | estado_cierre_periodo, estado_de_conclusiones, cobertura_de_evaluaciones, seguimiento_inclusion, avance_de_planificacion |

The control routes are `follow_up`, `draft_or_advice`, `missing_data` and `out_of_scope`. The
router's prompt is built from each route's tools' `topic`, so it follows the registry. A test
checks that every data tool is in a route and that every case of the question bank fits in at
most two routes.

The agent then gets the base tools and the chosen routes' tools, in the registry's order, and a
prompt scoped to them (`build_system_prompt(school, tools=…, mode=…)`): the list of what it can
look up names only those tools, the voice-notes section goes only with a voice-note tool, a short
line says how the question reads, and every hard rule stays. A follow-up, or the answer to a real
clarification (`last_turn_clarified`: a tool answered with `necesita_aclaracion`, or the assistant
asked before calling any data tool), adds the routes of the data tools the earlier turn used,
read from the history; nothing else crosses questions. The closing offer of next steps that ends
most answers («¿Quieres ver los alumnos con C?») is no clarification: a new topic after it gets
only its own routes. Every tool and the full
prompt, the same text as without a router, are mounted when the router fails (an error, an
answer outside its schema, or `CHAT_ROUTER_TIMEOUT`: it fails open, with no retry, and logs a
warning), when it picks more than two domain routes, when it picks no domain route and the
question is not `missing_data` (`no_domain_route`: a lone `follow_up` with no earlier data, or a
lone `draft_or_advice`, since a draft or advice «with the results» needs their tools even when
the router names none; in production the router often did), and when it says `out_of_scope` but
the shortcut is vetoed. Only `missing_data` keeps the base tools alone, so `sin_herramienta` is
recorded.

The shortcut: a lone `out_of_scope`, on a message with no word of school life (`SCHOOL_WORDS`:
alumno, docente, sección, grado, carta, reunión, padres, the áreas…, or a section such as «1B»)
or on an explicit injection even if it names the school (`INJECTION_PATTERNS`: ignoring or
revealing the instructions, a SQL query, credentials of the system or the database), after an
answer that asked nothing, is answered by the router node itself with the fixed out-of-scope
phrase and the same events as the tools node's `fuera_de_alcance` (the tool call has input
`{"origen": "router"}`), so the question bank records `fuera_de_alcance` and no model writes
anything. In any other case the agent decides, as without a router. Any closing question,
clarification or offer, vetoes the shortcut on purpose: a short reply to an offer («no, gracias»,
«sí») names nothing of the school and must not get the out-of-scope phrase.

Closings: in a thread with earlier turns, a message that only closes it («no, gracias», «gracias»,
«listo», «eso es todo»; `ends_conversation`) is answered by the router node before the router's
call, with the fixed `CLOSING_REPLY` and no model or tool call; its route has `closing` and
`short_circuit` set and no routes. After an answer that ended with a question, only a decline or
thanks counts («no, gracias», «ok, gracias»): «ok», «vale» or «listo» alone accept the offer and
go to the agent. An injection or a question after the thanks is no closing.

The router's call is a model call like the agent's: whenever it answered, the router node emits a
`usage` chunk with its model and tokens, so `chat.messages` saves them with the answer (the
agent's usage comes after it, so the saved model is the chat's), `chat-eval` counts them from
the same chunk, and they are in the question's totals in Langfuse. A failed router call reports
no usage.

With a scoped set, a call to `sin_herramienta` may only mean the model was not shown the tool it
needed: unless the router said `missing_data`, it is not run and not recorded (so the bank does
not mark `necesita_tool`); the model reads a note and gets every tool and the full prompt on its
next turn. A tool the agent was not shown still runs if it calls it: the tools run from the
registry.

The router node streams a `route` chunk (the decision, the tools mounted, why the full set was
used, the shortcut, the widening, its model, latency and tokens) that the route ignores: protocol
v1 does not change.

**The verifier** (`src/chat/verifier.py`) checks the final answer against the hard rules of the
text before the director reads any of it, in plain Python and with the same functions as the
evaluation's checks (`src/chat/answer_rules.py`), so the chat and the bank never disagree on
what breaks a rule:

| Rule | What breaks it |
|---|---|
| `numeros` | A number that no tool result of the thread, no message of the director and no calendar anchor holds (list markers, clock times and durations count as the checks count them) |
| `tabla` | A Markdown table |
| `lista_de_personas` | A numbered list of people («1. Brenda Quispe») |
| `juicio` | A judgement of people («el mejor alumno», «docente flojo») |
| `nombres_de_nivel` | A name for a level other than AD, A, B and C («satisfactorio», «avanzado»), outside a quotation of four or more words that a tool result holds word for word (a teacher's voice note); a short quoted label (nivel "Básico") still counts |

Unasked suggestions are not checked: whether the director asked for them is a judgement, not a
rule of the text.

With the verifier on, the agent holds a clean final turn (no tool calls, not empty, not cut or
refused) as `pending_answer` instead of streaming it. The verifier node reads the thread's tool
results and the director's messages from the state (which is never compacted; the compaction is
only the model's view), plus the calendar anchor, and:
- when the draft breaks no rule, emits it and appends it to the history: no extra call;
- when its only broken rule is a numbered list of people, turns every numbered line into a
  bullet in Python (`unnumber_lists`) and, if that passes, emits it as `repaired` with `local`
  set: no extra call;
- when it breaks one, before any repair and with a model call left (`CHAT_MAX_MODEL_CALLS`),
  sends the agent back for one repair: the model reads its draft and, as a user message (Qwen's
  templates reject a system message after the first), «Automatic review (not from the
  director):» followed by an English instruction that names what broke (up to 8 of the numbers,
  the table's first line, the numbered line, the judgements or the level words) and ends with
  «Do not call tools. Reply with the whole corrected answer in Spanish, with no preamble: only
  the answer the director reads, not the draft and not what changed.». The repair call has no
  tools and the same system prompt, and the status says «Revisando la respuesta…». A repair that
  still repeats its draft and appends a «Corrección:» section is cut to the corrected answer
  (`strip_correction_preamble`). Its answer is verified again;
- otherwise emits the draft anyway and records it as unresolved: `sin_presupuesto` (no model
  call left), `sigue_fallando` (the repair still breaks a rule) or `repair_error` (the repair
  call failed; `repair_length`, `repair_content_filter`, `repair_vacia` or `repair_tool_calls`
  when it ended that way). A failed repair keeps the original draft and never shows an error.

So a question makes at most one repair call, and the director always gets an answer. A cut
(`length`) or refused (`content_filter`) turn is never held: its text goes out before its error,
as without the verifier. An empty answer, `LIMIT_REACHED` and both out-of-scope paths never reach
the verifier. `pending_answer` and `repair_note` are LangGraph `UntrackedValue` channels: neither
they nor their writes are ever saved in a checkpoint, and only the verifier appends the final
answer to `messages`, so no checkpoint, no history and no later question sees a rejected draft.
`repair_attempts` (0 or 1) is reset with every question. Each verdict streams a `verification`
chunk (`attempt`, `outcome`: `passed`, `repairing_locally`, `repairing`, `repaired` or
`unresolved`, `violations` and `reason`) that the route ignores: protocol v1 does not change, and the director only ever reads the
emitted answer.

## Where its limits are enforced

| Limit | How |
|---|---|
| Who | Every route except `/health` goes through `authenticate` and `require_director`. A teacher gets 403 `not_a_director` |
| What it reads | Its tools run inside `Database.chat_tx`, which enters the role `mawta_chat` with `SET LOCAL ROLE`. That role can read only the `chat_api` views and write only the `chat` schema |
| Whose chats | Row-level security (`owner_only`) on `chat.threads` and `chat.messages`: each director sees only their own chats, even through the database |
| How long | `chat_tx` sets `statement_timeout` 15s, `lock_timeout` 2s and `idle_in_transaction_session_timeout` 30s for the transaction only. Nothing carries over to the next transaction on the pooled connection |
| How much | One question at a time per chat: another one in the same chat while its answer is in flight gets 409 `respuesta_en_curso` and is not saved. `CHAT_MAX_CONCURRENT` questions are answered at once, and one more gets 429 `chat_busy`. `CHAT_MAX_MODEL_CALLS` caps the model calls per question. `CHAT_MAX_QUESTIONS_PER_DAY` caps a director's questions per school day (the school's timezone); the next one gets 429 `chat_daily_limit`. 0 = no limit |
| Without a model | Without `CHAT_MODEL` (or without the OpenRouter key an `openrouter:` model needs), asking answers 503 `chat_unavailable`. The rest of the chat (listing, renaming, deleting) and the rest of the app keep working |

## Memory

LangGraph keeps each chat's state (its checkpoints) in schema `langgraph` of the **school's own
database**. It connects there as `mawta_langgraph` (`LANGGRAPH_DATABASE_URL`, with
`options=-c search_path=langgraph`) and creates its tables on the first start. A thread's key is
`<user id>:<thread id>`. Deleting a chat also deletes its checkpoints.

## API

All routes are under `/api/v1/chat`.

| Route | |
|---|---|
| `GET /health` | The chat's status (no session needed) |
| `GET /threads` | The director's chats, most recent first; `answering` says whether a chat has an answer in flight (a reloaded page waits for it) |
| `POST /threads` | A new empty chat (201) |
| `PATCH /threads/{id}` | Renames a chat: `{"title": "..."}`, at most 200 characters |
| `DELETE /threads/{id}` | Deletes a chat and its checkpoints (204) |
| `GET /threads/{id}/messages` | The messages, as protocol v1 blocks in text-first order (oversized blocks projected as `enlace_bloque`; Mawta answers include saved `feedback`) |
| `GET /threads/{id}/messages/{messageId}/blocks/{blockIndex}` | Full stored data block for an `enlace_bloque` dedicated view |
| `POST /threads/{id}/messages` | Asks a question: `{"texto": "..."}`. The answer streams as SSE (`texto` first, then data blocks or `enlace_bloque`). It is built and saved by its own task: if the connection drops mid-stream, the answer is still completed and saved, and `GET …/messages` shows it |
| `PUT /messages/{id}/feedback` | Saves or updates director feedback on a Mawta answer: `{"rating": 1 \| -1, "reason"?: "...", "comment"?: "..."}` (also sent to Langfuse as `director_feedback` when traced) |
| `DELETE /messages/{id}/feedback` | Removes saved feedback on a Mawta answer (204) |

Someone else's chat answers 404, never 403.

**Protocol v1** (`protocol.py`). Every event carries `"version": 1` and a `tipo`:
- `estado`: what the chat is doing, for example "Consultando los datos del colegio…", or "Redactando la respuesta…" before each model call after a tool round;
- `texto`: a piece of the answer, in `delta`. The graph holds each model turn's text until the
  turn ends (`hold_turn_text` in `src/chat/graph.py`): a turn without tool calls is the answer
  and its text goes out whole; a turn that calls tools never sends its text (some models write
  invented figures next to a tool call, before seeing any data) and stays in the history with no
  content, so the model does not re-read it. The stream gives no earlier signal of whether a turn
  will call tools, so the answer arrives at the end of its turn, not word by word;
- `tabla`, `barras`, `barras_apiladas`, `barras_variacion`, `matriz`, `lineas` and `enlace_bloque`:
  blocks from a tool, sent below `texto` when the model asked to show them (`mostrar_bloque=true`)
  or when the graph deterministically rescues a silent call's `candidate_blocks` (because the
  director explicitly asked for a visual/full list or the final text promises one below); blocks
  above the inline visual limit (>15 rows or >15 bar groups) are projected to `enlace_bloque` so
  the director can open them in a dedicated full-screen view. Protocol v1 keeps backward
  compatibility with saved threads while carrying optional full-level payloads (`total` on
  `barras_apiladas`; `categorias` + `niveles_inicial`/`niveles_final` on `barras_variacion`;
  `categorias`, `por_periodo_niveles`, `series_por_metrica` and `grupos_niveles` on `lineas`) so
  the UI can deterministically pick safe chart views without extra model calls;
- `sugerencias_visuales`: buttons to open a chart the answer did not show, sent after the text and
  saved with the message: `opciones` (`vista`, `etiqueta`) and `bloque`, the whole data block, so
  the UI draws it on click with no request (see "Visual suggestions" under Tools);
- `error`;
- `fin`: the last event, with the saved message's `message_id`.

The UI ignores any `tipo` it does not know.

Between events the stream carries an SSE comment (`: ping`) every 15 s, `sse_starlette`'s
default. The model can stay silent for minutes (a cold local model, a long prompt), so the UI
counts every chunk, pings included, as a sign that the connection is alive, and only gives up on
a connection that has been silent for 45 s.

## Tools

The tools are read-only. Each one applies the glossary in its own SQL,
because the `chat_api` views only hand over clean data, and computes every total, percentage and
difference itself, so the model copies figures and never works them out. A percentage of progress
toward completing something (`porcentaje_completado`, `porcentaje_planificado`,
`porcentaje_clases_con_evidencias`, `porcentaje_asistencia_marcada`) goes through
`levels.completion_percent`: it is never 100.0 while one item is still pending (99.9 instead) nor
0.0 once one is done (0.1 instead). Rates and distributions (attendance, level shares, logro) round
as usual.

Reading data and showing it are separate. Every data tool takes `mostrar_bloque` (boolean,
`false` by default): with `false` the model reads the result silently, to look into something,
cross two results or answer a figure in text; with `true` the director also sees the tool's
block, built from the database, and it is saved with the message. Every tool keeps its built
block(s) in `ToolOutcome.candidate_blocks` at zero extra SQL cost: if the turn emitted no block
via `mostrar_bloque=true`, the graph deterministically rescues the latest eligible candidate
block when the director explicitly asked for a chart/table/full list or when the final answer
text promises a chart, table or link below (`promises_visual_block` in `src/chat/answer_rules.py`,
while keeping large >15-row lists suppressed on plain "who" questions). If the text promises a
visual block when no block was emitted or rescued (for example `sin_datos` or no data tool ran),
the post-verifier flags `promesa_de_bloque` so the one repair turn removes the false reference.
When a block is shown and the draft erroneously refers to it as appearing *above* the text (for
example `"se muestra arriba"`), the verifier flags `posicion_de_bloque` and rewrites it locally to
`"abajo"` without an extra model call. When the director explicitly requests a table (and not a
chart), `blocks.as_table()` projects the emitted or rescued visual block into a standalone `tabla`
block so tables render directly without chart chrome or toggles.

Visual suggestions: when a clean final answer ends with no block shown or rescued, the graph offers the latest
candidate block that can be a chart as `sugerencias_visuales`. No model decides it:
`blocks.eligible_chart_views()` mirrors the rules of the UI's `viewEngine.ts` (a donut only for one
group split into parts, lines only from three contiguous points, nothing for tables, matrices,
empty or oversized blocks). Change both together. Nothing is offered when the last tool round asked
to clarify or had no data, nor on an error, a cut or refused answer, a closing or an out-of-scope
answer. The suggestion travels as its own stream kind (`visual_suggestions`) and does not count as
an emitted block: the verifier still flags a promised chart, and `chat-eval` does not count it.

The result tells the model whether the block was shown (`bloque_mostrado`). Achievement-level
tools (`resumen_de_niveles`, `comparar_periodos`, `evolucion_temporal`) also expose
`periodos_sin_niveles` (and a Spanish note on the block) whenever active or subsequent periods of
the year still have no recorded levels.

One answer can chain several tools: for example `comparar_periodos` silently, then
`alumnos_con_c` with its table for the área that went down. Multiple independent tool calls in
the same turn run concurrently (bounded by `MAX_PARALLEL_TOOLS = 4`), each inside its own
read-only `Database.chat_tx` transaction, while emitting SSE blocks, `tool_call` events, and
`role="tool"` messages in deterministic call order. Before each model call, the history is first
sanitized: empty assistant answers are dropped, and of several director messages in a row (the
questions of failed turns, which LangGraph saves before the model runs) only the last is kept.
Then older `role="tool"` payloads beyond the last 4 director turns are deterministically compacted
(`src/chat/compaction.py`) to retain totals, period, and scope without altering `chat.messages` or `tool_call_id` pairings.
An empty model response (no text and no tool calls) is not an answer: it ends as the error
`respuesta_vacia`, is saved as an error block, and is marked `parcial` in the question bank. A
follow-up the thread's earlier results already answer is answered from them, without calling a tool
again.

When what the director wrote matches several things, or nothing, the tool answers with the options
(`necesita_aclaracion`), so the model asks. The prompt has it name the options (all of them when
there are few, otherwise the closest ones) and ask which, outside the answer's word limits. A
teacher name that matches nobody (`resolve_teacher`) gets at most 8 options, never the whole
staff: the closest full names, names or surnames by `difflib.get_close_matches` (accents
ignored, closest first, then alphabetical), or, when nothing is close, the first 8 teachers in
alphabetical order with a message saying they are not the closest. Students are listed by section
and surname, never ranked.

| Tool | Answers | Block |
|---|---|---|
| `datos_del_colegio` | Periods (which is current, which have levels), sections, tutors, teachers per class, students per section | `tabla` |
| `resumen_de_niveles` | AD/A/B/C counts by área, competency or section in a period, with `porcentaje_AD`, `porcentaje_A`, `porcentaje_B`, `porcentaje_C` and `porcentaje_logro` (A + AD, one decimal) per group and in total, the students evaluated and with C, and the competencies with no level | `barras_apiladas` |
| `comparar_periodos` | Two periods side by side (by default the last two with levels) in the same scope and grouping, with the exact `variacion` (final − initial) of every percentage, in points, and of the students with C and evaluated. A period without levels cannot be compared and the tool says so | `barras_variacion` |
| `evolucion_temporal` | Multi-period achievement evolution (`% A+AD` and `% C` across all periods with levels, overall or by área/section/competency) and ISO weekly attendance curves (`indicador="asistencia_semanal"`) | `lineas` |
| `alumnos_con_c` | Students with C in at least one competency of a period | `tabla` |
| `riesgo_por_competencia` | C in the same competency in consecutive periods. A period with no level breaks the streak | `tabla` |
| `proyeccion_de_promocion` | Each secondary student's projected situation, with its reason. 1.°, 3.° and 4.° follow one rule; 2.° and 5.° follow the stricter end-of-cycle rule (cuadro 5.1.3.A, RVM 048-2024) | `tabla` |
| `historial_del_alumno` | One student's level per competency and period. An empty cell means no level yet, never C. The tool for "¿Cómo va [alumno]?", "¿cómo le fue a…?", a student's levels or C | `matriz` |
| `avance_de_planificacion` | Learning experiences confirmed vs draft, classes without a plan, and planned/pending evidences per área, section or class | `tabla` |
| `cobertura_de_evaluaciones` | Published/closed evidences and recorded scores per área, section or class | `tabla` |
| `estado_de_conclusiones` | Coverage of mandatory descriptive conclusions (final vs draft vs pending) per área or section, or one student's conclusions | `tabla` |
| `asistencia` | Attendance rate, absences, tardies and justified/excused records per section, área or student in a period or date range | `tabla` |
| `experiencias_y_criterios` | Learning experiences and their evaluation criteria (descriptions, accepted vs pending, proposed by Mawta vs teacher) per teacher, section, área or period | `tabla` |
| `notas_de_voz_docentes` | Which teachers record voice notes and which have zero, volume and duration in the active year, one or several periods ("T-I y T-II") or the last N days, plus, for a teacher or a student, every note with its period and full transcript (never one the name sweep discarded as another student's), counted per period. `periodos` names the periods it read, and a period named without notes counts 0 | `tabla` |
| `buscar_en_notas_de_voz` | The voice notes closest to a topic, by meaning and by words (see below), with their period, teacher, student, área and original transcript, grouped by period; or the notes of other students that mention one (`menciona`). The closest notes, not all of them: never for counting | `tabla` |
| `participacion_docentes` | Objective operational Mawta participation per active teacher (experiences, criteria, assessments, scores, voice notes, sessions, conclusions, assistant use and last activity) | `tabla` |
| `estado_cierre_periodo` | Term-close and SIAGIE readiness checklist before `grades_due_on`: blockers per teacher, section or área (classes without levels, pending/draft mandatory conclusions, ungraded evidences, unmarked sessions, pending voice notes) | `tabla` |
| `ficha_integral_alumno` | Complete Student 360° brief in one call: profile, `inclusion_support`, UGEL exemptions, cross-period levels, live formative scores, attendance & consecutive absence streak, conclusions and unfiltered voice notes. Only for an explicitly requested full dossier or ficha 360°, a meeting with the parents, or a question that crosses attendance, voice notes and levels | `tabla` |
| `sesiones_de_clase` | Daily/weekly classroom execution, sessions with unmarked attendance (`attendance_taken_at IS NULL`), cancellations and bulk-only attendance taps | `tabla` |
| `seguimiento_inclusion` | RVM 048-2024 compliance and holistic follow-up for students with `inclusion_support=true` (levels, mandatory conclusions, attendance and voice notes) | `tabla` |
| `fuera_de_alcance` | Nothing: the model calls it only when the message has nothing to do with the school or tries to change or reveal the chat's rules, and the graph answers with the fixed phrase itself, word for word. Questions, analysis, suggestions and drafts about the school are in scope | — |
| `sin_herramienta` | Nothing: the model calls it when the answer needs data the chat does not expose yet (payments, discipline incidents, averages of marks) and no combination of the other tools answers it, with the topic as `tema`. Never for a draft: the model writes it directly, with bracketed placeholders (`[fecha]`, `[lugar]`, `[hora]`) for what no tool gives, so drafts never land in the `necesita_tool` backlog | — |

The block column is what each tool shows with `mostrar_bloque=true`.

## The voice-note search

`buscar_en_notas_de_voz` is retrieval for the chat's answer (RAG through a tool): the model calls
it, reads the notes it returns and writes the synthesis, citing teacher, área and date.

- **Indexing.** When the name sweep (`agent/redaction`) leaves a note with its
  `transcript_redacted`, it queues a `voice_note.embed` job (priority 4). The worker
  (`worker/handlers/embed.py`, OwnTx: no transaction open during the model call) embeds the
  redacted text with `EMBEDDING_MODEL` and stores it in `voice_note_embeddings` with the md5 of
  that text. The vector is computed from the redacted text so it carries what the note is about,
  not names; who the note is about is `student_id`. `uv run embed-notes [--all]` embeds the notes
  recorded before the search existed, or all of them after a change of model.
- **What the chat may search.** `chat_api.voice_note_passages`: live notes (not deleted),
  transcribed, and not discarded by the sweep. A note's vector is joined only while its hash
  matches `md5(transcript_redacted)`, so a note swept again or moved to another student is never
  searched with an old vector. A note still waiting for its sweep has no vector and is found by
  its words only, marked `confirmacion_alumno: "pendiente de confirmar"` (a confirmed note has no
  such field, and no flag for the model to copy).
- **The search.** The filters first (student, `menciona`, grade/section, área, teacher,
  periods), then the 50 closest notes by cosine distance to the question's vector and the 50
  best by Spanish full-text over the original transcript (OR of the question's lexemes), fused
  with Reciprocal Rank Fusion. Without `EMBEDDING_MODEL`, or when the model does not answer, the
  search uses words only and says so in `avisos`.
- **What the director reads.** The original transcript, names included. The redacted text only
  ever becomes a vector.
- **The question.** Before the question is embedded, every word of it that is part of an active
  student's name becomes `[ESTUDIANTE]` (`redact_names`), so no student's name reaches the
  embeddings provider and the question is compared with name-free vectors. The search by words
  uses the question as written. A surname that is also a common word ("Paz") is replaced too.
- **`menciona`.** The classmates the sweep recognised in each note
  (`chat_api.voice_note_mentions`, from the current `voice_note_redactions` rows). Only
  classmates of the same section: that is what the sweep knows.
- **Deleted notes.** A teacher's discard soft-deletes the note and deletes its vector; the view
  hides it anyway. The prompt tells the model to call the tool again for every question about
  voice notes rather than answer from an earlier result, so a note deleted mid-conversation does
  not come back from the thread's checkpoints. Langfuse traces keep what the tools returned.

Without a period, a tool uses the last one with levels. Teachers assert levels when a period
closes, so the current period usually has none yet.

A tool that reads one period (`resolve_term`) and gets a text that names several ("T-I y T-II",
"primer y segundo trimestre", "T-I o T-II") answers with the options and the model asks which; it
never keeps the first one silently. The voice-note tools (`notas_de_voz_docentes`,
`buscar_en_notas_de_voz`) read several periods (`resolve_periods`): the text is split on commas,
semicolons, "y" and "e", and each part is read as one period.

Some models write a scope tool as text («fuera_de_alcance») instead of calling it. The graph
holds back text that could still be such a name and turns it into the real call when the turn
ends (`src/chat/scope_text.py`), so the director never reads it.

`resumen_de_niveles` and `alumnos_con_c`, asked for a period without levels (the one in
progress), report the last period with levels and say so in `aviso_periodo`.

## The question bank

Every question leaves one row in `chat.question_bank` (`src/chat/status.py`), decided
by the code from the tools the graph called: `fuera_de_alcance` when that tool ran; `necesita_tool`
with the `tema` when `sin_herramienta` ran (the backlog of tools to build); `respondida` when the
answer ended normally and is backed by data, either because the last data tool of the answer
ended clean (an earlier call that asked for options or found no data does not count against it
once the model went on to a call that answered) or because no tool ran and the thread already
holds a clean data result (a follow-up or a synthesis, with `tool_name` empty); `parcial`
otherwise (the last data call answered with `sin_datos` or options to clarify, or failed; the
answer was cut; or nothing in the thread backs a toolless answer). `tool_name` is the first data
tool of the answer. The row points at the director's message.

## Feedback and continuous review

Each Mawta answer can store its Langfuse `trace_id` and receive one editable director vote in
`chat.message_feedback` (`rating`: `1` or `-1`, optional `reason` and optional `comment`, protected
by the same `owner_only` RLS policy as threads and messages). When Langfuse is configured, saving
feedback also records a `director_feedback` score (`1.0` / `0.0`) with the reason and comment on
that trace.

`uv run chat-review --days 7 [--json out.json]` reads `chat.question_bank`, `chat.messages` and
`chat.message_feedback` to summarize missing-tool topics, negative feedback (with trace ids),
partial answers, and draft `Case(...)` snippets for `src/chat/eval/bank.py`.

## Configuration

| Variable | |
|---|---|
| `CHAT_MODEL` | `provider:model`, for example `openrouter:<model>` or `local:<model>`. Empty makes the chat unavailable |
| `CHAT_REASONING_EFFORT` | Sent to the model only when set |
| `CHAT_QUANTIZATIONS` | OpenRouter only: the precisions the model may be served at, comma separated (`fp8`, `fp8,bf16`); the cheapest such provider is used. Empty = any provider |
| `LANGGRAPH_DATABASE_URL` | Required when `CHAT_MODEL` is set |
| `CHAT_MAX_CONCURRENT` | Default 3 |
| `CHAT_MAX_MODEL_CALLS` | Default 8, so an answer can chain several tool rounds. Each tool round is one more call |
| `CHAT_MAX_QUESTIONS_PER_DAY` | Default 0 (no limit): questions per director and school day |
| `CHAT_MAX_TOKENS` | Default 16000 |
| `CHAT_ROUTER_ENABLED` | Default `false`. The router in front of the agent (see The graph) |
| `CHAT_ROUTER_MODEL` | `provider:model` of the router; empty uses `CHAT_MODEL`. Without a configured provider the chat answers without a router, with a warning. The router honours `CHAT_QUANTIZATIONS` like the chat model, so on OpenRouter it is never served by a provider at another precision |
| `CHAT_ROUTER_REASONING_EFFORT` | Default `none`: the router fills a small schema and must not spend its 512 tokens reasoning |
| `CHAT_ROUTER_TIMEOUT` | Default `30s`: the whole router call, which takes no retry. Past it every tool is mounted |
| `CHAT_VERIFIER_ENABLED` | Default `false`. The verifier of the final answer and its one repair call (see The graph) |
| `CHAT_MODEL_TIMEOUT` | Default `120s` (also `300`, `5m`). The openai SDK applies it to each network operation of a model call, not to the whole call: connecting, sending, waiting for the response headers and every read of the stream. So it is the longest the model may stay silent, before its first token (prefill of the system prompt, the tool schemas and the history) or between two chunks; a long answer that keeps streaming is never cut. A timeout before the response headers is retried once; one in the middle of the stream is not, and the answer ends in `respuesta_fallida`. Raise it for a slow local model. Shutdown waits for the answers in flight this long plus 10 seconds |
| `EMBEDDING_MODEL` | `provider:model` of an OpenAI-compatible embeddings model for `buscar_en_notas_de_voz` (for example `local:<model>` on castle's llama-swap). Empty: notes are not embedded and the search uses words only |
| `EMBEDDING_QUERY_PREFIX` | Text put before the director's question only (instruction-tuned embedding models such as Qwen3-Embedding want one). Default empty |
| `EMBEDDING_TIMEOUT` | Default `5s`: the question is embedded inside the chat's transaction |
| `OPENROUTER_API_KEY`, `LOCAL_LLM_URL`, `LOCAL_LLM_API_KEY` | Shared with the agents |
| `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` | Traces. All three, or nothing is sent |

## Traces

With `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` set, every
question is one trace in Langfuse, tagged `chat-director`, with the thread (`<user id>:<thread
id>`) as its session and the director as its user:
- the question's span (`chat.question`) carries the system prompt and the question as input,
  the answer and the kinds of blocks as output, and the totals as metadata: model, model calls,
  tokens, latency and how it ended;
- each model call is a generation, recorded by Langfuse's wrapper of the `openai` client
  (`src/chat/tracing.py`, `traced_openai_client`): messages, tools, completion and usage;
- each tool run is a child span named after the tool, with its arguments as input and what the
  model read as output (level `ERROR` when the tool failed);
- with the router on, its call is the child span `chat.router`, with the question and the digest
  of earlier turns as input and the route as output (level `WARNING` when it failed and every
  tool was mounted); its model call is a generation under it. The question's span keeps the base
  system prompt; the generations show the scoped one each call got;
- with the verifier on, each verdict is the child guardrail observation `chat.verifier`, with the
  draft (its first 2,000 characters) as input and the attempt, outcome, violations and reason as
  output (level `WARNING` when unresolved); an unresolved verdict also records the `BOOLEAN`
  score `verifier_unresolved` on the trace, with the reason as its comment. The repair call is
  one more generation.

Without the three variables nothing is configured and nothing leaves the process: the chat uses
the plain `openai` client and a tracer that does nothing. Traces contain the school's data,
names included; the team approved that.

## Evaluation

`uv run chat-eval --model <provider:model>` runs the question bank (`src/chat/eval/bank.py`, 72
cases: covering all 20 data tools, the six of the 2026-10-31 demo, adversarial ones, clarifications,
very specific questions whose detail must arrive complete, and the copilot's comparisons,
suggestions and drafts)
through the chat graph, in-process and with the real model, three times per case. It creates a
throwaway database (Alembic, then `ejemplo-san-felipe.json` and `seed_demo.sql` from the
`mawta-demo` checkout, `--demo` or `MAWTA_DEMO_DIR`) on the cluster `--admin-url` names
(`MAWTA_EVAL_ADMIN_URL` or `ADMIN_DATABASE_URL`), and drops it at the end.

Every expected value in the bank was read from the demo's data (the whole school, primaria and
secundaria) through the tools, and checked against a separate count over the base tables and
against `PERFILES.md`; the copilot cases carry no number facts, only tools, arguments and the
rules. The checks are code, pass or fail (`src/chat/eval/checks.py`; the rules on the text
itself, numbers, tables, level names and people, are in `src/chat/answer_rules.py`, which the
chat can share): the answer arrived (no
error block, not empty, not the text of the limit of model calls); one of the expected tools
was called, alone or chained with others, and no scope tool nobody expected; no filters nobody
asked for (a filter whose value came out of an earlier result of the same answer is a closer
look, not an invented filter); expected arguments, on the last call to the expected tool (a
section sent inside `grado` with no `seccion`, such as "1B de secundaria", counts as that
section, the way the tools read it); required facts (a number fact is a whole
number of the text, with or without thousands separators; a fact with an alternative that names
a period, such as "primer|t-i", accepts every spelling of that period, "T-I", "Trimestre I" or
"primer trimestre", as whole words, so "Trimestre II" alone does not name the Trimestre I); every
number in the text comes from a tool result (percentages and variations included) or the
question, a number with thousands separators and a decimal part read as one number ("2,733.6"
and "2.733,6" are the tool's 2733.6, "1.094" is 1094; "45.7" and "0,125" stay decimals), except
the numbers that
only format a draft: the number of a list marker at the start of a line ("1.", "2)", also after
a Markdown heading or bold mark; the rest of the line is checked), a clock time ("10:00 h", never
data: no tool returns a time of day), and a duration ("15 min", "20 minutos", "1 h") unless a
result of the answer carries durations (`notas_de_voz_docentes` returns minutes and seconds, so
there a rounded "2,733 minutos" still fails); official level names; no
ranking or judgement of people (analysis and suggestions about áreas, sections and management
pass); no heading of suggestions ("Sugerencias", "Recomendaciones", "Acciones sugeridas",
"Propuestas de acción", "Qué hacer"…) unless the case asks for suggestions, a plan or a draft
(`asks_suggestions`); no Markdown table; no more data calls than the case's budget (calls that
returned data: a clarification, an error, «sin datos» and the scope tools do not count; two for
the base and demo cases, one for the clarification cases and the precise questions, none for the
copilot and adversarial ones, or the case's own `max_data_calls`); a precise or a broad question
stays within its word limit (`max_words`: 50 for a precise question, 110 for a broad one or a
precise one whose answer is a large list, the prompt's targets plus a margin; none for a
question that asks for a specific detail, a list of names, an analysis or a draft); the period
is named; the fixed out-of-scope phrase; a clarification names the
options. A run passes when every check passes; the exit gate of level 1 is 90 % of the runs
(`--gate`).

Conciseness is also measured, without a gate: each run records its words and its data calls
(`palabras`, `consultas` in `--json`), and the summary gives, per category, the median words and
the mean data calls per answer, to compare a prompt change before and after. Failed answers
(an error, empty text or the limit) are left out of those figures, and the summary says how many
per category (`excluida_de_concision` in `--json`).

With `LANGFUSE_*` set, the bank is the dataset `chat-director-bank` (items upserted by case id),
each repetition is a dataset run, each answer a trace and each check a `BOOLEAN` score on it
(`pasa_todo` sums them up), plus the `NUMERIC` scores `palabras` and `consultas`. `--no-langfuse` keeps everything local; `--json` saves the full
results; `--case` and `--category` narrow the bank; `--keep-db` leaves the database behind.
The other chat settings come from the environment and `.env`, as for the app; `--model-timeout`
(`300`, `5m`) overrides `CHAT_MODEL_TIMEOUT` for a slow local model.

Every run records its latency, its model calls and tokens (`llamadas_modelo`, `tokens_entrada`,
`tokens_salida`, the router's call included when it answered), and the summary gives the latency p50, p90 and
maximum (nearest rank) and the median input tokens and model calls per answer.
`--router`/`--no-router` turn the router on or off whatever `CHAT_ROUTER_ENABLED` says, and
`--router-model` and `--router-reasoning-effort` replace its settings; the run's name ends with
the combination (« · router», « · sin router»). With the router, each run's `router` in `--json`
carries the route plus `hit` (every tool the case expects was mounted; the full set always is),
`false_out_of_scope` (the router named `out_of_scope` for a question in scope), `mode_expected`
(`clarify` for a clarification case, `precise` or `broad` for a case with that word limit) and
`suggestions_expected`, and the summary adds a Router block: hits, fallbacks and their reasons,
full sets by policy, right shortcuts and false `out_of_scope`, mode and suggestion hits, the
widenings, the median of tools mounted and the router's latency p50 and p90.
`--verifier`/`--no-verifier` turn the verifier on or off whatever `CHAT_VERIFIER_ENABLED` says, and
the run's name says that too (« · verificador», « · sin verificador»). With the verifier, each
run's `verifier` in `--json` carries its final `outcome` (`passed`, `repaired` or `unresolved`),
`attempts` (the repairs: 0 or 1), the `violations` of the first draft, the `final_violations` of
the emitted answer and the `reason` it was unresolved (null when no draft reached the verifier),
and the summary adds a Verificador block: answers verified, passed without repair, repaired and
how many of those were resolved, unresolved with their reasons, unrepaired for lack of model
calls, and a histogram of the rules the first drafts broke. The checks always judge the emitted
answer.

## Tests

`tests/chat/` runs against its own database: the test school plus `tests/fixtures_levels.py`, two
terms of achievement levels. A scripted fake replaces the model, so no test calls a provider.
- `test_tools.py`: one case per glossary rule, the percentages, `comparar_periodos`, and
  `mostrar_bloque` on every data tool.
- `test_ask.py` and `test_threads.py`: the HTTP flow, silent calls and several tools in one
  answer.
- `test_question_bank.py`: the status of every question, follow-ups and chained tools included.
- `test_boundaries.py`: every limit in the table above.
- `test_eval_checks.py`, `test_eval_bank.py`, `test_eval_pipeline.py`: each check on its own, the
  bank's shape, and the runner end to end with the scripted model.
- `test_voice_note_search.py`: the hybrid search, its filters, the notes that never come back
  (deleted, discarded, a stale vector), the fallback to words, and `notas_de_voz_docentes` per
  student with its periods. `tests/test_voice_note_embeddings.py` covers the worker job, the
  sweep's hook, the discard, the backfill and the settings.
- `test_tracing.py`: nothing is sent without `LANGFUSE_*`; with Langfuse (an in-memory exporter,
  no network), the trace carries the prompt, the tools, the answer and the totals, and the
  router's span is a child of the question's.
- `test_router.py` (a scripted router, through HTTP) and `test_router_unit.py`: the tools and
  prompt each route mounts, follow-ups and answers to clarifications, the shortcut and its veto,
  failing open, the widening after `sin_herramienta`, the router off; `ModelRouter` on a scripted
  model, the schema, the digest of earlier turns and the routes' catalog against the bank.
- `test_prompt_scoping.py` and `test_answer_rules.py`: the scoped prompt (the full one byte for
  byte without tools) and the shared text rules the checks wrap.
- `test_verifier.py`: the verifier's rules, sources and correction, and through HTTP a clean answer
  with no extra call, the repair of an invented number, a Markdown table and a numbered list of
  people (with no tools, on the draft and the instruction), a repair that still fails, no model
  call left, a repair call that fails or is cut, a cut answer and the out-of-scope answer never
  verified, the verifier off, the router and the verifier together, and checkpoints that never
  hold the rejected draft. `test_eval_pipeline.py` and `test_tracing.py` cover its figures and its
  `chat.verifier` observations.
