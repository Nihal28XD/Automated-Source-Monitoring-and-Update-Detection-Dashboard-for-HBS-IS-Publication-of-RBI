"""simplify_hbs_tables_and_single_current_hash

Revision ID: e6f7a8b9c0d1
Revises: d5e6f7a8b9c0
Create Date: 2026-11-13 17:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.sql import text


# revision identifiers, used by Alembic.
revision: str = 'e6f7a8b9c0d1'
down_revision: Union[str, None] = 'd5e6f7a8b9c0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Add simplified columns to hbs_tables
    op.add_column('hbs_tables', sa.Column('organization', sa.String(length=255), nullable=True))
    op.add_column('hbs_tables', sa.Column('website_url', sa.String(length=2048), nullable=True))
    op.add_column('hbs_tables', sa.Column('publication_title', sa.String(length=500), nullable=True))
    op.add_column('hbs_tables', sa.Column('current_hash', sa.String(length=64), nullable=True))
    op.add_column('hbs_tables', sa.Column('last_data_change_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('hbs_tables', sa.Column('last_check_status', sa.String(length=50), nullable=True, server_default='NO_NEW_DATA'))

    # 2. Backfill existing values from sources, publication_snapshots, and monitoring_state
    conn = op.get_bind()
    conn.execute(text("""
        UPDATE hbs_tables
        SET organization = COALESCE(
                (SELECT organization FROM sources WHERE sources.id = hbs_tables.source_id),
                'Reserve Bank of India'
            ),
            website_url = COALESCE(
                hbs_tables.monitoring_endpoint_url,
                (SELECT source_url FROM sources WHERE sources.id = hbs_tables.source_id),
                ''
            ),
            publication_title = COALESCE(
                hbs_tables.publication_target,
                hbs_tables.publication_name,
                (SELECT publication_name FROM sources WHERE sources.id = hbs_tables.source_id),
                hbs_tables.table_name
            ),
            current_hash = COALESCE(
                (SELECT sha256 FROM publication_snapshots 
                 WHERE publication_snapshots.hbs_table_id = hbs_tables.id 
                   AND publication_snapshots.is_current = true 
                   AND length(publication_snapshots.sha256) = 64 
                 LIMIT 1),
                (SELECT current_sha256 FROM monitoring_state 
                 WHERE monitoring_state.table_id = hbs_tables.id 
                   AND length(monitoring_state.current_sha256) = 64 
                 LIMIT 1)
            ),
            last_data_change_at = COALESCE(
                (SELECT discovered_at FROM publication_snapshots 
                 WHERE publication_snapshots.hbs_table_id = hbs_tables.id 
                   AND publication_snapshots.is_current = true 
                 LIMIT 1),
                hbs_tables.last_content_change_detected_at,
                hbs_tables.updated_at
            ),
            last_check_status = COALESCE(
                (SELECT status FROM monitoring_history 
                 WHERE monitoring_history.hbs_table_id = hbs_tables.id 
                 ORDER BY id DESC LIMIT 1),
                'NO_NEW_DATA'
            )
    """))

    # 3. Ensure non-null constraints on configuration fields after safe backfill
    conn.execute(text("UPDATE hbs_tables SET organization = 'Reserve Bank of India' WHERE organization IS NULL OR organization = ''"))
    conn.execute(text("UPDATE hbs_tables SET website_url = '' WHERE website_url IS NULL"))
    conn.execute(text("UPDATE hbs_tables SET publication_title = table_name WHERE publication_title IS NULL OR publication_title = ''"))

    op.alter_column('hbs_tables', 'organization', nullable=False)
    op.alter_column('hbs_tables', 'website_url', nullable=False)
    op.alter_column('hbs_tables', 'publication_title', nullable=False)


def downgrade() -> None:
    op.drop_column('hbs_tables', 'last_check_status')
    op.drop_column('hbs_tables', 'last_data_change_at')
    op.drop_column('hbs_tables', 'current_hash')
    op.drop_column('hbs_tables', 'publication_title')
    op.drop_column('hbs_tables', 'website_url')
    op.drop_column('hbs_tables', 'organization')
