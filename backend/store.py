"""Database-backed queue, owner-scoped workflow journal, and vector memory."""

import hashlib
import math
import os
import re
import secrets
import time
from datetime import UTC, datetime
from uuid import uuid4

from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy import create_engine, or_, select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from schema_v1 import agents, install, log, notes, reviews, runs
from schema_v1 import documents as docs_table

engine = create_engine(
    os.getenv("DATABASE_URL", "sqlite:///conductor.db"),
    pool_pre_ping=True,
    hide_parameters=True,
)
redis = (
    Redis.from_url(os.environ["REDIS_URL"], socket_timeout=2)
    if os.getenv("REDIS_URL")
    else None
)
worker_id = str(uuid4())


def now():
    return datetime.now(UTC).isoformat()


def init():
    if os.getenv("DEMO", "1") != "1" and os.getenv("CONDUCTOR_TOKEN", "") in (
        "",
        "conductor-demo",
    ):
        raise RuntimeError(
            "Configure a private CONDUCTOR_TOKEN before disabling demo mode"
        )
    with engine.begin() as c:
        install(c)


def ping():
    with engine.connect() as c:
        c.execute(select(1))
    return redis is None or redis.ping()


def auth(token):
    configured = os.getenv("CONDUCTOR_TOKEN") or (
        "conductor-demo" if os.getenv("DEMO", "1") == "1" else ""
    )
    if (
        configured
        and token
        and secrets.compare_digest(token.encode(), configured.encode())
    ):
        return "demo" if configured == "conductor-demo" else "operator"


def insert(table):
    return (postgres_insert if engine.dialect.name == "postgresql" else sqlite_insert)(
        table
    )


def run_view(row):
    return {k: v for k, v in row.items() if k not in ("lease", "worker", "idem")}


def write(c, id, kind, data):
    return c.scalar(
        log.insert()
        .values(workflow=id, time=now(), kind=kind, data=data)
        .returning(log.c.seq)
    )


# Durable work stays in SQL. Redis only wakes consumers after commit.
SIGNAL = "conductor:ready"


def signal():
    if redis is not None:
        try:
            with redis.pipeline() as batch:
                batch.lpush(SIGNAL, "1").ltrim(SIGNAL, 0, 63).expire(
                    SIGNAL, 10
                ).execute()
        except RedisError:
            pass


def wait_for_job():
    if redis is not None:
        try:
            redis.blpop(SIGNAL, timeout=1)
            return
        except RedisError:
            pass
    time.sleep(0.25)


def create(owner, payload, idem=None):
    options = dict(payload)
    objective = options.pop("objective")
    with engine.begin() as c:
        stmt = (
            insert(runs)
            .values(
                id=str(uuid4()),
                owner=owner,
                created=now(),
                status="queued",
                objective=objective,
                options=options,
                idem=idem,
            )
            .on_conflict_do_nothing(index_elements=["owner", "idem"])
            .returning(*runs.c)
        )
        row = c.execute(stmt).mappings().first()
        if row:
            write(c, row.id, "queued", {})
        else:
            row = (
                c.execute(
                    select(runs).where(runs.c.owner == owner, runs.c.idem == idem)
                )
                .mappings()
                .one()
            )
            if row.objective != objective or row.options != options:
                raise ValueError("Idempotency key already used for a different request")
    signal()
    return run_view(row)


def list_runs(owner, limit=50, offset=0):
    with engine.connect() as c:
        return [
            run_view(r)
            for r in c.execute(
                select(runs)
                .where(runs.c.owner == owner)
                .order_by(runs.c.created.desc())
                .limit(limit)
                .offset(offset)
            ).mappings()
        ]


def get(owner, id):
    with engine.connect() as c:
        row = (
            c.execute(select(runs).where(runs.c.owner == owner, runs.c.id == id))
            .mappings()
            .first()
        )
        return run_view(row) if row else None


def event(id, kind, data):
    with engine.begin() as c:
        # Serialize writes on each workflow so SSE cursors follow commit order.
        status = c.scalar(select(runs.c.status).where(owned(id)).with_for_update())
        if status and status != "cancelled":
            return write(c, id, kind, data)


def events(owner, id, after=0):
    with engine.connect() as c:
        q = (
            select(log.c.seq, log.c.time, log.c.kind, log.c.data)
            .join(runs)
            .where(runs.c.owner == owner, log.c.workflow == id, log.c.seq > after)
            .order_by(log.c.seq)
        )
        return [dict(r) for r in c.execute(q).mappings()]


def claim():
    # PostgreSQL locks only one candidate. SQLite serializes UPDATE statements.
    with engine.begin() as c:
        now_s = time.time()
        eligible = or_(
            runs.c.status == "queued",
            (runs.c.status == "running") & (runs.c.lease < now_s),
        )
        q = (
            select(runs.c.id)
            .where(eligible)
            .order_by(runs.c.created)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        stmt = (
            runs.update()
            .where(runs.c.id == q.scalar_subquery())
            .values(
                status="running",
                worker=worker_id,
                lease=now_s + float(os.getenv("LEASE_SECONDS", "120")),
            )
            .returning(*runs.c)
        )
        row = c.execute(stmt).mappings().first()
        if row:
            write(c, row.id, "running", {})
            return run_view(row)


def owned(id):
    return (
        (runs.c.id == id) & (runs.c.worker == worker_id) & (runs.c.status == "running")
    )


def heartbeat(id):
    with engine.begin() as c:
        return bool(
            c.execute(
                runs.update()
                .where(owned(id))
                .values(lease=time.time() + float(os.getenv("LEASE_SECONDS", "120")))
            ).rowcount
        )


def set_status(id, status, result=None):
    with engine.begin() as c:
        if c.execute(
            runs.update().where(owned(id)).values(status=status, result=result)
        ).rowcount:
            write(c, id, status, {})
            return True
        return False


def approval(id, data):
    with engine.begin() as c:
        if c.execute(
            runs.update()
            .where(owned(id))
            .values(status="awaiting_approval", decision=None)
        ).rowcount:
            aid = str(uuid4())
            c.execute(
                reviews.insert().values(
                    workflow=id, id=aid, data=data, created=now(), status="pending"
                )
            )
            write(c, id, "awaiting_approval", data)
            return aid


def approvals(owner):
    with engine.connect() as c:
        q = (
            select(reviews)
            .join(runs)
            .where(runs.c.owner == owner)
            .order_by(reviews.c.created.desc())
        )
        return [dict(r) for r in c.execute(q).mappings()]


def decide(owner, id, decision):
    decision = dict(decision)
    aid = decision.pop("approval_id", None)
    target = reviews.c.workflow == id
    if aid is not None:
        target = target & (reviews.c.id == aid)
    pending = target & (reviews.c.status == "pending")
    with engine.begin() as c:
        # A matching workflow and pending gate must change atomically. An old
        # decision must never resolve a subsequent gate on the same workflow.
        applied = c.execute(
            runs.update()
            .where(
                runs.c.id == id,
                runs.c.owner == owner,
                runs.c.status == "awaiting_approval",
                select(reviews.c.id).where(pending).exists(),
            )
            .values(status="queued", decision=decision, manual=False)
        )
        if not applied.rowcount:
            if aid is None:
                return False
            previous = c.scalar(
                select(reviews.c.decision)
                .join(runs)
                .where(target, reviews.c.status == "decided", runs.c.owner == owner)
            )
            return previous == decision
        c.execute(
            reviews.update().where(pending).values(status="decided", decision=decision)
        )
        write(c, id, "decision", decision)
    signal()
    return True


def cancel(owner, id):
    with engine.begin() as c:
        if not c.execute(
            runs.update()
            .where(
                runs.c.id == id,
                runs.c.owner == owner,
                runs.c.status.in_(["running", "queued", "awaiting_approval"]),
            )
            .values(status="cancelled")
        ).rowcount:
            return False
        c.execute(
            reviews.update()
            .where(reviews.c.workflow == id, reviews.c.status == "pending")
            .values(status="cancelled")
        )
        write(c, id, "cancelled", {})
        return True


def retry(owner, id):
    with engine.begin() as c:
        if not c.execute(
            runs.update()
            .where(runs.c.id == id, runs.c.owner == owner, runs.c.status == "failed")
            .values(
                status="queued",
                result=None,
                manual=True,
                revision=runs.c.revision + 1,
                decision=None,
            )
        ).rowcount:
            return False
        write(c, id, "retry", {})
    signal()
    return True


def get_agents(owner):
    with engine.connect() as c:
        return dict(
            c.execute(
                select(agents.c.name, agents.c.enabled).where(agents.c.owner == owner)
            ).all()
        )


def set_agent(owner, name, enabled):
    with engine.begin() as c:
        c.execute(
            insert(agents)
            .values(owner=owner, name=name, enabled=enabled)
            .on_conflict_do_update(
                index_elements=["owner", "name"], set_={"enabled": enabled}
            )
        )


def vector(value):
    if isinstance(value, str):
        v = [0.0] * 384
        for word in re.findall(r"\w+", value.casefold()):
            i = int.from_bytes(hashlib.sha256(word.encode()).digest()[:4], "big") % 384
            v[i] += 1
    else:
        v = [float(n) for n in value]
    norm = math.hypot(*v)
    if len(v) != 384 or not math.isfinite(norm):
        raise ValueError("Expected 384 finite vector components")
    return [n / norm for n in v] if norm else [1.0] + [0.0] * 383


def memory_put(owner, content, category, workflow=None, embedding=None):
    if workflow and not get(owner, workflow):
        raise ValueError("Workflow not found")
    data = {
        "id": str(uuid4()),
        "content": content,
        "category": category,
        "workflow": workflow,
        "created": now(),
    }
    with engine.begin() as c:
        c.execute(
            notes.insert().values(
                owner=owner,
                embedding=vector(content if embedding is None else embedding),
                **data,
            )
        )
    return data


def memories(owner, query=None, category=None):
    cols = [
        notes.c.id,
        notes.c.content,
        notes.c.category,
        notes.c.workflow,
        notes.c.created,
    ]
    q = select(*cols).where(notes.c.owner == owner)
    if category:
        q = q.where(notes.c.category == category)
    with engine.connect() as c:
        if query is None:
            q = q.order_by(notes.c.created.desc())
        else:
            v = vector(query)
            if c.dialect.name == "postgresql":
                distance = notes.c.embedding.cosine_distance(v)
                q = q.add_columns((1 - distance).label("score")).order_by(distance)
            else:
                result = []
                for r in c.execute(q.add_columns(notes.c.embedding)).mappings():
                    item = dict(r)
                    item["score"] = math.sumprod(item.pop("embedding"), v)
                    result.append(item)
                return sorted(result, key=lambda r: -r["score"])[:100]
        return [dict(r) for r in c.execute(q.limit(100)).mappings()]


def delete_memory(owner, id):
    with engine.begin() as c:
        return bool(
            c.execute(
                notes.delete().where(notes.c.owner == owner, notes.c.id == id)
            ).rowcount
        )


def document_put(owner, name, text):
    data = {"id": str(uuid4()), "name": name, "text": text, "time": now()}
    with engine.begin() as c:
        c.execute(docs_table.insert().values(owner=owner, **data))
    return data


def documents(owner):
    with engine.connect() as c:
        return [
            dict(r)
            for r in c.execute(
                select(
                    docs_table.c.id,
                    docs_table.c.name,
                    docs_table.c.text,
                    docs_table.c.time,
                )
                .where(docs_table.c.owner == owner)
                .order_by(docs_table.c.time.desc())
            ).mappings()
        ]


def delete_document(owner, id):
    with engine.begin() as c:
        return bool(
            c.execute(
                docs_table.delete().where(
                    docs_table.c.owner == owner, docs_table.c.id == id
                )
            ).rowcount
        )
