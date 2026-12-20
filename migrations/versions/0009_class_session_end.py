"""Let a teacher end a class: who ended it and how, the plan marked done and a closing note.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-20

Adds to class_sessions:
- ended_by_id and end_source ('teacher' or 'auto'): who ended the class, or that the automatic
  close did, 30 minutes after its scheduled end;
- plan_done, evidence_done and end_note: what the teacher marked of the session planned for the
  date, and what changed;
- class_sessions_completed_has_end: a completed session always has its end time.

Data: sessions left in progress past their start window (the web app used to start a session
just by opening it) are closed as automatic closes; completed sessions without an end time get
their scheduled end. Sessions still in progress inside their window get a session.autoclose job.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_GRACE = "interval '30 minutes'"


def upgrade() -> None:
    op.add_column(
        "class_sessions",
        sa.Column(
            "ended_by_id",
            sa.UUID(),
            nullable=True,
            comment="El docente que tocó «Terminar clase». Null cuando la cerró el cierre automático o cuando la fila es anterior a esta columna.",
        ),
    )
    op.add_column(
        "class_sessions",
        sa.Column(
            "end_source",
            sa.Text(),
            nullable=True,
            comment="Cómo terminó la clase: 'teacher' (el docente la terminó, con la asistencia completa) o 'auto' (el cierre automático, 30 minutos después del fin programado, con o sin asistencia). Null mientras no terminó, y en filas anteriores a esta columna.",
        ),
    )
    op.add_column(
        "class_sessions",
        sa.Column(
            "plan_done",
            sa.Boolean(),
            nullable=True,
            comment="Si el docente marcó como hecha la sesión planificada para esta fecha. Null cuando nunca la marcó o no había sesión planificada.",
        ),
    )
    op.add_column(
        "class_sessions",
        sa.Column(
            "evidence_done",
            sa.Boolean(),
            nullable=True,
            comment="Si el docente marcó como recogida la evidencia planificada para esta sesión. Null cuando nunca la marcó o no había evidencia planificada.",
        ),
    )
    op.add_column(
        "class_sessions",
        sa.Column(
            "end_note",
            sa.Text(),
            nullable=True,
            comment="La nota del docente al terminar: qué cambió respecto del plan. Texto libre, opcional.",
        ),
    )
    op.create_foreign_key(
        "class_sessions_ended_by_fk", "class_sessions", "teachers", ["ended_by_id"], ["id"]
    )
    op.create_table_comment(
        "class_sessions",
        'Una instancia con fecha concreta de una class. Ciclo de vida scheduled -> in_progress -> completed, con cancelled y rescheduled como alternativas terminales. "Iniciar clase" la mueve a in_progress y registra actual_start_at: solo el día de la clase y hasta 30 minutos después del fin programado. Una fila scheduled pasado ese plazo es una clase olvidada (se calcula al leer, no se guarda). "Terminar clase" la mueve a completed con la asistencia completa; el cierre automático lo hace 30 minutos después del fin programado. Una clase terminada se puede reanudar dentro del mismo plazo.',
        existing_comment='Una instancia con fecha concreta de una class. Ciclo de vida scheduled -> in_progress -> completed, con cancelled y rescheduled como alternativas terminales. La tarjeta "HOY · SIN INICIAR" es una fila scheduled para hoy; el botón "Iniciar clase" la mueve a in_progress y registra actual_start_at.',
        schema=None,
    )
    op.alter_column(
        "jobs",
        "kind",
        existing_type=sa.TEXT(),
        comment="Qué handler ejecuta el job. Los tipos vigentes son 'voice_note.transcribe' (transcripción de voz a texto en español para una nota grabada), 'voice_note.embed' (el vector de búsqueda de una nota ya barrida), 'agent.generate' (una generación de los agentes de Mawta) y 'session.autoclose' (cierra las clases en curso 30 minutos después de su fin programado). Texto libre sin CHECK: las filas de tipos retirados fallan como 'unknown job kind' en vez de reescribirse.",
        existing_comment="Qué handler ejecuta el job. Los tipos vigentes son 'voice_note.transcribe' (transcripción de voz a texto en español para una nota grabada), 'voice_note.embed' (el vector de búsqueda de una nota ya barrida) y 'agent.generate' (una generación de los agentes de Mawta). Texto libre sin CHECK: las filas de tipos retirados fallan como 'unknown job kind' en vez de reescribirse.",
        existing_nullable=False,
    )
    # Closed by the automatic close: in progress past the 30 minutes after their scheduled end.
    op.execute(
        f"""
        update class_sessions
           set status = 'completed',
               actual_end_at = greatest(actual_start_at, scheduled_end_at),
               end_source = 'auto'
         where status = 'in_progress'
           and scheduled_end_at + {_GRACE} < now()
        """
    )
    op.execute(
        """
        update class_sessions
           set actual_end_at = greatest(coalesce(actual_start_at, scheduled_end_at),
                                        scheduled_end_at)
         where status = 'completed'
           and actual_end_at is null
        """
    )
    # Still inside their window: the automatic close runs when it ends.
    op.execute(
        f"""
        insert into jobs (kind, queue, priority, payload, status, run_after, unique_key)
        select 'session.autoclose', 'default', 2, jsonb_build_object('session_id', id::text),
               'scheduled', scheduled_end_at + {_GRACE}, 'session.autoclose:' || id::text
          from class_sessions
         where status = 'in_progress'
           and deleted_at is null
        on conflict do nothing
        """
    )
    op.create_check_constraint(
        "class_sessions_completed_has_end",
        "class_sessions",
        "(status <> 'completed'::text) OR (actual_end_at IS NOT NULL)",
    )
    op.create_check_constraint(
        "class_sessions_end_source_check",
        "class_sessions",
        "(end_source IS NULL) OR (end_source = ANY (ARRAY['teacher'::text, 'auto'::text]))",
    )
    op.create_check_constraint(
        "class_sessions_ended_by_consistent",
        "class_sessions",
        "(end_source = 'teacher'::text) <= (ended_by_id IS NOT NULL)",
    )


def downgrade() -> None:
    op.execute("delete from jobs where kind = 'session.autoclose'")
    for name in (
        "class_sessions_ended_by_consistent",
        "class_sessions_end_source_check",
        "class_sessions_completed_has_end",
    ):
        op.drop_constraint(name, "class_sessions", type_="check")
    op.alter_column(
        "jobs",
        "kind",
        existing_type=sa.TEXT(),
        comment="Qué handler ejecuta el job. Los tipos vigentes son 'voice_note.transcribe' (transcripción de voz a texto en español para una nota grabada), 'voice_note.embed' (el vector de búsqueda de una nota ya barrida) y 'agent.generate' (una generación de los agentes de Mawta). Texto libre sin CHECK: las filas de tipos retirados fallan como 'unknown job kind' en vez de reescribirse.",
        existing_comment="Qué handler ejecuta el job. Los tipos vigentes son 'voice_note.transcribe' (transcripción de voz a texto en español para una nota grabada), 'voice_note.embed' (el vector de búsqueda de una nota ya barrida), 'agent.generate' (una generación de los agentes de Mawta) y 'session.autoclose' (cierra las clases en curso 30 minutos después de su fin programado). Texto libre sin CHECK: las filas de tipos retirados fallan como 'unknown job kind' en vez de reescribirse.",
        existing_nullable=False,
    )
    op.create_table_comment(
        "class_sessions",
        'Una instancia con fecha concreta de una class. Ciclo de vida scheduled -> in_progress -> completed, con cancelled y rescheduled como alternativas terminales. La tarjeta "HOY · SIN INICIAR" es una fila scheduled para hoy; el botón "Iniciar clase" la mueve a in_progress y registra actual_start_at.',
        existing_comment='Una instancia con fecha concreta de una class. Ciclo de vida scheduled -> in_progress -> completed, con cancelled y rescheduled como alternativas terminales. "Iniciar clase" la mueve a in_progress y registra actual_start_at: solo el día de la clase y hasta 30 minutos después del fin programado. Una fila scheduled pasado ese plazo es una clase olvidada (se calcula al leer, no se guarda). "Terminar clase" la mueve a completed con la asistencia completa; el cierre automático lo hace 30 minutos después del fin programado. Una clase terminada se puede reanudar dentro del mismo plazo.',
        schema=None,
    )
    op.drop_constraint("class_sessions_ended_by_fk", "class_sessions", type_="foreignkey")
    op.drop_column("class_sessions", "end_note")
    op.drop_column("class_sessions", "evidence_done")
    op.drop_column("class_sessions", "plan_done")
    op.drop_column("class_sessions", "end_source")
    op.drop_column("class_sessions", "ended_by_id")
