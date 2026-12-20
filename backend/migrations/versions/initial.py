"""Durable workflow queue and retrieval index."""

from alembic import op

from schema_v1 import install, meta

revision = "0001"
down_revision = None


def upgrade():
    install(op.get_bind())


def downgrade():
    meta.drop_all(op.get_bind())
