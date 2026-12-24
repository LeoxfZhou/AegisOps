import asyncio
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from threading import Event, Thread
from typing import Literal

import httpx
import psycopg
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, ConfigDict

from .config import Settings
from .db import PostgresRepository
from .detector import TARGETS, Fleet
from .graph import Conflict, Decision, Engine
from .llm_router import OpenAIClient, Router


class Injection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fault: Literal["slow_sql", "bad_config", "downstream_timeout", "alert_storm"]
    target_service: (
        Literal["order-gateway", "inventory-service", "payment-worker"] | None
    ) = None
    detect: bool = True


@contextmanager
def runtime(engine):
    if engine:
        yield engine, 0
        return
    cfg = Settings()
    with (
        ConnectionPool(
            cfg.dsn(),
            min_size=1,
            max_size=10,
            kwargs={
                "autocommit": True,
                "row_factory": dict_row,
                "prepare_threshold": None,
            },
        ) as pool,
        httpx.Client(trust_env=False, timeout=10) as http,
        httpx.Client(trust_env=not cfg.aegisops_offline_mode, timeout=10) as llm_http,
    ):
        repo = PostgresRepository(pool)
        if cfg.memory_saver:
            saver = MemorySaver()
        else:
            saver = PostgresSaver(pool)
            saver.setup()
        yield (
            Engine(
                repo,
                Fleet(cfg.urls(), http, cfg.sandbox_admin_token.get_secret_value()),
                Router(cfg, OpenAIClient(cfg, llm_http)),
                saver,
            ),
            cfg.poll_seconds,
        )


def create_app(engine=None):
    def scan():
        e = app.state.engine
        if e.router.cfg.aegisops_offline_mode:
            return []
        try:
            return e.detector.scan()
        finally:
            # Earlier inserts may already have committed when a later one fails.
            e.dispatch_open(app.state.workers)

    @asynccontextmanager
    async def lifespan(app):
        stop = Event()
        with runtime(engine) as (e, interval), ThreadPoolExecutor(4) as workers:
            app.state.engine = e
            app.state.workers = workers
            if e.router.cfg.aegisops_offline_mode:
                interval = 0
            else:
                await asyncio.to_thread(e.recover_inflight)

            def monitor():
                while interval > 0 and not stop.wait(interval):
                    try:
                        scan()
                    except (
                        httpx.HTTPError,
                        psycopg.Error,
                        KeyError,
                        ValueError,
                        TimeoutError,
                    ) as exc:
                        logging.getLogger(__name__).warning(
                            "Scan failed (%s)", type(exc).__name__
                        )

            thread = Thread(target=monitor, daemon=True)
            thread.start()
            try:
                yield
            finally:
                stop.set()
                thread.join()

    app = FastAPI(title="AegisOps", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:3000"],
        allow_methods=["GET", "POST"],
        allow_headers=["*"],
    )

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/api/overview")
    def overview():
        e = app.state.engine
        return {
            "services": {k: v.get("metrics", v) for k, v in e.fleet.snapshot().items()},
            "topology": e.repo.topology(),
            "incidents": [x for x in e.repo.incidents() if x["status"] != "resolved"],
        }

    @app.post("/api/faults/inject")
    def inject(body: Injection):
        e = app.state.engine
        service = body.target_service or TARGETS[body.fault]
        try:
            # Keep the background poller from consuming the injection before its probe.
            with e.detector.lock:
                status = e.fleet.inject(service, body.fault)
                ids = []
                if body.detect:
                    e.fleet.probe("order-gateway")
                    ids = scan()
            return dict(target_service=service, incident_ids=ids, **status)
        except (httpx.HTTPError, ValueError) as exc:
            code = (
                409
                if isinstance(exc, httpx.HTTPStatusError)
                and exc.response.status_code == 409
                else 502
            )
            raise HTTPException(code, "Sandbox request failed") from None

    @app.get("/api/incidents")
    def incidents():
        return app.state.engine.repo.incidents()

    @app.get("/api/incidents/{incident_id}")
    def detail(incident_id: int):
        item = app.state.engine.repo.detail(incident_id)
        if not item:
            raise HTTPException(404, "Unknown incident")
        return item

    @app.get("/api/incidents/{incident_id}/stream")
    async def stream(
        request: Request, incident_id: int, last_event_id: int = Header(0)
    ):
        initial = await asyncio.to_thread(detail, incident_id)

        async def events():
            cursor = last_event_id
            item = initial
            while not await request.is_disconnected():
                for row in item["traces"]:
                    if row["id"] > cursor:
                        cursor = row["id"]
                        yield f"id: {cursor}\nevent: trace\ndata: {json.dumps(jsonable_encoder(row))}\n\n"
                if item["status"] in (
                    "pending_approval",
                    "resolved",
                    "escalated",
                    "advisory",
                ):
                    yield (
                        "event: status\ndata: "
                        + json.dumps({"status": item["status"]})
                        + "\n\n"
                    )
                    return
                await asyncio.sleep(0.15)
                item = await asyncio.to_thread(detail, incident_id)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/incidents/{incident_id}/approve")
    def approve(incident_id: int, body: Decision):
        if app.state.engine.router.cfg.aegisops_offline_mode:
            raise HTTPException(409, "Approval disabled in offline mode")
        item = detail(incident_id)
        if not item["pending_approval"]:
            if any(a.get("decision") for a in item["remediation_actions"]):
                raise HTTPException(409, "Approval already handled")
            raise HTTPException(409, "Not pending approval")
        try:
            if app.state.engine.resume(incident_id, body.model_dump()) is False:
                raise HTTPException(409, "Fault instance changed")
        except Conflict:
            raise HTTPException(409, "Approval already handled") from None
        except ValueError:
            raise HTTPException(422, "Invalid plan") from None
        return detail(incident_id)

    @app.get("/api/knowledge")
    def knowledge(q: str = ""):
        repo = app.state.engine.repo
        return repo.search(q) if q else repo.docs()

    return app


app = create_app()
