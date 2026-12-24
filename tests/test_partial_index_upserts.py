"""The upserts deduped by a partial index whose predicate lists statuses.

Postgres must prove that the ON CONFLICT predicate implies the index's own. It can do that only
while it sees the statuses: psycopg prepares a statement after five uses, and Postgres tries a
generic plan after five more, where a status sent as a parameter is just `$n`. So the eleventh use
of one connection is the first that can fail.
"""

import uuid
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from db import engine_for
from mawta_schema.tables import AgentGeneration, Job
from repo.agent_generations import create_generation
from repo.jobs import enqueue_job
from tests.conftest import FX, Databases

USES = 12  # one more than the first use that gets a generic plan


@pytest.fixture
async def conn(databases: Databases) -> AsyncIterator[AsyncConnection]:
    """One connection and one transaction, rolled back at the end. A rollback in between would
    make psycopg forget the statements it prepared."""
    engine = engine_for(databases.admin_url, pool_size=1, max_overflow=0)
    async with engine.connect() as connection:
        yield connection
        await connection.rollback()
    await engine.dispose()


async def generate(conn: AsyncConnection, target_key: str) -> bool:
    _, created = await create_generation(
        conn,
        agent="planning",
        kind="criteria",
        class_id=FX.class_mat_5b,
        requested_by=FX.teacher_quispe,
        target_key=target_key,
        deadline=timedelta(minutes=5),
    )
    return created


async def test_create_generation_on_a_reused_connection(conn: AsyncConnection) -> None:
    prefix = f"test:{uuid.uuid4()}"
    for n in range(USES):
        assert await generate(conn, f"{prefix}:{n}")
    assert not await generate(conn, f"{prefix}:0")
    count = select(func.count()).where(AgentGeneration.target_key.startswith(prefix))
    assert await conn.scalar(count) == USES


async def test_enqueue_job_on_a_reused_connection(conn: AsyncConnection) -> None:
    prefix = f"test:{uuid.uuid4()}"
    for n in range(USES):
        await enqueue_job(conn, "agent.generate", 1, {}, unique_key=f"{prefix}:{n}")
    await enqueue_job(conn, "agent.generate", 1, {}, unique_key=f"{prefix}:0")
    count = select(func.count()).where(Job.unique_key.startswith(prefix))
    assert await conn.scalar(count) == USES
