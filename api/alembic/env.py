from sqlalchemy import text

from alembic import context
from si import otel  # noqa: F401 - register exporter metadata
from si.db import Base, engine, hold_startup_lock

if context.is_offline_mode():
    context.configure(url=str(engine.url), target_metadata=Base.metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=Base.metadata)
        with context.begin_transaction():
            # Replicas starting together migrate one at a time; the rest then find the schema current.
            hold_startup_lock(connection)
            if engine.dialect.name == "postgresql":
                connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            context.run_migrations()
