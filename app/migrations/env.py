from __future__ import annotations

from alembic import context
from sqlalchemy import create_engine

import app.models_all  # noqa: F401  (καταχωρεί όλους τους πίνακες)
from app.db import Base

config = context.config
target_metadata = Base.metadata


def run_migrations_online() -> None:
    engine = create_engine(config.get_main_option("sqlalchemy.url"))
    with engine.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=True,  # απαραίτητο για ALTER TABLE στη SQLite
        )
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


run_migrations_online()
