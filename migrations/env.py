"""Run online migrations with libpq settings supplied to the operator job."""

from alembic import context
from sqlalchemy import create_engine

engine = create_engine("postgresql+psycopg://", hide_parameters=True)
with engine.connect() as connection:
    context.configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()
