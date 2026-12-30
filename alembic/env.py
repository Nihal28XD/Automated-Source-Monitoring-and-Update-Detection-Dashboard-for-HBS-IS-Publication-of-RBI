from logging.config import fileConfig

from sqlalchemy import create_engine, inspect, pool, text

from alembic import context

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

from config.settings import settings
from database.models import Base

# add your model's MetaData object here
# for 'autogenerate' support
target_metadata = Base.metadata

# Historical revision that unconditionally overwrites sources/hbs_tables
# publication_type and access_method to 'AUTO'. Kept untouched for auditability;
# guarded fail-closed during online upgrades of populated pre-c4d8 databases.
_DESTRUCTIVE_AUTO_REVISION = "c4d8e92f1b0a"
_PRE_DESTRUCTIVE_REVISIONS = frozenset({"9c1d3cdb7960", "1eb0d9315a5c"})


def _count_non_auto_values(connection) -> dict[str, dict[str, int]]:
    """Count rows with non-AUTO publication_type or access_method values."""
    inspector = inspect(connection)
    counts: dict[str, dict[str, int]] = {}
    for table_name in ("sources", "hbs_tables"):
        if not inspector.has_table(table_name):
            continue
        existing_cols = {col["name"] for col in inspector.get_columns(table_name)}
        table_counts: dict[str, int] = {}
        for col_name in ("publication_type", "access_method"):
            if col_name not in existing_cols:
                continue
            non_auto = connection.execute(
                text(
                    f"SELECT COUNT(*) FROM {table_name} "
                    f"WHERE {col_name} IS NOT NULL "
                    f"AND UPPER(TRIM(CAST({col_name} AS TEXT))) <> 'AUTO'"
                )
            ).scalar_one()
            if non_auto > 0:
                table_counts[col_name] = int(non_auto)
        if table_counts:
            counts[table_name] = table_counts
    return counts


def _install_pre_c4d8_guard(env_context) -> None:
    """Wrap Alembic's online migration planner to abort before crossing c4d8e92f1b0a
    when upgrading a populated pre-c4d8 database containing non-AUTO settings.
    """
    migration_ctx = env_context.get_context()
    original_fn = migration_ctx._migrations_fn
    if original_fn is None:
        return

    def _guarded_migrations_fn(revs, ctx):
        steps = list(original_fn(revs, ctx))
        current_revs = set(revs or ())
        crosses_destructive_rev = any(
            getattr(step, "is_upgrade", False)
            and not getattr(getattr(step, "info", None), "is_stamp", False)
            and getattr(getattr(step, "revision", None), "revision", None)
            == _DESTRUCTIVE_AUTO_REVISION
            for step in steps
        )
        if crosses_destructive_rev and (current_revs & _PRE_DESTRUCTIVE_REVISIONS):
            non_auto_counts = _count_non_auto_values(ctx.connection)
            if non_auto_counts:
                details = "; ".join(
                    f"{tbl}: "
                    + ", ".join(f"{col}={cnt}" for col, cnt in sorted(cols.items()))
                    for tbl, cols in sorted(non_auto_counts.items())
                )
                current_label = ", ".join(sorted(current_revs))
                raise RuntimeError(
                    "Blocked unsafe online Alembic upgrade before executing historical "
                    f"revision '{_DESTRUCTIVE_AUTO_REVISION}', which unconditionally "
                    "overwrites publication_type and access_method to 'AUTO'. "
                    f"Current revision: {current_label}. "
                    f"Affected non-AUTO row counts: {details}. "
                    "No migration steps were executed and the database revision was not changed. "
                    "Safe next steps: (1) take and verify a full pg_dump backup, "
                    "(2) inspect and export all existing sources/hbs_tables configuration values, "
                    "(3) review docs/migration-runbook.md ('Pre-c4d8e92f1b0a Upgrade Restriction'), "
                    "and (4) resolve legacy pre-c4d8 upgrades via an approved maintenance procedure "
                    "without using 'alembic stamp head' or modifying historical migrations."
                )
        return steps

    migration_ctx._migrations_fn = _guarded_migrations_fn


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url") or settings.database_url
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode.

    In this scenario we need to create an Engine
    and associate a connection with the context.

    """
    url = config.get_main_option("sqlalchemy.url") or settings.database_url
    connectable = create_engine(
        url,
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection, target_metadata=target_metadata
        )

        with context.begin_transaction():
            _install_pre_c4d8_guard(context)
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
