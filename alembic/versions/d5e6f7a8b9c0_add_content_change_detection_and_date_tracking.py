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
    dialect_name = bind.dialect.name

    def table_columns(table_name: str) -> set[str]:
        if not inspector.has_table(table_name):
            return set()
        return {column['name'] for column in inspector.get_columns(table_name)}

    def add_missing_columns(table_name: str, columns: tuple[tuple[str, sa.Column], ...]) -> None:
        existing_columns = table_columns(table_name)
        if not existing_columns:
            return
        for column_name, column in columns:
            if column_name not in existing_columns:
                op.add_column(table_name, column)
                existing_columns.add(column_name)

    def ensure_index(
        table_name: str,
        index_name: str,
        columns: tuple[str, ...],
        *,
        unique: bool = False,
        postgresql_where=None,
        sqlite_where=None,
    ) -> None:
        if not inspector.has_table(table_name):
            return
        indexes = inspector.get_indexes(table_name)
        if any(index.get('name') == index_name for index in indexes):
            return
        if any(
            bool(index.get('unique', False)) == unique
            and tuple(index.get('column_names') or ()) == columns
            for index in indexes
        ):
            return

        kwargs = {'unique': unique}
        if dialect_name == 'postgresql' and postgresql_where is not None:
            kwargs['postgresql_where'] = postgresql_where
        if dialect_name == 'sqlite' and sqlite_where is not None:
            kwargs['sqlite_where'] = sqlite_where
        op.create_index(index_name, table_name, list(columns), **kwargs)
        inspector.clear_cache()

    # 1. Add date and period tracking columns to hbs_tables
    add_missing_columns(
        'hbs_tables',
        (
            ('reporting_period', sa.Column('reporting_period', sa.String(length=100), nullable=True)),
            ('source_published_at', sa.Column('source_published_at', sa.DateTime(timezone=True), nullable=True)),
            ('source_last_updated_at', sa.Column('source_last_updated_at', sa.DateTime(timezone=True), nullable=True)),
            ('source_date_type', sa.Column('source_date_type', sa.String(length=50), nullable=True)),
            ('source_date_confidence', sa.Column('source_date_confidence', sa.Float(), nullable=True)),
            ('source_date_evidence', sa.Column('source_date_evidence', sa.String(length=500), nullable=True)),
            ('first_detected_at', sa.Column('first_detected_at', sa.DateTime(timezone=True), nullable=True)),
            ('last_content_change_detected_at', sa.Column('last_content_change_detected_at', sa.DateTime(timezone=True), nullable=True)),
            ('last_successful_download_at', sa.Column('last_successful_download_at', sa.DateTime(timezone=True), nullable=True)),
        ),
    )

    # 2. Create publication_snapshots if it is missing.
    # Some databases reached this migration before publication_snapshots was included
    # in the model/migration chain. A later migration must not assume it already exists.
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
            sa.Column('discovered_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
            sa.Column('is_current', sa.Boolean(), nullable=False, server_default=sa.text('true')),
            sa.Column('acquisition_method', sa.String(length=50), nullable=True, server_default='STATIC_HTTP'),
            sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
            sa.Column('source_published_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('source_last_updated_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('source_date_type', sa.String(length=50), nullable=True),
            sa.Column('source_date_confidence', sa.Float(), nullable=True),
            sa.Column('source_date_evidence', sa.String(length=500), nullable=True),
            sa.Column('first_detected_at', sa.DateTime(timezone=True), nullable=True),
            sa.Column('last_content_change_at', sa.DateTime(timezone=True), nullable=True),
            sa.ForeignKeyConstraint(['hbs_table_id'], ['hbs_tables.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('id'),
        )
        inspector.clear_cache()

    # 3. Existing databases receive only missing tracking columns.
    add_missing_columns(
        'publication_snapshots',
        (
            ('source_published_at', sa.Column('source_published_at', sa.DateTime(timezone=True), nullable=True)),
            ('source_last_updated_at', sa.Column('source_last_updated_at', sa.DateTime(timezone=True), nullable=True)),
            ('source_date_type', sa.Column('source_date_type', sa.String(length=50), nullable=True)),
            ('source_date_confidence', sa.Column('source_date_confidence', sa.Float(), nullable=True)),
            ('source_date_evidence', sa.Column('source_date_evidence', sa.String(length=500), nullable=True)),
            ('first_detected_at', sa.Column('first_detected_at', sa.DateTime(timezone=True), nullable=True)),
            ('last_content_change_at', sa.Column('last_content_change_at', sa.DateTime(timezone=True), nullable=True)),
        ),
    )

    ensure_index(
        'publication_snapshots',
        'ix_publication_snapshots_hbs_table_id',
        ('hbs_table_id',),
    )
    ensure_index(
        'publication_snapshots',
        'ix_publication_snapshots_period',
        ('publication_period',),
    )
    ensure_index(
        'publication_snapshots',
        'ix_publication_snapshots_sha256',
        ('sha256',),
    )
    ensure_index(
        'publication_snapshots',
        'ix_publication_snapshots_current_unique',
        ('hbs_table_id',),
        unique=True,
        postgresql_where=sa.text('is_current = true'),
        sqlite_where=sa.text('is_current = 1'),
    )

    # 4. Add date and change tracking columns to monitoring_history
    add_missing_columns(
        'monitoring_history',
        (
            ('source_published_at', sa.Column('source_published_at', sa.DateTime(timezone=True), nullable=True)),
            ('source_last_updated_at', sa.Column('source_last_updated_at', sa.DateTime(timezone=True), nullable=True)),
            ('source_date_type', sa.Column('source_date_type', sa.String(length=50), nullable=True)),
            ('source_date_confidence', sa.Column('source_date_confidence', sa.Float(), nullable=True)),
            ('source_date_evidence', sa.Column('source_date_evidence', sa.String(length=500), nullable=True)),
            ('change_type', sa.Column('change_type', sa.String(length=50), nullable=True)),
            ('change_details', sa.Column('change_details', sa.Text(), nullable=True)),
        ),
    )

    # 5. Create publication_artifact_versions table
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
        inspector.clear_cache()
    ensure_index('publication_artifact_versions', 'ix_artifact_versions_hbs_table_id', ('hbs_table_id',))
    ensure_index('publication_artifact_versions', 'ix_artifact_versions_sha256', ('sha256',))
    ensure_index('publication_artifact_versions', 'ix_artifact_versions_detected_at', ('detected_at',))

    # 6. Create workbook_change_records table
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
        inspector.clear_cache()
    ensure_index('workbook_change_records', 'ix_workbook_changes_hbs_table_id', ('hbs_table_id',))
    ensure_index('workbook_change_records', 'ix_workbook_changes_change_type', ('change_type',))
    ensure_index('workbook_change_records', 'ix_workbook_changes_detected_at', ('detected_at',))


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
