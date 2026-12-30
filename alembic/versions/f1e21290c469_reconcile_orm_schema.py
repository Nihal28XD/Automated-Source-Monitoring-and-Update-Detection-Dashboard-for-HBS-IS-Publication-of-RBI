"""reconcile_orm_schema

Forward-only migration reconciling the PostgreSQL schema produced by the six
existing Alembic revisions (through f7a8b9c0d1e2) with the current SQLAlchemy
ORM models in database/models.py.

Safety guarantees:
- Preserves all existing rows and user-configured values (publication_type,
  access_method, source URLs, acquisition settings, current hashes, snapshots,
  and baselines).
- Never executes destructive UPDATE/DELETE statements against user data.
- Never rewrites or attempts to reconstruct values previously altered by
  historical revision c4d8e92f1b0a.
- Handles both fresh Alembic-only databases and databases that already contain
  tables/columns added outside Alembic.
- Strictly widens undersized VARCHAR enum columns (never narrows).
- Forward-only: downgrade() raises NotImplementedError.

Revision ID: f1e21290c469
Revises: f7a8b9c0d1e2
Create Date: 2026-12-30 12:50:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "f1e21290c469"
down_revision: Union[str, None] = "f7a8b9c0d1e2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    dialect_name = bind.dialect.name

    def table_columns(table_name: str) -> dict[str, dict]:
        if not inspector.has_table(table_name):
            return {}
        return {col["name"]: col for col in inspector.get_columns(table_name)}

    def add_missing_columns(
        table_name: str,
        columns: tuple[tuple[str, sa.Column], ...],
    ) -> None:
        existing = table_columns(table_name)
        if not existing:
            return
        changed = False
        for col_name, col in columns:
            if col_name not in existing:
                op.add_column(table_name, col)
                existing[col_name] = {}
                changed = True
        if changed:
            inspector.clear_cache()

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
        if any(idx.get("name") == index_name for idx in indexes):
            return
        if any(
            bool(idx.get("unique", False)) == unique
            and tuple(idx.get("column_names") or ()) == columns
            for idx in indexes
        ):
            return
        kwargs: dict = {"unique": unique}
        if dialect_name == "postgresql" and postgresql_where is not None:
            kwargs["postgresql_where"] = postgresql_where
        if dialect_name == "sqlite" and sqlite_where is not None:
            kwargs["sqlite_where"] = sqlite_where
        op.create_index(index_name, table_name, list(columns), **kwargs)
        inspector.clear_cache()

    def ensure_unique_constraint(
        table_name: str,
        constraint_name: str,
        columns: tuple[str, ...],
    ) -> None:
        if dialect_name != "postgresql" or not inspector.has_table(table_name):
            return
        target = tuple(columns)
        uqs = inspector.get_unique_constraints(table_name)
        if any(
            uq.get("name") == constraint_name
            or tuple(uq.get("column_names") or ()) == target
            for uq in uqs
        ):
            return
        op.create_unique_constraint(constraint_name, table_name, list(columns))
        inspector.clear_cache()

    def widen_varchar_if_needed(
        table_name: str,
        column_name: str,
        target_length: int,
    ) -> None:
        if dialect_name != "postgresql" or not inspector.has_table(table_name):
            return
        row = bind.execute(
            sa.text(
                "SELECT data_type, character_maximum_length, is_nullable "
                "FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "  AND table_name = :tbl "
                "  AND column_name = :col"
            ),
            {"tbl": table_name, "col": column_name},
        ).mappings().first()
        if not row:
            return
        data_type = (row["data_type"] or "").lower()
        max_len = row["character_maximum_length"]
        is_nullable = (row["is_nullable"] or "").upper() == "YES"
        if data_type == "character varying" and max_len is not None and max_len < target_length:
            op.alter_column(
                table_name,
                column_name,
                existing_type=sa.String(length=max_len),
                type_=sa.String(length=target_length),
                existing_nullable=is_nullable,
            )
            inspector.clear_cache()

    # ------------------------------------------------------------------
    # 1. Create missing tables (matching database/models.py exactly)
    # ------------------------------------------------------------------

    if not inspector.has_table("daily_table_executions"):
        op.create_table(
            "daily_table_executions",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("table_id", sa.Integer(), nullable=False),
            sa.Column("monitoring_date", sa.Date(), nullable=False),
            sa.Column("execution_key", sa.String(length=64), nullable=False),
            sa.Column("status", sa.String(length=50), nullable=False),
            sa.Column("worker_id", sa.String(length=128), nullable=True),
            sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("retry_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("error_message", sa.Text(), nullable=True),
            sa.Column("executed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["table_id"], ["hbs_tables.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("execution_key"),
            sa.UniqueConstraint("table_id", "monitoring_date", name="uq_daily_table_execution"),
        )
        inspector.clear_cache()
    else:
        add_missing_columns(
            "daily_table_executions",
            (
                ("worker_id", sa.Column("worker_id", sa.String(length=128), nullable=True)),
                ("locked_at", sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True)),
                ("lease_expires_at", sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True)),
                ("heartbeat_at", sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True)),
                ("retry_count", sa.Column("retry_count", sa.Integer(), nullable=False, server_default=sa.text("0"))),
                ("error_message", sa.Column("error_message", sa.Text(), nullable=True)),
            ),
        )
        dte_cols = table_columns("daily_table_executions")
        if dialect_name == "postgresql" and "executed_at" in dte_cols and not dte_cols["executed_at"]["nullable"]:
            op.alter_column("daily_table_executions", "executed_at", nullable=True)
            inspector.clear_cache()
        ensure_unique_constraint("daily_table_executions", "uq_daily_table_execution", ("table_id", "monitoring_date"))
        ensure_unique_constraint("daily_table_executions", "daily_table_executions_execution_key_key", ("execution_key",))
    ensure_index("daily_table_executions", "ix_daily_table_executions_date", ("monitoring_date",))
    ensure_index("daily_table_executions", "ix_daily_table_executions_key", ("execution_key",))
    ensure_index("daily_table_executions", "ix_daily_table_executions_status", ("status",))
    ensure_index("daily_table_executions", "ix_daily_table_executions_lease", ("lease_expires_at",))

    if not inspector.has_table("daily_table_schedules"):
        op.create_table(
            "daily_table_schedules",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("table_id", sa.Integer(), nullable=False),
            sa.Column("table_number", sa.String(length=20), nullable=False),
            sa.Column("monitoring_date", sa.Date(), nullable=False),
            sa.Column("scheduled_time", sa.DateTime(timezone=True), nullable=False),
            sa.Column("nominal_time", sa.DateTime(timezone=True), nullable=True),
            sa.Column("jitter_offset_minutes", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.ForeignKeyConstraint(["table_id"], ["hbs_tables.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("table_id", "monitoring_date", name="uq_daily_table_schedule"),
        )
        inspector.clear_cache()
    else:
        ensure_unique_constraint("daily_table_schedules", "uq_daily_table_schedule", ("table_id", "monitoring_date"))
    ensure_index("daily_table_schedules", "ix_daily_table_schedules_date", ("monitoring_date",))
    ensure_index("daily_table_schedules", "ix_daily_table_schedules_time", ("scheduled_time",))

    if not inspector.has_table("shared_publication_acquisitions"):
        op.create_table(
            "shared_publication_acquisitions",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("identity_key", sa.String(length=500), nullable=False),
            sa.Column("canonical_organization", sa.String(length=255), nullable=False),
            sa.Column("normalized_domain", sa.String(length=255), nullable=False),
            sa.Column("canonical_target", sa.String(length=500), nullable=False),
            sa.Column("reporting_period", sa.String(length=100), nullable=True),
            sa.Column("document_url", sa.String(length=2048), nullable=True),
            sa.Column("document_type", sa.String(length=50), nullable=True),
            sa.Column("publication_title", sa.String(length=500), nullable=True),
            sa.Column("sha256", sa.String(length=64), nullable=True),
            sa.Column("current_content_hash", sa.String(length=64), nullable=True),
            sa.Column("file_size", sa.Integer(), nullable=True),
            sa.Column("acquisition_method", sa.String(length=50), nullable=True),
            sa.Column("reference_table_number", sa.String(length=50), nullable=True),
            sa.Column("execution_id", sa.String(length=100), nullable=True),
            sa.Column("status", sa.String(length=30), nullable=False),
            sa.Column("locked_by", sa.String(length=100), nullable=True),
            sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_acquired_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("source_published_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("source_last_updated_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("identity_key", name="uq_shared_acq_identity_key"),
        )
        inspector.clear_cache()
    else:
        add_missing_columns(
            "shared_publication_acquisitions",
            (
                ("current_content_hash", sa.Column("current_content_hash", sa.String(length=64), nullable=True)),
            ),
        )
        ensure_unique_constraint("shared_publication_acquisitions", "uq_shared_acq_identity_key", ("identity_key",))
    ensure_index("shared_publication_acquisitions", "ix_shared_acq_identity_key", ("identity_key",))
    ensure_index("shared_publication_acquisitions", "ix_shared_acq_sha256", ("sha256",))
    ensure_index("shared_publication_acquisitions", "ix_shared_acq_status", ("status",))

    if not inspector.has_table("notification_outbox"):
        op.create_table(
            "notification_outbox",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("monitoring_run_id", sa.String(length=120), nullable=False),
            sa.Column("changed_tables_json", sa.Text(), nullable=False),
            sa.Column("recipient", sa.String(length=500), nullable=False),
            sa.Column("status", sa.String(length=20), nullable=False),
            sa.Column("retry_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("max_retries", sa.Integer(), nullable=False, server_default=sa.text("3")),
            sa.Column("idempotency_key", sa.String(length=128), nullable=False),
            sa.Column("failed_checks_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("error_summary", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("monitoring_run_id", name="uq_notification_outbox_run_id"),
        )
        inspector.clear_cache()
    else:
        ensure_unique_constraint("notification_outbox", "uq_notification_outbox_run_id", ("monitoring_run_id",))
    ensure_index("notification_outbox", "ix_notification_outbox_status", ("status",))
    ensure_index("notification_outbox", "ix_notification_outbox_created_at", ("created_at",))

    if not inspector.has_table("validation_evidence"):
        op.create_table(
            "validation_evidence",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("hbs_table_id", sa.Integer(), nullable=True),
            sa.Column("table_number", sa.String(length=50), nullable=False),
            sa.Column("monitoring_run_id", sa.String(length=120), nullable=True),
            sa.Column("monitoring_history_id", sa.Integer(), nullable=True),
            sa.Column("configured_source_url", sa.String(length=2048), nullable=False),
            sa.Column("final_page_url", sa.String(length=2048), nullable=False),
            sa.Column("selected_publication_title", sa.String(length=500), nullable=False),
            sa.Column("selected_report_hierarchy", sa.String(length=1024), nullable=False),
            sa.Column("listing_title", sa.String(length=500), nullable=False),
            sa.Column("parent_section", sa.String(length=500), nullable=False),
            sa.Column("selected_dropdown_values_json", sa.Text(), nullable=False),
            sa.Column("pagination_info_json", sa.Text(), nullable=False),
            sa.Column("download_mechanism", sa.String(length=100), nullable=False),
            sa.Column("http_status", sa.Integer(), nullable=True),
            sa.Column("content_type", sa.String(length=255), nullable=False),
            sa.Column("content_disposition", sa.String(length=500), nullable=False),
            sa.Column("filename", sa.String(length=500), nullable=False),
            sa.Column("file_size", sa.Integer(), nullable=False),
            sa.Column("detected_format", sa.String(length=50), nullable=False),
            sa.Column("extracted_reporting_period", sa.String(length=100), nullable=True),
            sa.Column("extracted_document_title", sa.String(length=500), nullable=False),
            sa.Column("worksheet_names_or_page_info_json", sa.Text(), nullable=False),
            sa.Column("relevant_headers_json", sa.Text(), nullable=False),
            sa.Column("representative_rows_json", sa.Text(), nullable=False),
            sa.Column("validation_checks_json", sa.Text(), nullable=False),
            sa.Column("sha256", sa.String(length=64), nullable=True),
            sa.Column("independent_sha256", sa.String(length=64), nullable=True),
            sa.Column("canonical_content_hash", sa.String(length=64), nullable=True),
            sa.Column("hash_match", sa.Boolean(), nullable=False),
            sa.Column("hash_comparison_result", sa.String(length=100), nullable=False),
            sa.Column("previous_baseline_hash", sa.String(length=64), nullable=True),
            sa.Column("current_baseline_hash", sa.String(length=64), nullable=True),
            sa.Column("had_previous_baseline", sa.Boolean(), nullable=False),
            sa.Column("final_decision", sa.String(length=50), nullable=False),
            sa.Column("stage_timings_ms_json", sa.Text(), nullable=False),
            sa.Column("diagnostics_redacted", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
        inspector.clear_cache()
    else:
        add_missing_columns(
            "validation_evidence",
            (
                ("canonical_content_hash", sa.Column("canonical_content_hash", sa.String(length=64), nullable=True)),
            ),
        )
    ensure_index("validation_evidence", "ix_validation_evidence_table_id", ("hbs_table_id",))
    ensure_index("validation_evidence", "ix_validation_evidence_table_num", ("table_number",))
    ensure_index("validation_evidence", "ix_validation_evidence_run_id", ("monitoring_run_id",))
    ensure_index("validation_evidence", "ix_validation_evidence_created_at", ("created_at",))

    # ------------------------------------------------------------------
    # 2. Add missing columns to existing tables (no data overwrites)
    # ------------------------------------------------------------------

    add_missing_columns(
        "sources",
        (
            ("preferred_language", sa.Column("preferred_language", sa.String(length=50), nullable=True)),
            ("language_handling", sa.Column("language_handling", sa.String(length=50), nullable=True)),
        ),
    )

    add_missing_columns(
        "hbs_tables",
        (
            ("current_content_hash", sa.Column("current_content_hash", sa.String(length=64), nullable=True)),
            ("dashboard_parameters", sa.Column("dashboard_parameters", sa.Text(), nullable=True)),
            ("publication_parameters", sa.Column("publication_parameters", sa.Text(), nullable=True)),
            ("preferred_language", sa.Column("preferred_language", sa.String(length=50), nullable=True)),
            ("language_handling", sa.Column("language_handling", sa.String(length=50), nullable=True)),
        ),
    )

    add_missing_columns(
        "monitoring_history",
        (
            ("configuration_mode", sa.Column("configuration_mode", sa.String(length=50), nullable=True)),
            ("attempted_methods", sa.Column("attempted_methods", sa.Text(), nullable=True)),
            ("uploaded_date", sa.Column("uploaded_date", sa.String(length=255), nullable=True)),
            ("stage_status", sa.Column("stage_status", sa.String(length=50), nullable=True)),
            ("automated_discovery_status", sa.Column("automated_discovery_status", sa.String(length=50), nullable=True)),
            ("interactive_browser_status", sa.Column("interactive_browser_status", sa.String(length=50), nullable=True)),
        ),
    )

    add_missing_columns(
        "monitoring_runs",
        (
            ("results_summary_json", sa.Column("results_summary_json", sa.Text(), nullable=True)),
            ("cancel_requested", sa.Column("cancel_requested", sa.Boolean(), nullable=False, server_default=sa.text("false"))),
            ("last_heartbeat_at", sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=True)),
            ("last_progress_at", sa.Column("last_progress_at", sa.DateTime(timezone=True), nullable=True)),
            ("current_table_id", sa.Column("current_table_id", sa.Integer(), nullable=True)),
            ("current_table_number", sa.Column("current_table_number", sa.String(length=50), nullable=True)),
            ("current_stage", sa.Column("current_stage", sa.String(length=100), nullable=True)),
            ("current_operation", sa.Column("current_operation", sa.String(length=255), nullable=True)),
            ("stage_started_at", sa.Column("stage_started_at", sa.DateTime(timezone=True), nullable=True)),
            ("retry_count", sa.Column("retry_count", sa.Integer(), nullable=False, server_default=sa.text("0"))),
            ("stalled_reason", sa.Column("stalled_reason", sa.Text(), nullable=True)),
        ),
    )

    add_missing_columns(
        "monitoring_state",
        (
            ("etag", sa.Column("etag", sa.String(length=255), nullable=True)),
            ("last_modified", sa.Column("last_modified", sa.String(length=255), nullable=True)),
        ),
    )

    add_missing_columns(
        "publication_snapshots",
        (
            ("content_hash", sa.Column("content_hash", sa.String(length=64), nullable=True)),
            ("source_published_at", sa.Column("source_published_at", sa.DateTime(timezone=True), nullable=True)),
            ("source_last_updated_at", sa.Column("source_last_updated_at", sa.DateTime(timezone=True), nullable=True)),
            ("source_date_type", sa.Column("source_date_type", sa.String(length=50), nullable=True)),
            ("source_date_confidence", sa.Column("source_date_confidence", sa.Float(), nullable=True)),
            ("source_date_evidence", sa.Column("source_date_evidence", sa.String(length=500), nullable=True)),
            ("first_detected_at", sa.Column("first_detected_at", sa.DateTime(timezone=True), nullable=True)),
            ("last_content_change_at", sa.Column("last_content_change_at", sa.DateTime(timezone=True), nullable=True)),
        ),
    )

    # Ensure publication_snapshots.document_url is nullable (matching ORM model
    # and d5e6f7a8b9c0) if an earlier manual DDL created it as NOT NULL.
    if dialect_name == "postgresql" and inspector.has_table("publication_snapshots"):
        ps_cols = table_columns("publication_snapshots")
        if "document_url" in ps_cols and not ps_cols["document_url"]["nullable"]:
            op.alter_column("publication_snapshots", "document_url", nullable=True)
            inspector.clear_cache()

    # ------------------------------------------------------------------
    # 3. Strictly widen undersized VARCHAR enum columns (no data loss)
    # ------------------------------------------------------------------

    # PublicationType.INTERACTIVE_DASHBOARD = 21 chars
    # AccessMethod.PUBLICATION_LISTING / INTERACTIVE_BROWSER = 19 chars
    # MonitoringStatus column length in ORM = 50 chars
    widen_varchar_if_needed("sources", "publication_type", 21)
    widen_varchar_if_needed("sources", "access_method", 19)
    widen_varchar_if_needed("hbs_tables", "publication_type", 21)
    widen_varchar_if_needed("hbs_tables", "access_method", 19)
    widen_varchar_if_needed("monitoring_history", "status", 50)

    # ------------------------------------------------------------------
    # 4. Reconcile hbs_tables.source_id nullability and FK ondelete=SET NULL
    # ------------------------------------------------------------------

    if dialect_name == "postgresql" and inspector.has_table("hbs_tables"):
        hbs_cols = table_columns("hbs_tables")
        if "source_id" in hbs_cols and not hbs_cols["source_id"]["nullable"]:
            op.alter_column("hbs_tables", "source_id", nullable=True)
            inspector.clear_cache()

        fks = inspector.get_foreign_keys("hbs_tables")
        source_fks = [
            fk
            for fk in fks
            if fk.get("constrained_columns") == ["source_id"]
            and fk.get("referred_table") == "sources"
            and fk.get("referred_columns") == ["id"]
        ]
        needs_set_null_fk = not any(
            ((fk.get("options") or {}).get("ondelete") or "").upper() == "SET NULL"
            for fk in source_fks
        )
        if needs_set_null_fk:
            for fk in source_fks:
                fk_name = fk.get("name")
                if fk_name:
                    op.drop_constraint(fk_name, "hbs_tables", type_="foreignkey")
            op.create_foreign_key(
                "hbs_tables_source_id_fkey",
                "hbs_tables",
                "sources",
                ["source_id"],
                ["id"],
                ondelete="SET NULL",
            )
            inspector.clear_cache()


def downgrade() -> None:
    raise NotImplementedError(
        "Revision f1e21290c469 is a forward-only schema reconciliation migration. "
        "To roll back, restore from a verified pre-migration database backup."
    )
