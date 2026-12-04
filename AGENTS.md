## Project

Mawta's backend: one Python service per school, with the API, the job worker, the AI agents and the
director chat. Each school has its own Postgres database, and there is no tenant anywhere.

### Conventions

- The schema changes in `src/mawta_schema/` first. Then generate the migration with
  `alembic revision --autogenerate`, read it and fix it by hand (`docs/schema.md`).
  `alembic check` must stay clean.
- Queries go in `src/repo/` (or `src/chat/`), written in SQLAlchemy Core. Do not use an ORM
  Session, and do not keep `.sql` files in this repo.
- Requests run through `Database.user_tx` / `auth_tx` as `mawta_app`. The chat's tools run through
  `chat_tx`, as `mawta_chat`, and may read only the `chat_api` views.
- Run the database tests with `MAWTA_TEST_ADMIN_URL` set and `pytest -rs`. A run with skipped tests
  verified nothing. The tests read it from the environment, not through `Settings`; a git-ignored
  `.env` that sets it works with `uv run --env-file .env pytest -rs`.
- If the linter or the language server (LSP) shows a warning, fix it.
- Write prompts and Markdown documentation in English. User-facing text and the chat's tools stay
  in Spanish. Keep literal identifiers, commands, schema values and file paths as they are.
