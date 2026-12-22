"""session.autoclose: close the classes left in progress, 30 minutes after their scheduled end.

/start queues one per session, scheduled for its start deadline. Whichever runs closes every
session overdue at that moment, so a session whose own job is missing is closed by the next one;
a session the teacher already ended, or resumed and ended again, is simply not in progress.
"""

from sqlalchemy.ext.asyncio import AsyncConnection

import applog
from repo import events as events_repo
from repo import session_lifecycle


async def session_autoclose(conn: AsyncConnection) -> None:
    closed = await session_lifecycle.close_overdue(conn)
    if not closed:
        applog.report_outcome(applog.OUTCOME_SKIPPED, "no_session_overdue")
        return
    for s in closed:
        await events_repo.log_event(
            conn,
            "session.autoclosed",
            "class_session",
            s["id"],
            class_id=s["class_id"],
            session_id=s["id"],
        )
