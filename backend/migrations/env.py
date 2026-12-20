from alembic import context

import store
from schema_v1 import meta

with store.engine.begin() as connection:
    context.configure(connection=connection, target_metadata=meta)
    with context.begin_transaction():
        context.run_migrations()
