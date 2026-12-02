from logging.config import fileConfig

from alembic import context

from sqlalchemy import pool
from sqlalchemy import create_engine

from backend.database.connection import get_database_url
from backend.database.models import Base
from backend.database.model_settings import ModelSetting  # Register model settings.
from backend.database import email_notifications  # Register staff mail notifications.
from backend.database import admin_models  # Register administration tables.
from backend.database.lead_models import LeadRecord  # Register leads table for Alembic
from backend.database.lead_operations_models import (
    LeadRequestRecord,
    OutboxEventRecord,
)

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)


target_metadata = Base.metadata


def run_migrations_offline():

    url = get_database_url().render_as_string(
        hide_password=False
    )

    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online():

    engine = create_engine(
        get_database_url(),
        poolclass=pool.NullPool,
    )

    with engine.connect() as connection:

        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
        )

        with context.begin_transaction():
            context.run_migrations()

    engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
