import os
import secrets
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import create_engine
from sqlalchemy.schema import CreateSchema, DropSchema

import store as s


@pytest.fixture(autouse=True)
def database(tmp_path, monkeypatch):
    live = os.getenv("LIVE_STORAGE") == "1"
    if live:
        schema = "test_" + secrets.token_hex(8)
        admin = s.engine
        with admin.begin() as c:
            c.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS vector")
            c.execute(CreateSchema(schema))
        engine = create_engine(
            os.environ["DATABASE_URL"],
            execution_options={"schema_translate_map": {None: schema}},
        )
    else:
        engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}")
    monkeypatch.setattr(s, "engine", engine)
    monkeypatch.setenv("DEMO", "1")
    s.init()
    yield
    engine.dispose()
    if live:
        with admin.begin() as c:
            c.execute(DropSchema(schema, cascade=True))


def test_atomic_claim():
    payload = {"objective": "A"}
    with ThreadPoolExecutor(6) as pool:
        ids = {
            r["id"]
            for r in pool.map(lambda _: s.create("a", payload, "key"), range(12))
        }
        assert len(ids) == 1
        assert sum(bool(r) for r in pool.map(lambda _: s.claim(), range(12))) == 1
    with pytest.raises(ValueError):
        s.create("a", {"objective": "B"}, "key")
    assert s.create("b", payload, "key")["id"] not in ids


def test_lease_and_approval(monkeypatch):
    rid = s.create("a", {"objective": "A"})["id"]
    monkeypatch.setenv("LEASE_SECONDS", "0")
    s.claim()
    assert s.claim()["id"] == rid
    s.approval(rid, {"reason": "consult owner"})
    assert not s.decide("b", rid, {})
    assert s.decide("a", rid, {"action": "approve"})
    assert not s.decide("a", rid, {"action": "reject"})
    assert s.claim()["decision"] == s.claim()["decision"] == {"action": "approve"}
    assert s.set_status(rid, "failed")
    assert s.retry("a", rid)
    assert s.claim()["revision"] == 1
    assert s.cancel("a", rid)
    assert not s.set_status(rid, "completed")
    assert s.events("a", rid)[-1]["kind"] == "cancelled"
    assert not s.events("b", rid)


def test_search():
    s.memory_put("x", "dogs", "animal")
    s.memory_put("x", "cats", "animal")
    assert s.memories("x", "cats")[0]["content"] == "cats"
    assert not s.memories("z", "cats")
    doc = s.document_put("x", "file", "text")
    assert not s.delete_document("y", doc["id"])
    assert s.documents("x") == [doc]


def test_exact_review_replay():
    rid = s.create("a", {"objective": "gate"})["id"]
    s.claim()
    first = s.approval(rid, {"reason": "one"})
    payload = {"action": "approve", "approval_id": first}
    assert s.decide("a", rid, payload)
    assert s.decide("a", rid, payload)
    assert not s.decide("b", rid, payload)
    s.claim()
    second = s.approval(rid, {"reason": "two"})
    assert s.decide("a", rid, payload)
    assert not s.decide("a", rid, {**payload, "action": "reject"})
    assert s.get("a", rid)["status"] == "awaiting_approval"
    assert s.decide("a", rid, {**payload, "approval_id": second})
    assert len([e for e in s.events("a", rid) if e["kind"] == "decision"]) == 2
