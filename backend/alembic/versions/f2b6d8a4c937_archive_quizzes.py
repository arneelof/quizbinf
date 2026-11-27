"""archive quizzes

Revision ID: f2b6d8a4c937
Revises: d4a8e2f61c37
Create Date: 2026-10-26 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f2b6d8a4c937'
down_revision: Union[str, Sequence[str], None] = 'd4a8e2f61c37'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# On this line of the code the migration follows `competition_sessions`. Where
# it was written (statisticalbiotechnology/quizbinf) it follows
# `several_words_per_answer`, which belongs to that repository's own word
# cloud; this one keeps a cloud's words in `answers.value` (`question_kinds`)
# and has no such revision.


def upgrade() -> None:
    """A quiz can be archived. Null for every existing quiz: none is archived
    until the teacher says so."""
    op.add_column(
        "quizzes", sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("quizzes", "archived_at")
