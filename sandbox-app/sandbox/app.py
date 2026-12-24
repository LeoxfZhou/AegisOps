import os
from secrets import compare_digest
from collections import deque
from datetime import datetime, timezone
from math import ceil
from threading import RLock, Semaphore
from time import monotonic, sleep
from typing import Literal
from uuid import UUID, uuid4

import psycopg
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from redis.exceptions import RedisError

from .dependencies import Dependencies


class Injection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_service: str | None = None
    fault: Literal["slow_sql", "bad_config", "downstream_timeout", "alert_storm"]


class Remediation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_service: str | None = None
    fault_instance_id: str | None = None
    execution_key: str | None = None
    action_type: Literal["terminate_slow_queries", "tune_db_pool", "rollback_config",
                         "enable_circuit_breaker", "reset_worker_state", "clear_alert_storm"]


TARGET = {
    "terminate_slow_queries": "slow_sql", "tune_db_pool": "slow_sql",
    "rollback_config": "bad_config", "enable_circuit_breaker": "downstream_timeout",
    "reset_worker_state": "downstream_timeout", "clear_alert_storm": "alert_storm",
}


def now():
    return datetime.now(timezone.utc).isoformat()


def create_app(service, *, live=False, transport=None):
    if service not in ("order-gateway", "inventory-service", "payment-worker"):
        raise ValueError("Invalid SERVICE_NAME")
    app = FastAPI(title=service)
    token = os.getenv("SANDBOX_ADMIN_TOKEN", "")

    def authorize(x_admin_token: str = Header("")):
        if token and not compare_digest(token.encode(), x_admin_token.encode()):
            raise HTTPException(401, "Unauthorized")

    admin = APIRouter(prefix="/admin", dependencies=[Depends(authorize)])
    deps = Dependencies(live, transport)
    lock = RLock()
    slot = Semaphore(1)
    logs = deque(maxlen=1000)
    samples = deque(maxlen=4096)
    fault = None
    instance = None
    last_execution = None
    breaker = False
    backlog = bytearray()
    generation = 0

    def version():
        return "v2.4.1-bad" if fault == "bad_config" else "v2.4.0"

    def log(level, message, **metadata):
        with lock:
            logs.append(dict(log_id=str(uuid4()), timestamp=now(), level=level,
                             service=service, message=message, metadata=metadata))

    @app.get("/health")
    def health():
        return {"service": service, "status": "ok"}

    @app.get("/logs")
    def recent(limit: int = Query(50, ge=1, le=1000)):
        with lock:
            return list(logs)[-limit:]

    @admin.get("/faults/status")
    def status():
        with lock:
            return dict(service=service, fault_instance_id=instance, active_faults=[fault] if fault else [], config_version=version(),
                        circuit_breaker=breaker)

    @app.get("/metrics")
    def metrics():
        with lock:
            cutoff = monotonic() - 10
            while samples and samples[0][0] < cutoff:
                samples.popleft()
            count = len(samples)
            times = sorted(s[1] for s in samples)
            return dict(timestamp=now(), qps=count / 10,
                        p95_latency_ms=round(times[ceil(count * .95)-1], 3) if count else 0,
                        error_rate=sum(s[2] >= 400 for s in samples) / (count or 1),
                        memory_mb=32 + len(backlog) / 1048576,
                        db_pool_usage=max((s[3] for s in samples), default=0), **status())

    def transition(new, action=None):
        nonlocal fault, instance, generation, backlog, breaker
        if "bad_config" in (new, fault):
            target = "v2.4.1-bad" if new else "v2.4.0"
            try:
                deps.change(service, target, version())
            except psycopg.Error:
                log("ERROR", "change_events persistence failed")
                raise HTTPException(503, "Change unavailable") from None
            log("INFO", "change_events", previous=version(), version=target)
        instance = str(uuid4()) if new else None
        fault = new
        breaker = action == "enable_circuit_breaker"
        backlog = bytearray(16 * 1048576 if new == "downstream_timeout" else 0)
        # In-flight requests from the previous configuration must not pollute recovery.
        generation += 1
        samples.clear()
        log("WARN" if new else "INFO", new or action)
        return status()

    def check_target(body):
        if body.expected_service is not None and body.expected_service != service:
            raise HTTPException(409, "Service mismatch")

    @admin.post("/faults/inject")
    def inject(body: Injection):
        with lock:
            check_target(body)
            if fault:
                raise HTTPException(409, "Resolve the current fault first")
            return transition(body.fault)

    @admin.post("/remediate")
    def remediate(body: Remediation):
        nonlocal last_execution
        with lock:
            check_target(body)
            # Only acknowledge an exact replay while the same recovery is still current.
            if body.execution_key and body == last_execution and fault is None:
                return status()
            if (body.fault_instance_id is not None or body.execution_key or token) and (
                not instance or body.fault_instance_id != instance
            ):
                raise HTTPException(409, "Fault instance changed")
            if TARGET[body.action_type] != fault:
                raise HTTPException(409, "Action does not match active fault")
            result = transition(None, body.action_type)
            last_execution = body
            return result

    app.include_router(admin)

    def business(current, bypass, rid, storm, calls):
        if current == "bad_config":
            return 500, "bad_config invalid route"
        if current == "slow_sql":
            with slot:
                deps.query(True)
            return 200, "slow_sql query slot saturated"
        if current == "downstream_timeout":
            if deps.cache:
                deps.cache.ping()
            sleep(.2)
            return 504, "downstream_timeout Redis deadline exceeded"
        if service == "order-gateway":
            for _ in range(3 if storm else 1):
                for peer in ("inventory-service", "payment-worker"):
                    if deps.call(peer, rid, storm):
                        calls.append(peer)
            if deps.downstream_enabled and not storm and len(calls) != 2:
                return 502, "downstream request failed"
        elif service == "inventory-service":
            with slot:
                deps.query(False)
        elif deps.cache and not bypass:
            deps.cache.ping()
        if storm:
            return 503, "alert_storm correlated failure"
        return 200, "circuit open: cache bypassed" if bypass else "request completed"

    @app.post("/simulate/request")
    def simulate(x_request_id: UUID | None = Header(None), x_storm: bool = Header(False)):
        rid = str(x_request_id or uuid4())
        with lock:
            epoch, current, bypass = generation, fault, breaker
        storm = current == "alert_storm" or x_storm
        calls = []
        start = monotonic()
        try:
            code, message = business(current, bypass, rid, storm, calls)
        except (psycopg.Error, RedisError):
            code, message = 503, "dependency unavailable"
        duration = (monotonic() - start) * 1000
        with lock:
            if epoch == generation:
                samples.append((monotonic(), duration, code, int(current == "slow_sql")))
            if storm:
                for signal in ("availability", "upstream", "retries"):
                    log("ERROR", "alert_storm " + signal, request_id=rid)
            level = "ERROR" if code >= 400 else "WARN" if current else "INFO"
            log(level, message, request_id=rid, status=code, latency_ms=duration)
            body = {"service": service, "request_id": rid, "message": message}
            if service == "order-gateway":
                if epoch != generation:
                    calls = []
                body.update(active_faults=status()["active_faults"],
                            downstream_calls=calls,
                            downstream_verified=code == 200 and len(calls) == 2)
        return JSONResponse(body, status_code=code)

    return app


app = create_app(os.getenv("SERVICE_NAME", "order-gateway"), live=os.getenv("LIVE_DEPS") == "1")
