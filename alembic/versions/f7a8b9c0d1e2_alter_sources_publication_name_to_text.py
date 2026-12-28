"""alter_sources_publication_name_to_text

Revision ID: f7a8b9c0d1e2
Revises: e6f7a8b9c0d1
Create Date: 2026-12-21 16:05:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f7a8b9c0d1e2'
down_revision: Union[str, None] = 'e6f7a8b9c0d1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == 'postgresql':
        col_type = bind.execute(
            sa.text(
                "SELECT data_type FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'sources' AND column_name = 'publication_name'"
            )
        ).scalar()
        if col_type and col_type.lower() != 'text':
            op.alter_column(
                'sources',
                'publication_name',
                existing_type=sa.String(length=255),
                type_=sa.Text(),
                existing_nullable=False,
            )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == 'postgresql':
        op.alter_column(
            'sources',
            'publication_name',
            existing_type=sa.Text(),
            type_=sa.String(length=255),
            existing_nullable=False,
        )
