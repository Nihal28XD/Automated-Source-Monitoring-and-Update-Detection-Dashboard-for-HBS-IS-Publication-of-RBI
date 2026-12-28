"""add_is_hidden_to_hbs_tables

Revision ID: 1eb0d9315a5c
Revises: 9c1d3cdb7960
Create Date: 2026-09-30 11:39:49.834968

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '1eb0d9315a5c'
down_revision: Union[str, None] = '9c1d3cdb7960'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'hbs_tables',
        sa.Column('is_hidden', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    )
    op.create_index(op.f('ix_hbs_tables_is_hidden'), 'hbs_tables', ['is_hidden'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_hbs_tables_is_hidden'), table_name='hbs_tables')
    op.drop_column('hbs_tables', 'is_hidden')

