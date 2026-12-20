"""Version 1 of the workflow ledger."""

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    JSON,
    Boolean,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    UniqueConstraint,
)
from sqlalchemy import Column as C

meta = MetaData()


def identity():
    return C("id", String, primary_key=True)


def owner():
    return C("owner", String, nullable=False, index=True)


def workflow(optional=False):
    return C(
        "workflow",
        String,
        ForeignKey("workflows.id", ondelete="SET NULL" if optional else "CASCADE"),
        index=True,
        nullable=optional,
    )


def created():
    return C("created", String, nullable=False)


runs = Table(
    "workflows",
    meta,
    identity(),
    owner(),
    created(),
    C("objective", String, nullable=False),
    C("options", JSON),
    C("status", String, nullable=False),
    C("idem", String),
    C("lease", Float),
    C("worker", String),
    C("revision", Integer, default=0),
    C("manual", Boolean, default=False),
    C("decision", JSON),
    C("result", JSON),
    UniqueConstraint("owner", "idem"),
    Index("next_job", "status", "created"),
)
log = Table(
    "events",
    meta,
    C("seq", Integer, primary_key=True),
    workflow(),
    C("kind", String),
    C("data", JSON),
    C("time", String),
    Index("timeline", "workflow", "seq"),
)
reviews = Table(
    "approvals",
    meta,
    identity(),
    workflow(),
    created(),
    C("data", JSON),
    C("status", String),
    C("decision", JSON),
)
notes = Table(
    "memories",
    meta,
    identity(),
    owner(),
    workflow(True),
    created(),
    C("content", String),
    C("category", String, index=True),
    C("embedding", Vector(384).with_variant(JSON(), "sqlite")),
)
agents = Table(
    "agents",
    meta,
    owner(),
    C("name", String),
    C("enabled", Boolean),
    UniqueConstraint("owner", "name"),
)


def install(conn):
    if conn.dialect.name == "postgresql":
        conn.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS vector")
    meta.create_all(conn)


documents = Table(
    "documents",
    meta,
    identity(),
    owner(),
    C("name", String),
    C("text", String),
    C("time", String),
)
