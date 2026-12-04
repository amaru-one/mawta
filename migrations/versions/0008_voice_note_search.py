# pyright: reportAttributeAccessIssue=false
# (alembic_utils adds op.create_entity / op.drop_entity at runtime, so pyright cannot see them.)
"""Add semantic search over voice notes: pgvector, voice_note_embeddings and two chat_api views.

Revision ID: 0008
Revises: 0007
Create Date: 2026-11-28

Enables the vector extension and adds:
- voice_note_embeddings: one vector per voice note, computed from transcript_redacted, valid while
  its text_hash matches md5(transcript_redacted);
- a Spanish full-text GIN index over voice_notes.transcript (live notes only);
- chat_api.voice_note_passages: searchable notes (not deleted, transcribed, not discarded), with
  the original transcript and, when current, their vector;
- chat_api.voice_note_mentions: the classmates the name sweep recognised in each live note.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from alembic_utils.pg_view import PGView
from pgvector.sqlalchemy import Vector

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

chat_api_voice_note_passages = PGView(
    schema="chat_api",
    signature="voice_note_passages",
    definition=r"""SELECT vn.id AS voice_note_id,
    te.id AS teacher_id,
    te.display_name AS teacher,
    st.id AS student_id,
    concat_ws(' '::text, COALESCE(st.preferred_name, st.given_name), st.paternal_surname, st.maternal_surname) AS full_name,
    cl.id AS class_id,
    ay.year AS academic_year,
    ay.status AS academic_year_status,
    t.id AS term_id,
    t.sequence AS term_sequence,
    t.name AS term_name,
    t.short_name AS term_short_name,
    g.label AS grade,
    g.long_label AS grade_long,
    g.ordinal AS grade_ordinal,
    g.stage,
    s.id AS section_id,
    s.label AS section,
    s.name AS section_name,
    su.code AS subject_code,
    su.name AS subject_name,
    vn.recorded_at,
    vn.attribution_status,
    vn.transcript,
    e.model AS embedding_model,
    e.embedding
   FROM voice_notes vn
     JOIN teachers te ON te.id = vn.teacher_id
     JOIN students st ON st.id = vn.student_id
     JOIN classes cl ON cl.id = vn.class_id
     JOIN sections s ON s.id = cl.section_id
     JOIN grade_levels g ON g.id = s.grade_level_id
     JOIN courses co ON co.id = cl.course_id
     JOIN subjects su ON su.id = co.subject_id
     JOIN class_sessions cs ON cs.id = vn.session_id
     JOIN academic_years ay ON ay.id = cs.academic_year_id
     LEFT JOIN terms t ON t.id = cs.term_id AND t.deleted_at IS NULL
     LEFT JOIN voice_note_embeddings e ON e.voice_note_id = vn.id AND e.text_hash = md5(vn.transcript_redacted)
  WHERE vn.deleted_at IS NULL AND vn.transcription_status = 'completed'::text AND vn.transcript IS NOT NULL AND (vn.attribution_status = ANY (ARRAY['ok'::text, 'confirmed'::text, 'reassigned'::text, 'pending'::text])) AND te.deleted_at IS NULL AND st.deleted_at IS NULL AND cl.deleted_at IS NULL AND s.deleted_at IS NULL AND g.deleted_at IS NULL AND co.deleted_at IS NULL AND su.deleted_at IS NULL AND cs.deleted_at IS NULL AND ay.deleted_at IS NULL""",
)

chat_api_voice_note_mentions = PGView(
    schema="chat_api",
    signature="voice_note_mentions",
    definition=r"""SELECT DISTINCT r.voice_note_id,
    r.matched_student_id AS mentioned_student_id
   FROM voice_note_redactions r
     JOIN voice_notes vn ON vn.id = r.voice_note_id
  WHERE r.superseded_at IS NULL AND r.refers_to = 'classmate'::text AND r.matched_student_id IS NOT NULL AND r.student_id = vn.student_id AND vn.deleted_at IS NULL""",
)

SOURCE_TABLES = "voice_note_embeddings, voice_note_redactions"
JOB_KIND_COMMENT_OLD = "Qué handler ejecuta el job. Los tipos vigentes son 'voice_note.transcribe' (transcripción de voz a texto en español para una nota grabada) y 'agent.generate' (una generación de los agentes de Mawta). Texto libre sin CHECK: las filas de tipos retirados fallan como 'unknown job kind' en vez de reescribirse."
JOB_KIND_COMMENT_NEW = "Qué handler ejecuta el job. Los tipos vigentes son 'voice_note.transcribe' (transcripción de voz a texto en español para una nota grabada), 'voice_note.embed' (el vector de búsqueda de una nota ya barrida) y 'agent.generate' (una generación de los agentes de Mawta). Texto libre sin CHECK: las filas de tipos retirados fallan como 'unknown job kind' en vez de reescribirse."
TABLE_COMMENT = (
    "DATOS PERSONALES DE MENORES (derivado). El vector de búsqueda semántica de una nota de voz, "
    "calculado sobre transcript_redacted (los nombres ya reemplazados), para que el chat de "
    "dirección encuentre notas por significado. Solo sirve para buscar: nunca se muestra. Una fila "
    "vale mientras text_hash coincida con md5(voice_notes.transcript_redacted); si la nota se "
    "reasigna o se vuelve a barrer, la vista chat_api.voice_note_passages deja de usarla hasta que "
    "se recalcula."
)


def upgrade() -> None:
    op.execute("create extension if not exists vector")
    op.create_table(
        "voice_note_embeddings",
        sa.Column("voice_note_id", sa.UUID(), nullable=False),
        sa.Column(
            "model",
            sa.Text(),
            nullable=False,
            comment='El modelo que calculó el vector, como "provider:model". La búsqueda solo compara vectores del modelo configurado en EMBEDDING_MODEL.',
        ),
        sa.Column(
            "text_hash",
            sa.Text(),
            nullable=False,
            comment="md5 del transcript_redacted que se convirtió en vector.",
        ),
        sa.Column(
            "embedding",
            Vector(),
            nullable=False,
            comment="El vector. Sin dimensión fija, para que cambiar de modelo no exija una migración (con un colegio por base, la búsqueda exacta sin índice basta).",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["voice_note_id"],
            ["voice_notes.id"],
            name="voice_note_embeddings_voice_note_fk",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("voice_note_id", name="voice_note_embeddings_pkey"),
        comment=TABLE_COMMENT,
    )
    op.create_index(
        "voice_notes_transcript_fts_idx",
        "voice_notes",
        [sa.text("to_tsvector('spanish'::regconfig, transcript)")],
        unique=False,
        postgresql_using="gin",
        postgresql_where=sa.text("(deleted_at IS NULL)"),
    )
    op.alter_column(
        "jobs",
        "kind",
        existing_type=sa.Text(),
        comment=JOB_KIND_COMMENT_NEW,
        existing_comment=JOB_KIND_COMMENT_OLD,
        existing_nullable=False,
    )
    op.execute(f"grant select on {SOURCE_TABLES} to mawta_chat_api")
    for view in (chat_api_voice_note_passages, chat_api_voice_note_mentions):
        op.create_entity(view)
    for name in ("voice_note_passages", "voice_note_mentions"):
        op.execute(f"alter view chat_api.{name} owner to mawta_chat_api")
        op.execute(f"grant select on chat_api.{name} to mawta_chat")
    op.execute(
        "comment on view chat_api.voice_note_passages is 'DATOS PERSONALES DE MENORES (conductual). Notas de voz que el chat puede buscar: vigentes, transcritas y no descartadas, con la transcripción original y, si está al día, su vector.'"
    )
    op.execute(
        "comment on view chat_api.voice_note_mentions is 'DATOS PERSONALES DE MENORES. Compañeros de sección que el barrido de nombres reconoció en cada nota de voz vigente.'"
    )


def downgrade() -> None:
    for view in (chat_api_voice_note_mentions, chat_api_voice_note_passages):
        op.drop_entity(view)
    op.execute(f"revoke select on {SOURCE_TABLES} from mawta_chat_api")
    op.alter_column(
        "jobs",
        "kind",
        existing_type=sa.Text(),
        comment=JOB_KIND_COMMENT_OLD,
        existing_comment=JOB_KIND_COMMENT_NEW,
        existing_nullable=False,
    )
    op.drop_index(
        "voice_notes_transcript_fts_idx",
        table_name="voice_notes",
        postgresql_using="gin",
        postgresql_where=sa.text("(deleted_at IS NULL)"),
    )
    op.drop_table("voice_note_embeddings")
    op.execute("drop extension if exists vector")
