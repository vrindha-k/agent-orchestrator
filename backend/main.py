"""Authenticated workflow control plane and tenant-scoped event stream."""

import asyncio
import json
import logging
import os
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.security import HTTPBearer
from prometheus_client import CONTENT_TYPE_LATEST, Counter, generate_latest
from pydantic import BaseModel, Field

import agents
import store
from orchestration import Options, background

demo = os.getenv("DEMO", "1") == "1"
auth_scheme = HTTPBearer(auto_error=False)
logger = logging.getLogger("uvicorn.error")
requests = Counter("conductor_api_requests", "API responses", ["method", "status"])


@asynccontextmanager
async def lifespan(app):
    await background(store.init)
    yield


app = FastAPI(title="Conductor", lifespan=lifespan)


def error(status, message):
    return JSONResponse(
        {"error": {"message": message, "code": status}}, status_code=status
    )


@app.middleware("http")
async def boundary(request, call_next):
    identifier = uuid.uuid4().hex
    size = request.headers.get("content-length", "")
    if request.method in {"POST", "PUT", "PATCH"} and (
        not size.isdecimal() or len(size) > 8 or int(size) > 5_500_000
    ):
        response = error(413, "Send a request of up to 5.5 MB with Content-Length.")
    else:
        try:
            response = await call_next(request)
        except Exception as exc:
            logger.error(
                json.dumps(
                    {
                        "request": identifier,
                        "event": "api_error",
                        "type": type(exc).__name__,
                    }
                )
            )
            response = error(500, "The request could not be completed.")
    response.headers["X-Request-ID"] = identifier
    response.headers["Cache-Control"] = "no-store"
    requests.labels(request.method, str(response.status_code)).inc()
    return response


@app.exception_handler(RequestValidationError)
async def invalid(request, exc):
    return error(400, "Invalid request fields")


@app.exception_handler(HTTPException)
async def rejected(request, exc):
    return error(exc.status_code, exc.detail)


def owner(credentials=Depends(auth_scheme)):
    account = store.auth(credentials.credentials) if credentials else None
    if account is None:
        raise HTTPException(401, "Invalid access token")
    return account


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/ready")
def ready():
    try:
        store.ping()
    except Exception:
        raise HTTPException(503, "Storage unavailable") from None
    return {"ok": True}


@app.get("/metrics", include_in_schema=False)
def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/api/workflows")
def runs(
    user=Depends(owner),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    status: str | None = None,
):
    rows = store.list_runs(user, limit, offset)
    return [row for row in rows if status is None or row["status"] == status]


@app.post("/api/workflows", status_code=202)
def submit(
    options: Options,
    user=Depends(owner),
    idem: str | None = Header(default=None, alias="Idempotency-Key", max_length=96),
):
    if options.scenario != "normal" and not demo:
        raise HTTPException(403, "Failure simulation is disabled")
    configured = store.get_agents(user)
    if any(
        name not in agents.REGISTRY or not configured.get(name, True)
        for name in options.agents
    ):
        raise HTTPException(400, "Invalid or disabled agent")
    if options.documents and not set(options.documents) <= {
        doc["id"] for doc in store.documents(user)
    }:
        raise HTTPException(400, "One or more attachments are unavailable")
    try:
        return store.create(user, options.model_dump(), idem)
    except ValueError:
        raise HTTPException(
            409, "This idempotency key was used for different options"
        ) from None


def lookup(user, identifier):
    run = store.get(user, identifier)
    if not run:
        raise HTTPException(404, "Workflow unavailable")
    return run


@app.get("/api/workflows/{identifier}")
def detail(identifier: str, user=Depends(owner)):
    return {**lookup(user, identifier), "events": store.events(user, identifier)}


@app.get("/api/workflows/{identifier}/events")
def events(identifier: str, user=Depends(owner), after: int = Query(default=0, ge=0)):
    lookup(user, identifier)
    return store.events(user, identifier, after)


@app.get("/api/workflows/{identifier}/stream")
async def stream(
    identifier: str,
    request: Request,
    user=Depends(owner),
    after: int = Query(default=0, ge=0),
):
    await background(lookup, user, identifier)

    async def updates():
        cursor = after
        while not await request.is_disconnected():
            for event in await background(store.events, user, identifier, cursor):
                cursor = event["seq"]
                yield f"id: {cursor}\ndata: " + json.dumps(event, default=str) + "\n\n"
            yield ": heartbeat\n\n"
            await asyncio.sleep(0.7)

    return StreamingResponse(
        updates(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"}
    )


@app.post("/api/workflows/{identifier}/cancel")
def cancel(identifier: str, user=Depends(owner)):
    lookup(user, identifier)
    if not store.cancel(user, identifier):
        raise HTTPException(409, "Workflow is already terminal")
    return {"ok": True}


@app.post("/api/workflows/{identifier}/retry")
def retry(identifier: str, user=Depends(owner)):
    lookup(user, identifier)
    if not store.retry(user, identifier):
        raise HTTPException(409, "Only failed workflows can be retried")
    return {"ok": True}


@app.get("/api/agents")
def registry(user=Depends(owner)):
    config = store.get_agents(user)
    return {
        key: {**value, "enabled": config.get(key, True)}
        for key, value in agents.REGISTRY.items()
    }


class Availability(BaseModel):
    enabled: bool


@app.post("/api/agents/{name}")
def toggle(name: str, setting: Availability, user=Depends(owner)):
    if name not in agents.REGISTRY:
        raise HTTPException(404, "Unknown agent")
    store.set_agent(user, name, setting.enabled)
    return {"enabled": setting.enabled}


class Decision(BaseModel):
    action: Literal["approve", "reject", "modify"]
    instructions: str = Field(default="", max_length=4000)
    approval_id: str | None = Field(default=None, max_length=36)


@app.get("/api/approvals")
def approvals(user=Depends(owner)):
    return store.approvals(user)


@app.post("/api/workflows/{identifier}/decision")
def decision(identifier: str, body: Decision, user=Depends(owner)):
    lookup(user, identifier)
    if not store.decide(user, identifier, body.model_dump()):
        raise HTTPException(409, "No matching approval is pending")
    return {"ok": True}


class Memory(BaseModel):
    content: str = Field(min_length=3, max_length=6000)
    category: Literal["preference", "finding", "episode"] = "preference"


@app.post("/api/memory")
async def save_memory(body: Memory, user=Depends(owner)):
    vector = await asyncio.wait_for(agents.embed(body.content), 15)
    return await background(
        store.memory_put, user, body.content, body.category, None, vector
    )


@app.get("/api/memory")
async def memory(
    user=Depends(owner),
    q: str | None = Query(default=None, max_length=600),
    category: str | None = None,
):
    vector = await asyncio.wait_for(agents.embed(q), 15) if q else None
    return await background(store.memories, user, vector, category)


@app.delete("/api/memory/{identifier}")
def forget(identifier: str, user=Depends(owner)):
    return {"deleted": bool(store.delete_memory(user, identifier))}


@app.post("/api/documents")
async def document(file: UploadFile, user=Depends(owner)):
    data = await file.read(5_000_001)
    try:
        return await agents.upload(user, file.filename or "unnamed", data)
    except (ValueError, RuntimeError):
        raise HTTPException(
            400, "Document type, size or structure is invalid"
        ) from None


@app.get("/api/documents")
async def documents(q: str = Query(default="", max_length=200), user=Depends(owner)):
    return await agents.search(user, q)


@app.delete("/api/documents/{identifier}")
def delete_document(identifier: str, user=Depends(owner)):
    return {"deleted": bool(store.delete_document(user, identifier))}


@app.get("/api/evaluations")
def evaluations(user=Depends(owner)):
    path = Path(os.getenv("EVALUATION_PATH", "../evaluation/results.json"))
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []


@app.get("/api/settings")
def settings(user=Depends(owner)):
    return {
        "provider": os.getenv("LLM_PROVIDER", "mock"),
        "model": os.getenv("LLM_MODEL", "conductor-mock"),
        "embedding": os.getenv("EMBEDDING_MODEL", "deterministic hashing"),
        "demo": demo,
        "parallel_limit": 5,
        "max_steps": 100,
    }


@app.get("/api/analytics")
def analytics(user=Depends(owner)):
    rows = store.list_runs(user, 200)
    return {
        "Recent workflows": len(rows),
        "Completed": sum(row["status"] == "completed" for row in rows),
        "Failed": sum(row["status"] == "failed" for row in rows),
        "Active": sum(row["status"] in ("queued", "running") for row in rows),
        "Awaiting approval": sum(row["status"] == "awaiting_approval" for row in rows),
    }
