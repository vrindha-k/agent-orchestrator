"""Durable PostgreSQL queue consumer and LangGraph checkpoint driver."""

import asyncio
import json
import logging
import os

from prometheus_client import Counter, start_http_server

import store
from orchestration import advance, background, checkpoint, compile_graph

log = logging.getLogger("conductor.worker")
jobs = Counter("conductor_worker_jobs", "Worker claims and outcomes", ["status"])


async def renew(identifier):
    while True:
        await asyncio.sleep(10)
        if not await background(store.heartbeat, identifier):
            return


async def consume():
    await background(store.init)
    async with checkpoint() as saver:
        graph = compile_graph(saver)
        while True:
            job = await background(store.claim)
            if not job:
                await background(store.wait_for_job)
                continue
            identifier = job["id"]
            pulse = asyncio.create_task(renew(identifier))
            execution = asyncio.create_task(advance(graph, job))
            jobs.labels("claimed").inc()
            try:
                done, _ = await asyncio.wait(
                    (execution, pulse), return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    task.result()
                jobs.labels("processed").inc()
            except Exception as exc:
                jobs.labels("error").inc()
                log.error(
                    json.dumps(
                        {
                            "workflow": identifier,
                            "event": "worker_error",
                            "type": type(exc).__name__,
                        }
                    )
                )
                await background(
                    store.set_status,
                    identifier,
                    "failed",
                    "Workflow stopped due to a worker error.",
                )
            finally:
                for task in (pulse, execution):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(pulse, execution, return_exceptions=True)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    start_http_server(
        int(os.getenv("WORKER_METRICS_PORT", "9104")),
        addr=os.getenv("WORKER_METRICS_HOST", "127.0.0.1"),
    )
    asyncio.run(consume())
