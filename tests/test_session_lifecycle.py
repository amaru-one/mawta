"""A class session's lifecycle over the API: start inside the window, nothing recorded before it,
ending with complete attendance, resuming, the plan marks, the automatic close and a forgotten
class.

The sessions are created relative to the database clock, on the school's calendar day, so the
rules are exercised as they run in production. Each test removes the sessions it creates.
"""

import uuid
from collections.abc import AsyncIterator
from typing import Any, LiteralString, cast

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import create_async_engine

from db import sa_url
from tests.conftest import FX, Admin, Client, Databases, Login, error_code, returned
from tests.planning_helpers import admin_script, create_plan_class, drop_plan_class
from worker.handlers.autoclose import session_autoclose

TODAY = "(now() at time zone 'America/Lima')::date"


class Sessions:
    """Creates sessions of Matemática 5to B (five students) and removes them afterwards."""

    def __init__(self, admin: Admin) -> None:
        self.admin = admin
        self.ids: list[uuid.UUID] = []

    async def new(
        self,
        start_minutes: int,
        end_minutes: int,
        *,
        day: str = TODAY,
        status: str = "scheduled",
        term: uuid.UUID = FX.term_ii,
    ) -> uuid.UUID:
        """A session scheduled from now + start_minutes to now + end_minutes, dated `day` (an
        SQL date expression). A started status gets its start time and teacher."""
        session_id = uuid.uuid4()
        started = status in ("in_progress", "completed")
        # The microseconds keep class_sessions_class_start_key unique across sessions.
        query = f"""
            insert into class_sessions (id, academic_year_id, class_id, term_id, session_date,
                                        scheduled_start_at, scheduled_end_at, status,
                                        actual_start_at, started_by_id, actual_end_at)
            values (%s, %s, %s, %s, {day},
                    now() + make_interval(mins => %s) + random() * interval '1 second',
                    now() + make_interval(mins => %s), %s,
                    case when %s then now() + make_interval(mins => %s) end,
                    case when %s then %s::uuid end,
                    case when %s = 'completed' then now() + make_interval(mins => %s) end)
            """
        # `day` is one of this module's own SQL date expressions, never input.
        await self.admin.execute(
            cast(LiteralString, query),
            (
                session_id,
                FX.year_a,
                FX.class_mat_5b,
                term,
                start_minutes,
                end_minutes,
                status,
                started,
                start_minutes,
                started,
                FX.teacher_quispe,
                status,
                end_minutes,
            ),
        )
        self.ids.append(session_id)
        return session_id

    async def row(self, session_id: uuid.UUID) -> dict[str, Any]:
        cur = await self.admin.execute("select * from class_sessions where id = %s", (session_id,))
        return dict(returned(await cur.fetchone()))

    async def cleanup(self) -> None:
        for session_id in self.ids:
            await self.admin.execute(
                "delete from attendance_records where session_id = %s", (session_id,)
            )
            await self.admin.execute(
                "delete from jobs where kind = 'session.autoclose' and payload->>'session_id' = %s",
                (str(session_id),),
            )
            # Soft-deleted: the events that name the session are append-only and keep it.
            await self.admin.execute(
                "update class_sessions set deleted_at = now() where id = %s", (session_id,)
            )


@pytest_asyncio.fixture
async def sessions(admin: Admin) -> AsyncIterator[Sessions]:
    s = Sessions(admin)
    yield s
    await s.cleanup()


@pytest_asyncio.fixture
async def quispe(login: Login) -> str:
    return await login(FX.user_quispe)


def path(session_id: uuid.UUID, suffix: str = "") -> str:
    return f"/api/v1/sessions/{session_id}{suffix}"


async def mark_all(client: Client, token: str, session_id: uuid.UUID) -> None:
    resp = await client.do(token, "POST", path(session_id, "/attendance/mark-all-present"))
    assert resp.status_code == 200, resp.text


async def test_start_inside_the_window_queues_the_automatic_close(
    client: Client, quispe: str, sessions: Sessions, admin: Admin
):
    sid = await sessions.new(-10, 35)

    resp = await client.do(quispe, "POST", path(sid, "/start"))

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "in_progress" and body["can_start"] is False
    assert body["actual_start_at"] and body["start_deadline"]
    cur = await admin.execute(
        "select j.status, j.run_after = cs.scheduled_end_at + interval '30 minutes' as on_time"
        "  from jobs j join class_sessions cs on cs.id::text = j.payload->>'session_id'"
        " where j.kind = 'session.autoclose' and cs.id = %s",
        (sid,),
    )
    job = returned(await cur.fetchone())
    assert job["status"] == "scheduled" and job["on_time"]
    # Starting again changes nothing.
    again = await client.do(quispe, "POST", path(sid, "/start"))
    assert again.status_code == 200 and again.json()["actual_start_at"] == body["actual_start_at"]


async def test_start_is_refused_outside_the_day_and_the_window(
    client: Client, quispe: str, sessions: Sessions
):
    tomorrow = await sessions.new(60, 120, day=f"{TODAY} + 1")
    forgotten = await sessions.new(-80, -31)
    closed_term = await sessions.new(-10, 35, term=FX.term_i)

    for sid, code in (
        (tomorrow, "session_not_today"),
        (forgotten, "start_window_closed"),
        (closed_term, "term_closed"),
    ):
        resp = await client.do(quispe, "POST", path(sid, "/start"))
        assert resp.status_code == 409 and error_code(resp) == code, resp.text

    header = (await client.do(quispe, "GET", path(forgotten))).json()["header"]
    assert header["missed"] is True and header["can_start"] is False
    assert header["plan"] is None and header["experience"] is None
    # A class still inside its 30 minutes of grace can be started late.
    late = await sessions.new(-60, -20)
    assert (await client.do(quispe, "POST", path(late, "/start"))).status_code == 200


async def test_nothing_is_recorded_before_the_class_starts(
    client: Client, quispe: str, sessions: Sessions
):
    waiting = await sessions.new(5, 50)
    forgotten = await sessions.new(-80, -31)
    student = FX.students[0]

    for sid, code in ((waiting, "session_not_started"), (forgotten, "session_missed")):
        for method, suffix, body in (
            ("PUT", f"/attendance/{student}", {"status": "present"}),
            ("POST", "/attendance/mark-all-present", None),
            ("PUT", "/plan-progress", {"note": "Nada"}),
        ):
            resp = await client.do(quispe, method, path(sid, suffix), body)
            assert resp.status_code == 409 and error_code(resp) == code, (suffix, resp.text)
        resp = await client.do(
            quispe, "POST", path(sid, f"/students/{student}/voice-notes"), {"duration_ms": 1000}
        )
        assert resp.status_code == 409 and error_code(resp) == code, resp.text


async def test_ending_needs_every_student_marked(client: Client, quispe: str, sessions: Sessions):
    sid = await sessions.new(-40, 5)
    assert (await client.do(quispe, "POST", path(sid, "/start"))).status_code == 200
    resp = await client.do(
        quispe, "PUT", path(sid, f"/attendance/{FX.students[0]}"), {"status": "late"}
    )
    assert resp.status_code == 200

    resp = await client.do(quispe, "POST", path(sid, "/end"), {})
    assert resp.status_code == 409 and error_code(resp) == "attendance_incomplete"
    assert "faltan 4 de 5" in resp.json()["error"]["message"]

    await mark_all(client, quispe, sid)
    resp = await client.do(
        quispe, "POST", path(sid, "/end"), {"note": "  Repasamos  ", "topic": "Repaso de conteo"}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "completed" and body["end_source"] == "teacher"
    assert body["end_note"] == "Repasamos" and body["attendance_pending"] is False
    row = await sessions.row(sid)
    assert row["ended_by_id"] == FX.teacher_quispe and row["topic"] == "Repaso de conteo"
    assert row["attendance_taken_at"] is not None
    # Ending twice is refused; without a planned session there is nothing to mark.
    resp = await client.do(quispe, "POST", path(sid, "/end"), {})
    assert resp.status_code == 409 and error_code(resp) == "session_not_in_progress"
    resp = await client.do(quispe, "PUT", path(sid, "/plan-progress"), {"plan_done": True})
    assert resp.status_code == 422 and error_code(resp) == "no_planned_session"


async def test_a_completed_class_is_resumed_inside_its_window(
    client: Client, quispe: str, sessions: Sessions
):
    sid = await sessions.new(-40, 5)
    first = (await client.do(quispe, "POST", path(sid, "/start"))).json()
    await mark_all(client, quispe, sid)
    assert (await client.do(quispe, "POST", path(sid, "/end"), {})).status_code == 200

    resumed = await client.do(quispe, "POST", path(sid, "/start"))

    assert resumed.status_code == 200, resumed.text
    body = resumed.json()
    assert body["status"] == "in_progress" and body["actual_end_at"] is None
    assert body["end_source"] is None and body["actual_start_at"] == first["actual_start_at"]
    # Past the window a finished class stays finished.
    done = await sessions.new(-90, -35, status="completed")
    resp = await client.do(quispe, "POST", path(done, "/start"))
    assert resp.status_code == 409 and error_code(resp) == "start_window_closed"


async def test_the_automatic_close_ends_overdue_classes_with_or_without_attendance(
    client: Client, quispe: str, sessions: Sessions, databases: Databases
):
    overdue = await sessions.new(-90, -31, status="in_progress")
    still_open = await sessions.new(-40, -10, status="in_progress")

    engine = create_async_engine(sa_url(databases.app_url))
    try:
        async with engine.begin() as conn:
            await session_autoclose(conn)
    finally:
        await engine.dispose()

    closed = await sessions.row(overdue)
    assert closed["status"] == "completed" and closed["end_source"] == "auto"
    assert closed["actual_end_at"] == closed["scheduled_end_at"]
    assert closed["ended_by_id"] is None
    assert (await sessions.row(still_open))["status"] == "in_progress"

    header = (await client.do(quispe, "GET", path(overdue))).json()["header"]
    assert header["attendance_pending"] is True
    # The missing attendance is completed afterwards, while the term is open.
    await mark_all(client, quispe, overdue)
    assert (await sessions.row(overdue))["attendance_taken_at"] is not None


async def test_the_dashboard_keeps_a_class_in_progress_past_its_end(
    client: Client, quispe: str, sessions: Sessions
):
    running = await sessions.new(-60, -5, status="in_progress")
    forgotten = await sessions.new(-200, -150, day=f"{TODAY} - 1")

    resp = await client.do(quispe, "GET", f"/api/v1/classes/{FX.class_mat_5b}/dashboard")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["next_session"]["session_id"] == str(running)
    past = {p["session_id"]: p for p in body["past"] or []}
    assert str(running) not in past
    assert past[str(forgotten)]["missed"] is True


async def test_a_class_ended_before_its_scheduled_end_is_past(
    client: Client, quispe: str, sessions: Sessions
):
    ended_early = await sessions.new(-20, 25, status="completed")

    resp = await client.do(quispe, "GET", f"/api/v1/classes/{FX.class_mat_5b}/dashboard")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert str(ended_early) in {p["session_id"] for p in body["past"] or []}
    assert str(ended_early) not in {u["session_id"] for u in body["upcoming"] or []}


@pytest_asyncio.fixture
async def planned(admin: Admin) -> AsyncIterator[dict[str, uuid.UUID]]:
    """A class of its own with a planned experience whose session of 2026-07-29 has evidence."""
    class_id, section_id = await create_plan_class(admin)
    ids = {"class": class_id, "exp": uuid.uuid4(), "entry": uuid.uuid4(), "ev": uuid.uuid4()}
    await admin_script(
        admin,
        """
        insert into learning_experiences (id, class_id, academic_year_id, term_id, title,
                                          idea_text, starts_on, ends_on, status)
        values ({{exp}}, {{class}}, {{year}}, {{term}}, 'La tiendita escolar', 'Una tiendita',
                '2026-07-01', '2026-07-31', 'planificada');
        insert into planned_evidences (id, experience_id, name, kind, accepted_at)
        values ({{ev}}, {{exp}}, 'Tabla de precios', 'produccion', now());
        insert into session_outline_entries (id, experience_id, class_date, title, topics,
                                             planned_evidence_id, accepted_at)
        values ({{entry_a}}, {{exp}}, '2026-07-27', 'Lanzamiento', null, null, now()),
               ({{entry}}, {{exp}}, '2026-07-29', 'Precios y vueltos', 'Suma y resta',
                {{ev}}, now());
        update planned_evidences set session_entry_id = {{entry}} where id = {{ev}};
        update class_sessions set status = 'completed', actual_start_at = scheduled_start_at,
               actual_end_at = scheduled_end_at, started_by_id = {{teacher}}
         where class_id = {{class}} and session_date = '2026-07-29';
        """,
        exp=ids["exp"],
        entry=ids["entry"],
        entry_a=uuid.uuid4(),
        ev=ids["ev"],
        year=FX.year_a,
        term=FX.term_ii,
        teacher=FX.teacher_quispe,
        **{"class": class_id},
    )
    yield ids
    await drop_plan_class(admin, class_id, section_id)


async def test_the_plan_of_the_date_is_shown_and_marked(
    client: Client, quispe: str, admin: Admin, planned: dict[str, uuid.UUID]
):
    cur = await admin.execute(
        "select id from class_sessions where class_id = %s and session_date = '2026-07-29'",
        (planned["class"],),
    )
    sid = returned(await cur.fetchone())["id"]

    header = (await client.do(quispe, "GET", path(sid))).json()["header"]
    plan = header["plan"]
    assert plan["title"] == "Precios y vueltos" and plan["topics"] == "Suma y resta"
    assert plan["experience_title"] == "La tiendita escolar"
    assert (plan["position"], plan["total"]) == (2, 2)
    assert plan["evidence"]["name"] == "Tabla de precios"
    assert header["experience"]["id"] == str(planned["exp"])

    # A completed class is corrected while its term is open; a null field stays as it is.
    resp = await client.do(
        quispe, "PUT", path(sid, "/plan-progress"), {"plan_done": True, "evidence_done": False}
    )
    assert resp.status_code == 200, resp.text
    resp = await client.do(quispe, "PUT", path(sid, "/plan-progress"), {"note": "Faltó tiempo"})
    assert resp.json() == {"plan_done": True, "evidence_done": False, "end_note": "Faltó tiempo"}

    dashboard = (
        await client.do(quispe, "GET", f"/api/v1/classes/{planned['class']}/dashboard")
    ).json()
    past = {p["session_id"]: p for p in dashboard["past"] or []}
    assert past[str(sid)]["has_plan"] and past[str(sid)]["plan_has_evidence"]
    assert past[str(sid)]["plan_done"] is True and past[str(sid)]["evidence_done"] is False


@pytest.mark.parametrize("field", ["plan_done", "evidence_done"])
async def test_a_plan_mark_needs_what_it_marks(
    client: Client, quispe: str, admin: Admin, planned: dict[str, uuid.UUID], field: str
):
    cur = await admin.execute(
        "select id from class_sessions where class_id = %s and session_date = '2026-07-27'",
        (planned["class"],),
    )
    sid = returned(await cur.fetchone())["id"]
    await admin.execute(
        "update class_sessions set status = 'completed', actual_start_at = scheduled_start_at,"
        " actual_end_at = scheduled_end_at, started_by_id = %s where id = %s",
        (FX.teacher_quispe, sid),
    )

    resp = await client.do(quispe, "PUT", path(sid, "/plan-progress"), {field: True})

    if field == "plan_done":
        assert resp.status_code == 200, resp.text
    else:
        assert resp.status_code == 422 and error_code(resp) == "no_planned_evidence"


async def test_the_profile_counts_taught_autoclosed_and_forgotten_classes(
    client: Client, quispe: str, sessions: Sessions, admin: Admin
):
    before = (await client.do(quispe, "GET", "/api/v1/profile")).json()["activity"]
    await sessions.new(-200, -150, day=f"{TODAY} - 1")
    auto = await sessions.new(-90, -40, status="completed")
    await admin.execute("update class_sessions set end_source = 'auto' where id = %s", (auto,))

    after = (await client.do(quispe, "GET", "/api/v1/profile")).json()["activity"]

    assert after["clases_dictadas"] == before["clases_dictadas"] + 1
    assert after["clases_cerradas_automaticamente"] == before["clases_cerradas_automaticamente"] + 1
    assert after["clases_olvidadas"] == before["clases_olvidadas"] + 1
