from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from time import monotonic

import httpx
import pytest
from fastapi.testclient import TestClient

from sandbox.app import create_app


@pytest.mark.parametrize("service", ["order-gateway", "inventory-service", "payment-worker"])
def test_contract(service):
    client = TestClient(create_app(service))
    assert client.get("/health").json()["service"] == service
    for _ in range(3):
        assert client.post("/simulate/request").status_code == 200
    metrics = client.get("/metrics").json()
    assert metrics.keys() >= {"service", "timestamp", "qps", "p95_latency_ms", "error_rate",
                              "memory_mb", "db_pool_usage", "active_faults", "config_version"}
    assert metrics["qps"] > 0
    logs = client.get("/logs?limit=2").json()
    assert len({row["log_id"] for row in logs}) == 2
    for row in logs:
        assert datetime.fromisoformat(row["timestamp"]).tzinfo
        assert row["service"] == service and row["message"] and row["level"]
        assert isinstance(row["metadata"], dict)


@pytest.mark.parametrize("service,fault,action,code", [
    ("inventory-service", "slow_sql", "terminate_slow_queries", 200),
    ("inventory-service", "slow_sql", "tune_db_pool", 200),
    ("order-gateway", "bad_config", "rollback_config", 500),
    ("payment-worker", "downstream_timeout", "reset_worker_state", 504),
    ("payment-worker", "downstream_timeout", "enable_circuit_breaker", 504),
    ("order-gateway", "alert_storm", "clear_alert_storm", 503),
])
def test_recovery(service, fault, action, code):
    client = TestClient(create_app(service))
    def metrics():
        return client.get("/metrics").json()
    assert client.post("/simulate/request").is_success
    base = metrics()
    assert client.post("/admin/faults/inject", json={"fault": fault}).is_success
    start = monotonic()
    assert client.post("/simulate/request").status_code == code
    elapsed = monotonic() - start
    bad = metrics()
    assert bad["active_faults"] == [fault]
    if fault == "slow_sql":
        assert elapsed >= .15 and bad["db_pool_usage"] == 1 and bad["p95_latency_ms"] >= 150
    else:
        assert bad["error_rate"] == 1
    if fault == "bad_config":
        assert bad["config_version"] == "v2.4.1-bad"
    if fault == "downstream_timeout":
        assert elapsed >= .15 and bad["memory_mb"] > base["memory_mb"]
    assert any(row["level"] in ("WARN", "ERROR") and fault in row["message"]
               for row in client.get("/logs").json())
    assert client.post("/admin/remediate", json={"action_type": action}).is_success
    assert client.get("/admin/faults/status").json()["active_faults"] == []
    assert client.post("/simulate/request").is_success
    after = metrics()
    for key in ("config_version", "error_rate", "memory_mb", "db_pool_usage"):
        assert after[key] == base[key]
    assert after["p95_latency_ms"] < 150


def test_allowlist():
    client = TestClient(create_app("inventory-service"))
    for body in [{"action_type": "exec"}, {"action_type": "rollback_config", "command": "id"},
                 {"action_type": "tune_db_pool", "parameters": {"sql": "SELECT 1"}}]:
        assert client.post("/admin/remediate", json=body).status_code == 422
    assert client.post("/admin/faults/inject", json={"fault": "unknown"}).status_code == 422
    assert client.post("/admin/remediate", json={"action_type": "rollback_config"}).status_code == 409


def test_cascade():
    peers = {name: TestClient(create_app(name)) for name in ["inventory-service", "payment-worker"]}
    def dispatch(req):
        return peers[req.url.host].post(req.url.path, headers=req.headers)
    gateway = TestClient(create_app("order-gateway", transport=httpx.MockTransport(dispatch)))
    worker = peers["payment-worker"]
    worker.post("/admin/faults/inject", json={"fault": "downstream_timeout"})
    assert gateway.post("/simulate/request").status_code == 502
    worker.post("/admin/remediate", json={"action_type": "reset_worker_state"})
    assert gateway.post("/simulate/request").is_success
    gateway.post("/admin/faults/inject", json={"fault": "alert_storm"})
    assert gateway.post("/simulate/request").status_code == 503
    for peer in peers.values():
        assert peer.get("/metrics").json()["error_rate"] > 0
        assert len([r for r in peer.get("/logs").json() if "alert_storm" in r["message"]]) >= 3
    gateway.post("/admin/remediate", json={"action_type": "clear_alert_storm"})
    assert gateway.post("/simulate/request").is_success


def test_concurrent_requests():
    client = TestClient(create_app("payment-worker"))
    with ThreadPoolExecutor(4) as pool:
        assert all(pool.map(lambda _: client.post("/simulate/request").is_success, range(12)))
    assert len({r["log_id"] for r in client.get("/logs").json()}) >= 12


def test_change_failure_is_atomic(monkeypatch):
    import psycopg
    from sandbox.dependencies import Dependencies

    def unavailable(*args):
        raise psycopg.OperationalError("private connection detail")

    monkeypatch.setattr(Dependencies, "change", unavailable)
    client = TestClient(create_app("order-gateway"))
    response = client.post("/admin/faults/inject", json={"fault": "bad_config"})
    assert response.status_code == 503
    assert "private" not in response.text
    assert client.get("/metrics").json()["config_version"] == "v2.4.0"


def test_storm_bursts_share_request_id():
    peers = {name: TestClient(create_app(name)) for name in ["inventory-service", "payment-worker"]}
    def dispatch(req):
        return peers[req.url.host].post(req.url.path, headers=req.headers)
    gateway = TestClient(create_app("order-gateway", transport=httpx.MockTransport(dispatch)))
    gateway.post("/admin/faults/inject", json={"fault": "alert_storm"})
    rid = gateway.post("/simulate/request").json()["request_id"]
    for peer in peers.values():
        logs = peer.get("/logs").json()
        assert sum(row["metadata"].get("status") == 503 for row in logs) == 3
        assert all(row["metadata"]["request_id"] == rid for row in logs)
        assert peer.get("/metrics").json()["qps"] == .3


def test_admin_and_atomic_instance(monkeypatch):
    monkeypatch.setenv("SANDBOX_ADMIN_TOKEN", "fixture")
    with TestClient(create_app("order-gateway")) as c:
        inject = "/admin/faults/inject"
        fix = "/admin/remediate"
        status = "/admin/faults/status"
        for method, path in [("GET",status),("POST",inject),("POST",fix)]:
            for headers in [{},{"X-Admin-Token":"wrong"}]:
                assert c.request(method,path,headers=headers).status_code == 401
        c.headers["X-Admin-Token"] = "fixture"
        payload = {"fault":"bad_config"}
        first = c.post(inject,json=payload).json()["fault_instance_id"]
        assert first and c.get(status).json()["fault_instance_id"] == first
        body = dict(action_type="rollback_config",fault_instance_id=first,execution_key="once")
        assert c.post(fix,json=body).is_success
        assert c.post(fix,json=body).is_success
        second = c.post(inject,json=payload).json()["fault_instance_id"]
        assert second != first
        assert c.post(fix,json=body).status_code == 409
        assert c.get("/metrics").json()["fault_instance_id"] == second


def test_standalone_gateway_has_no_downstream_evidence():
    with TestClient(create_app("order-gateway")) as client:
        order = client.post("/simulate/request").json()
    assert order["downstream_calls"] == []
    assert order["downstream_verified"] is False


def test_gateway_order_evidence():
    peers = []

    def dispatch(request):
        peers.append(request.url.host)
        return httpx.Response(200)

    client = TestClient(create_app("order-gateway", transport=httpx.MockTransport(dispatch)))
    order = client.post("/simulate/request").json()
    assert order["downstream_calls"] == peers == ["inventory-service", "payment-worker"]
    assert order["downstream_verified"] is True
    assert order["active_faults"] == []
    peers.clear()
    client.post("/admin/faults/inject", json={"fault": "slow_sql"})
    response = client.post("/simulate/request")
    assert response.status_code == 200
    assert response.json()["active_faults"] == ["slow_sql"]
    assert response.json()["downstream_calls"] == peers == []
    assert response.json()["downstream_verified"] is False


def test_expected_service_before_mutation():
    client = TestClient(create_app("inventory-service"))
    inject = "/admin/faults/inject"
    wrong = {"expected_service": "payment-worker"}
    assert client.post(inject, json=dict(wrong, fault="slow_sql")).status_code == 409
    result = client.post(inject, json={"fault": "slow_sql"}).json()
    assert result["service"] == "inventory-service"
    action = {"action_type": "tune_db_pool"}
    assert client.post("/admin/remediate", json=dict(action, **wrong)).status_code == 409
    assert client.get("/metrics").json()["active_faults"] == ["slow_sql"]
    assert client.post("/admin/remediate", json=action).json()["service"] == "inventory-service"
