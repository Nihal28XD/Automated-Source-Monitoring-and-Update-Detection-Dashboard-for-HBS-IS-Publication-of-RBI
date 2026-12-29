"""add_content_change_detection_and_date_tracking

Revision ID: d5e6f7a8b9c0
Revises: c4d8e92f1b0a
Create Date: 2026-11-11 17:35:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd5e6f7a8b9c0'
down_revision: Union[str, None] = 'c4d8e92f1b0a'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    # 1. Add date and period tracking columns to hbs_tables
    hbs_columns = [
        ('reporting_period', sa.Column('reporting_period', sa.String(length=100), nullable=True)),
        ('source_published_at', sa.Column('source_published_at', sa.DateTime(timezone=True), nullable=True)),
        ('source_last_updated_at', sa.Column('source_last_updated_at', sa.DateTime(timezone=True), nullable=True)),
        ('source_date_type', sa.Column('source_date_type', sa.String(length=50), nullable=True)),
        ('source_date_confidence', sa.Column('source_date_confidence', sa.Float(), nullable=True)),
        ('source_date_evidence', sa.Column('source_date_evidence', sa.String(length=500), nullable=True)),
        ('first_detected_at', sa.Column('first_detected_at', sa.DateTime(timezone=True), nullable=True)),
        ('last_content_change_detected_at', sa.Column('last_content_change_detected_at', sa.DateTime(timezone=True), nullable=True)),
        ('last_successful_download_at', sa.Column('last_successful_download_at', sa.DateTime(timezone=True), nullable=True)),
    ]
    existing_hbs_columns = {column['name'] for column in inspector.get_columns('hbs_tables')}
    for name, column in hbs_columns:
        if name not in existing_hbs_columns:
            op.add_column('hbs_tables', column)

    # 2. Add date and change tracking columns to publication_snapshots
    snapshot_columns = [
        ('source_published_at', sa.Column('source_published_at', sa.DateTime(timezone=True), nullable=True)),
        ('source_last_updated_at', sa.Column('source_last_updated_at', sa.DateTime(timezone=True), nullable=True)),
        ('source_date_type', sa.Column('source_date_type', sa.String(length=50), nullable=True)),
        ('source_date_confidence', sa.Column('source_date_confidence', sa.Float(), nullable=True)),
        ('source_date_evidence', sa.Column('source_date_evidence', sa.String(length=500), nullable=True)),
        ('first_detected_at', sa.Column('first_detected_at', sa.DateTime(timezone=True), nullable=True)),
        ('last_content_change_at', sa.Column('last_content_change_at', sa.DateTime(timezone=True), nullable=True)),
    ]

    if not inspector.has_table('publication_snapshots'):
        op.create_table(
            'publication_snapshots',
            sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
            sa.Column('hbs_table_id', sa.Integer(), nullable=False),
            sa.Column('publication_label', sa.String(length=255), nullable=True),
            sa.Column('publication_period', sa.String(length=50), nullable=False),
            sa.Column('publication_month', sa.Integer(), nullable=True),
            sa.Column('publication_year', sa.Integer(), nullable=True),
            sa.Column('uploaded_date', sa.String(length=100), nullable=True),
            sa.Column('document_url', sa.String(length=2048), nullable=True),
            sa.Column('document_type', sa.String(length=50), nullable=False, server_default='PDF'),
            sa.Column('file_size', sa.Integer(), nullable=True),
            sa.Column('sha256', sa.String(length=64), nullable=False),
            sa.Column('content_hash', sa.String(length=64), nullable=True),
            sa.Column('discovered_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('is_current', sa.Boolean(), nullable=False, server_default=sa.text('true')),
            sa.Column('acquisition_method', sa.String(length=50), nullable=True, server_default='STATIC_HTTP'),
            sa.Column('source_published_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('source_last_updated_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('source_date_type', sa.String(length=50), nullable=True),
            sa.Column('source_date_confidence', sa.Float(), nullable=True),
            sa.Column('source_date_evidence', sa.String(length=500), nullable=True),
            sa.Column('first_detected_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('last_content_change_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(['hbs_table_id'], ['hbs_tables.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('id'),
        )
        op.create_index('ix_publication_snapshots_hbs_table_id', 'publication_snapshots', ['hbs_table_id'], unique=False)
        op.create_index('ix_publication_snapshots_period', 'publication_snapshots', ['publication_period'], unique=False)
        op.create_index('ix_publication_snapshots_sha256', 'publication_snapshots', ['sha256'], unique=False)
        op.create_index(
            'ix_publication_snapshots_current_unique',
            'publication_snapshots',
            ['hbs_table_id'],
            unique=True,
            postgresql_where=sa.text('is_current = true'),
            sqlite_where=sa.text('is_current = 1'),
        )
    else:
        existing_snapshot_columns = {
            column['name'] for column in inspector.get_columns('publication_snapshots')
        }
        for name, column in snapshot_columns:
            if name not in existing_snapshot_columns:
                op.add_column('publication_snapshots', column)

    # 3. Add date and change tracking columns to monitoring_history
    monitoring_columns = [
        ('source_published_at', sa.Column('source_published_at', sa.DateTime(timezone=True), nullable=True)),
        ('source_last_updated_at', sa.Column('source_last_updated_at', sa.DateTime(timezone=True), nullable=True)),
        ('source_date_type', sa.Column('source_date_type', sa.String(length=50), nullable=True)),
        ('source_date_confidence', sa.Column('source_date_confidence', sa.Float(), nullable=True)),
        ('source_date_evidence', sa.Column('source_date_evidence', sa.String(length=500), nullable=True)),
        ('change_type', sa.Column('change_type', sa.String(length=50), nullable=True)),
        ('change_details', sa.Column('change_details', sa.Text(), nullable=True)),
    ]
    existing_monitoring_columns = {
        column['name'] for column in inspector.get_columns('monitoring_history')
    }
    for name, column in monitoring_columns:
        if name not in existing_monitoring_columns:
            op.add_column('monitoring_history', column)

    # 4. Create publication_artifact_versions table
    if not inspector.has_table('publication_artifact_versions'):
        op.create_table(
            'publication_artifact_versions',
            sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
            sa.Column('hbs_table_id', sa.Integer(), nullable=False),
            sa.Column('version_number', sa.Integer(), nullable=False, server_default='1'),
            sa.Column('sha256', sa.String(length=64), nullable=False),
            sa.Column('file_size', sa.Integer(), nullable=True),
            sa.Column('document_url', sa.String(length=2048), nullable=True),
            sa.Column('content_type', sa.String(length=100), nullable=True),
            sa.Column('storage_path', sa.String(length=500), nullable=True),
            sa.Column('reporting_period', sa.String(length=100), nullable=True),
            sa.Column('source_published_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('source_last_updated_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('detected_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('change_summary', sa.Text(), nullable=True),
            sa.Column('change_type', sa.String(length=50), nullable=True),
            sa.Column('is_current', sa.Boolean(), nullable=False, server_default=sa.text('true')),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(['hbs_table_id'], ['hbs_tables.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('id'),
        )
        op.create_index('ix_artifact_versions_hbs_table_id', 'publication_artifact_versions', ['hbs_table_id'], unique=False)
        op.create_index('ix_artifact_versions_sha256', 'publication_artifact_versions', ['sha256'], unique=False)
        op.create_index('ix_artifact_versions_detected_at', 'publication_artifact_versions', ['detected_at'], unique=False)

    # 5. Create workbook_change_records table
    if not inspector.has_table('workbook_change_records'):
        op.create_table(
            'workbook_change_records',
            sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
            sa.Column('hbs_table_id', sa.Integer(), nullable=False),
            sa.Column('from_artifact_id', sa.Integer(), nullable=True),
            sa.Column('to_artifact_id', sa.Integer(), nullable=False),
            sa.Column('change_type', sa.String(length=50), nullable=False),
            sa.Column('worksheet_name', sa.String(length=255), nullable=True),
            sa.Column('cell_reference', sa.String(length=20), nullable=True),
            sa.Column('row_context', sa.String(length=255), nullable=True),
            sa.Column('column_context', sa.String(length=255), nullable=True),
            sa.Column('old_value', sa.Text(), nullable=True),
            sa.Column('new_value', sa.Text(), nullable=True),
            sa.Column('summary', sa.Text(), nullable=True),
            sa.Column('detected_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(['hbs_table_id'], ['hbs_tables.id'], ondelete='CASCADE'),
            sa.ForeignKeyConstraint(['from_artifact_id'], ['publication_artifact_versions.id'], ondelete='SET NULL'),
            sa.ForeignKeyConstraint(['to_artifact_id'], ['publication_artifact_versions.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('id'),
        )
        op.create_index('ix_workbook_changes_hbs_table_id', 'workbook_change_records', ['hbs_table_id'], unique=False)
        op.create_index('ix_workbook_changes_change_type', 'workbook_change_records', ['change_type'], unique=False)
        op.create_index('ix_workbook_changes_detected_at', 'workbook_change_records', ['detected_at'], unique=False)


def downgrade() -> None:
    op.drop_index('ix_workbook_changes_detected_at', table_name='workbook_change_records')
    op.drop_index('ix_workbook_changes_change_type', table_name='workbook_change_records')
    op.drop_index('ix_workbook_changes_hbs_table_id', table_name='workbook_change_records')
    op.drop_table('workbook_change_records')

    op.drop_index('ix_artifact_versions_detected_at', table_name='publication_artifact_versions')
    op.drop_index('ix_artifact_versions_sha256', table_name='publication_artifact_versions')
    op.drop_index('ix_artifact_versions_hbs_table_id', table_name='publication_artifact_versions')
    op.drop_table('publication_artifact_versions')

    op.drop_column('monitoring_history', 'change_details')
    op.drop_column('monitoring_history', 'change_type')
    op.drop_column('monitoring_history', 'source_date_evidence')
    op.drop_column('monitoring_history', 'source_date_confidence')
    op.drop_column('monitoring_history', 'source_date_type')
    op.drop_column('monitoring_history', 'source_last_updated_at')
    op.drop_column('monitoring_history', 'source_published_at')

    op.drop_column('publication_snapshots', 'last_content_change_at')
    op.drop_column('publication_snapshots', 'first_detected_at')
    op.drop_column('publication_snapshots', 'source_date_evidence')
    op.drop_column('publication_snapshots', 'source_date_confidence')
    op.drop_column('publication_snapshots', 'source_date_type')
    op.drop_column('publication_snapshots', 'source_last_updated_at')
    op.drop_column('publication_snapshots', 'source_published_at')

    op.drop_column('hbs_tables', 'last_successful_download_at')
    op.drop_column('hbs_tables', 'last_content_change_detected_at')
    op.drop_column('hbs_tables', 'first_detected_at')
    op.drop_column('hbs_tables', 'source_date_evidence')
    op.drop_column('hbs_tables', 'source_date_confidence')
    op.drop_column('hbs_tables', 'source_date_type')
    op.drop_column('hbs_tables', 'source_last_updated_at')
    op.drop_column('hbs_tables', 'source_published_at')
    op.drop_column('hbs_tables', 'reporting_period')
