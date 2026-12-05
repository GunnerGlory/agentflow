"""HTTP API. Run with: uvicorn app.api:app --host 0.0.0.0 --port 8000

The API never runs agents itself. It validates, persists and enqueues, then
returns 202 Accepted. That keeps request latency flat, lets API and worker
scale independently, and means a slow LLM can't exhaust web threads.
"""
import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field
from redis.asyncio import Redis

from .config import Settings, get_settings
from .logging_setup import setup_logging
from .metrics import HTTP_REQUESTS, RUNS_SUBMITTED
from .state import RunState
from .store import RunStore

log = logging.getLogger("api")


class CreateRun(BaseModel):
    task: str = Field(..., min_length=1, max_length=4000)
    metadata: dict = Field(default_factory=dict)
    workflow: Literal["single", "multi"] = Field(
        "single", description="single = plan/execute/critique; multi = supervisor + parallel specialist agents")


class RunAccepted(BaseModel):
    run_id: str
    workflow: str
    status: str
    created: bool


def create_app(redis: Redis | None = None, settings: Settings | None = None) -> FastAPI:
    s = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        setup_logging(s.log_level)
        r = redis or Redis.from_url(s.redis_url, decode_responses=True, health_check_interval=30)
        app.state.store = RunStore(r, s)
        await app.state.store.ensure_group()
        yield
        if redis is None:
            await r.aclose()

    app = FastAPI(title="AgentFlow", version="1.0.0", lifespan=lifespan)

    def store(request: Request) -> RunStore:
        return request.app.state.store

    async def auth(x_api_key: str | None = Header(default=None)):
        if s.api_key and x_api_key != s.api_key:
            raise HTTPException(401, "invalid or missing X-API-Key")

    @app.middleware("http")
    async def metrics_mw(request: Request, call_next):
        response = await call_next(request)
        route = request.scope.get("route")
        HTTP_REQUESTS.labels(request.method, getattr(route, "path", "unmatched"), response.status_code).inc()
        return response

    # ---------------------------------------------------------- probes
    @app.get("/healthz", include_in_schema=False)
    async def healthz():
        return {"ok": True}  # liveness: process is up; never check deps here

    @app.get("/readyz", include_in_schema=False)
    async def readyz(st: RunStore = Depends(store)):
        try:  # readiness: can we actually serve? (pull from LB if not)
            await asyncio.wait_for(st.ping(), timeout=1.0)
            return {"ok": True}
        except Exception as e:
            raise HTTPException(503, f"redis unavailable: {e}") from e

    @app.get("/metrics", include_in_schema=False)
    async def metrics():
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    # ---------------------------------------------------------- runs
    @app.post("/v1/runs", status_code=202, response_model=RunAccepted, dependencies=[Depends(auth)])
    async def create_run(body: CreateRun, response: Response, st: RunStore = Depends(store),
                         idempotency_key: str | None = Header(default=None, max_length=128)):
        state, created = await st.create_run(body.task, body.metadata, idempotency_key, body.workflow)
        if created:
            RUNS_SUBMITTED.inc()
        response.headers["Location"] = f"/v1/runs/{state.run_id}"
        return RunAccepted(run_id=state.run_id, workflow=state.workflow, status=state.status.value, created=created)

    @app.get("/v1/runs/{run_id}", response_model=RunState, dependencies=[Depends(auth)])
    async def get_run(run_id: str, st: RunStore = Depends(store)):
        state = await st.get(run_id)
        if not state:
            raise HTTPException(404, "run not found")
        return state

    @app.get("/v1/runs/{run_id}/events", dependencies=[Depends(auth)])
    async def get_events(run_id: str, after: str = "0", st: RunStore = Depends(store)):
        return await st.events(run_id, after)

    @app.get("/v1/runs/{run_id}/stream", dependencies=[Depends(auth)])
    async def stream(run_id: str, request: Request, st: RunStore = Depends(store)):
        """Server-Sent Events: live progress without client polling."""
        if not await st.get(run_id):
            raise HTTPException(404, "run not found")

        async def gen():
            last, deadline = "0", time.time() + 900
            while time.time() < deadline and not await request.is_disconnected():
                for ev in await st.events(run_id, last, block_ms=5000):
                    last = ev["id"]
                    yield f"id: {ev['id']}\nevent: {ev['kind']}\ndata: {json.dumps(ev['data'])}\n\n"
                    if ev["kind"] in ("completed", "failed", "cancelled"):
                        return
                yield ": keep-alive\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/v1/runs/{run_id}/cancel", status_code=202, dependencies=[Depends(auth)])
    async def cancel(run_id: str, st: RunStore = Depends(store)):
        state = await st.get(run_id)
        if not state:
            raise HTTPException(404, "run not found")
        if state.status.terminal:
            raise HTTPException(409, f"run already {state.status.value}")
        await st.request_cancel(run_id)
        return {"run_id": run_id, "cancel_requested": True}

    @app.get("/v1/queue", dependencies=[Depends(auth)])
    async def queue(st: RunStore = Depends(store)):
        return {"depth": await st.queue_depth()}

    return app


app = create_app()
