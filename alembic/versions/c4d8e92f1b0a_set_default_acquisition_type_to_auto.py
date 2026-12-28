"""set_default_acquisition_type_to_auto

Revision ID: c4d8e92f1b0a
Revises: 1eb0d9315a5c
Create Date: 2026-10-26 11:48:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c4d8e92f1b0a'
down_revision: Union[str, None] = '1eb0d9315a5c'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Update existing hbs_tables to AUTO acquisition type override
    op.execute("UPDATE hbs_tables SET publication_type = 'AUTO', access_method = 'AUTO'")
    # 2. Update existing sources to AUTO
    op.execute("UPDATE sources SET publication_type = 'AUTO', access_method = 'AUTO'")
    # 3. Ensure server default is AUTO for hbs_tables
    op.alter_column('hbs_tables', 'publication_type', server_default='AUTO')
    op.alter_column('hbs_tables', 'access_method', server_default='AUTO')
    # 4. Ensure server default is AUTO for sources
    op.alter_column('sources', 'publication_type', server_default='AUTO')
    op.alter_column('sources', 'access_method', server_default='AUTO')


def downgrade() -> None:
    op.alter_column('hbs_tables', 'publication_type', server_default=None)
    op.alter_column('sources', 'publication_type', server_default='HTML')
