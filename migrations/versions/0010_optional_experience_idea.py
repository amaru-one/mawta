"""Make the legacy experience idea optional.

Revision ID: 0010
Revises: 0009
Create Date: 2027-01-02

New experience proposals use selected competencies and CNEB cycle standards. Keep historical
teacher ideas and contexts, while allowing standards-based drafts to store no idea as SQL NULL.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_TABLE_COMMENT = (
    "Una experiencia de aprendizaje: la unidad con la que un docente planifica un periodo para una class. "
    "Nace de la idea del docente (idea_text), se concreta en una situación (situation_text) y trabaja una o más "
    "competencias del área de la class (experience_competencies). Vive dentro de un term y sus fechas no pueden "
    "solaparse con las de otra experiencia de la misma class."
)
_NEW_TABLE_COMMENT = (
    "Una experiencia de aprendizaje: la unidad con la que un docente planifica un periodo para una class. "
    "Trabaja una o más competencias del área de la class (experience_competencies) y se concreta en una situación "
    "(situation_text). idea_text y context_text conservan orientaciones históricas opcionales; las propuestas nuevas "
    "parten de competencias y estándares. Vive dentro de un term y sus fechas no pueden solaparse con las de otra "
    "experiencia de la misma class."
)
_OLD_IDEA_COMMENT = (
    'La idea original del docente, tal como la escribió en "Tengo una idea". Es la semilla de la experiencia y no '
    "se reescribe: la propuesta de Mawta se acepta o se edita aparte."
)
_NEW_IDEA_COMMENT = (
    "Orientación opcional de una experiencia. Los valores históricos se conservan; las propuestas nuevas basadas "
    "en competencias y estándares no requieren ni usan este campo."
)


def upgrade() -> None:
    op.alter_column(
        "learning_experiences",
        "idea_text",
        existing_type=sa.TEXT(),
        nullable=True,
        existing_comment=_OLD_IDEA_COMMENT,
        comment=_NEW_IDEA_COMMENT,
    )
    op.execute(f"COMMENT ON TABLE learning_experiences IS '{_NEW_TABLE_COMMENT}'")


def downgrade() -> None:
    # Older schemas require a value. Preserve any newly created NULL drafts as the former blank
    # representation before restoring NOT NULL; non-empty historical ideas remain unchanged.
    op.execute("UPDATE learning_experiences SET idea_text = '' WHERE idea_text IS NULL")
    op.alter_column(
        "learning_experiences",
        "idea_text",
        existing_type=sa.TEXT(),
        nullable=False,
        existing_comment=_NEW_IDEA_COMMENT,
        comment=_OLD_IDEA_COMMENT,
    )
    op.execute(f"COMMENT ON TABLE learning_experiences IS '{_OLD_TABLE_COMMENT}'")
