import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from threading import Event

import httpx
import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import MemorySaver
from sandbox.app import create_app as sandbox

from aegisops.api import create_app
from aegisops.config import SERVICES, Settings
from aegisops.db import MemoryRepository
from aegisops.detector import Fleet
from aegisops.graph import Engine
from aegisops.llm_router import Router
from aegisops.rag import rrf, topology

GW, INV, PAY = SERVICES
STORM = {
    "target_service": GW,
    "action_type": "clear_alert_storm",
    "parameters": {},
    "risk_level": "low",
    "rollback_plan": "Restore previous simulation",
}
EDGES = [{"source_service": GW, "target_service": x} for x in (INV, PAY)]


class Model:
    invalid = 0
    plan = STORM

    def complete(self, model, node, data):
        if node == "triage":
            result = {"severity": "P1"}
        elif node == "critic":
            ref = data["refs"][0] if self.invalid <= 0 else "log_id:invented"
            self.invalid -= 1
            result = {"claims": [{"statement": "storm", "evidence_refs": [ref]}]}
        else:
            result = self.plan
        return result, 100, 25


@pytest.fixture
def rig():
    return make_rig()


def make_rig(*, standalone=False):
    apps = {}
    calls = []

    def dispatch(req):
        calls.append((req.url.host, req.url.path, req.content))
        if req.url.host not in apps:
            raise httpx.ConnectError("service unavailable", request=req)
        response = apps[req.url.host].request(
            req.method,
            req.url.raw_path.decode(),
            content=req.content,
            headers=dict(req.headers),
        )
        return httpx.Response(response.status_code, json=response.json())

    transport = httpx.MockTransport(dispatch)
    if standalone:
        apps.update({name: TestClient(sandbox(name)) for name in (GW, INV)})
    else:
        for name in SERVICES:
            apps[name] = TestClient(sandbox(name, transport=transport))
    fleet = Fleet(
        {s: "http://" + s for s in SERVICES}, httpx.Client(transport=transport)
    )
    repo = MemoryRepository(EDGES)
    client = Model()
    cfg = Settings.model_construct(
        fast_model="small",
        strong_model="large",
        fast_input_price=1,
        fast_output_price=2,
    )
    engine = Engine(repo, fleet, Router(cfg, client), MemorySaver())
    return engine, client, calls


def storm(e):
    e.fleet.inject(GW, "alert_storm")
    e.fleet.probe(GW)
    return e.detector.scan()[0]


def test_storm_concurrency(rig):
    e, _, _ = rig
    e.fleet.inject(GW, "alert_storm")
    e.fleet.probe(GW)
    with ThreadPoolExecutor(3) as pool:
        assert sum(map(len, pool.map(lambda _: e.detector.scan(), range(3)))) == 1
    item = e.repo.detail(1)
    assert item["service_name"] == GW
    assert {a["service_name"] for a in item["alerts"]} == set(SERVICES)
    assert e.detector.scan() == []


def test_rank_and_topology():
    assert rrf(["x", "both"], ["y", "both"]) == ["both", "x", "y"]
    repo = MemoryRepository(EDGES)
    for i, term in enumerate(["cache", "slow_sql", "slow_sql latency"]):
        repo.add_doc(
            {
                "doc_id": str(i),
                "title": term,
                "service_name": INV,
                "doc_type": "runbook",
                "content": term,
            }
        )
    assert repo.search("slow_sql")[0]["doc_id"] == "1"
    assert topology(EDGES, INV)["upstream"] == [GW]
    assert set(topology(EDGES, GW)["downstream"]) == {INV, PAY}


@pytest.mark.parametrize("bad,expected", [(1, "pending_approval"), (3, "escalated")])
def test_evidence_bound(rig, bad, expected):
    e, m, _ = rig
    m.invalid = bad
    e.start(storm(e))
    item = e.repo.detail(1)
    assert item["status"] == expected
    assert [t["node_name"] for t in item["traces"]].count("investigate_node") == 2
    assert "invented" not in str(item)
    if bad == 3:
        assert not item["remediation_actions"]


@pytest.mark.parametrize("decision", ["approve", "modify", "reject"])
def test_human_gate(rig, decision):
    e, _, calls = rig
    e.start(storm(e))
    assert e.graph.get_state(e.config(1)).interrupts
    assert not any("remediate" in p for _, p, _ in calls)
    body = {"decision": decision}
    if decision == "modify":
        body["plan"] = dict(STORM, rollback_plan="Changed")
    e.resume(1, body)
    assert not e.graph.get_state(e.config(1)).interrupts
    detail = e.repo.detail(1)
    assert detail["status"] == ("escalated" if decision == "reject" else "resolved")
    actions = [json.loads(b) for _, p, b in calls if "remediate" in p]
    assert actions == (
        []
        if decision == "reject"
        else [
            {
                "action_type": "clear_alert_storm",
                "expected_service": GW,
                "fault_instance_id": detail["alerts"][0]["payload"]["metrics"][
                    "fault_instance_id"
                ],
                "execution_key": detail["remediation_actions"][0]["execution_key"],
            }
        ]
    )
    if decision == "modify":
        assert "Changed" in str(detail["remediation_actions"])
    assert len(e.repo.docs()) == int(decision != "reject")
    if decision != "reject":
        assert e.repo.docs()[0]["doc_type"] == "postmortem"
        assert e.detector.scan() == []
        e.start(storm(e))
        assert len(e.repo.incidents()) == 2


def test_routes(rig):
    e, _, _ = rig
    with TestClient(create_app(e)) as c:
        assert c.get("/health").status_code == 200
        assert len(c.get("/api/overview").json()["services"]) == 3
        assert c.post("/api/faults/inject", json={"fault": "alert_storm"}).json()[
            "incident_ids"
        ] == [1]
        path = "/api/incidents/1"
        stream = c.get(path + "/stream")
        assert stream.headers["content-type"].startswith("text/event-stream")
        rows = [
            json.loads(x[6:])
            for x in stream.text.splitlines()
            if x.startswith("data: ")
        ]
        models = [r for r in rows if r.get("model_name")]
        assert [r["model_name"] for r in models] == ["small", "small", "large"]
        assert models[0]["estimated_cost_usd"] == pytest.approx(0.00015)
        assert c.get(path).json()["evidence_refs"]
        assert len(c.get("/api/incidents").json()) == 1
        assert (
            c.post(
                path + "/approve",
                json={"decision": "modify", "plan": dict(STORM, action_type="shell")},
            ).status_code
            == 422
        )
        assert (
            c.post(path + "/approve", json={"decision": "approve"}).json()["status"]
            == "resolved"
        )
        assert (
            c.post(path + "/approve", json={"decision": "approve"}).status_code == 409
        )
        assert c.get("/api/knowledge").json()[0]["doc_type"] == "postmortem"


@pytest.mark.parametrize(
    "service,fault,action",
    [
        (INV, "slow_sql", "terminate_slow_queries"),
        (PAY, "downstream_timeout", "reset_worker_state"),
        (GW, "bad_config", "rollback_config"),
    ],
)
def test_other_scenarios(rig, service, fault, action):
    e, model, _ = rig
    model.plan = dict(STORM, target_service=service, action_type=action)
    e.fleet.inject(service, fault)
    e.fleet.probe(GW)
    assert e.detector.scan() == [1]
    e.start(1)
    e.resume(1, {"decision": "approve"})
    assert e.repo.detail(1)["status"] == "resolved"
    assert e.detector.scan() == []


def test_stale_approval(rig):
    e, _, calls = rig
    e.start(storm(e))
    e.fleet.remediate(
        GW,
        "clear_alert_storm",
        e.fleet.read(GW)["metrics"]["fault_instance_id"],
        "manual",
    )
    e.fleet.inject(GW, "alert_storm")
    e.resume(1, {"decision": "approve"})
    assert e.repo.detail(1)["status"] == "escalated"
    assert len([1 for _, p, _ in calls if "remediate" in p]) == 1
    assert not e.repo.docs()


def test_recovery_failure(rig, monkeypatch):
    e, _, _ = rig
    e.start(storm(e))
    monkeypatch.setattr(e.fleet, "probe", lambda s: False)
    e.resume(1, {"decision": "approve"})
    assert e.repo.detail(1)["status"] == "escalated"
    assert not e.repo.docs()


def test_concurrent_approval(rig):
    from aegisops.graph import Conflict

    e, _, calls = rig
    e.start(storm(e))

    def approve(_):
        try:
            e.resume(1, {"decision": "approve"})
            return True
        except Conflict:
            return False

    with ThreadPoolExecutor(3) as pool:
        assert sum(pool.map(approve, range(3))) == 1
    assert len([1 for _, p, _ in calls if "remediate" in p]) == 1


def test_openai_wire():
    from aegisops.llm_router import OpenAIClient

    def handler(req):
        assert str(req.url) == "http://127.0.0.1:11434/v1/chat/completions"
        assert "authorization" not in req.headers
        assert json.loads(req.content)["model"] == "small"
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": '{"severity":"P2"}'}}],
                "usage": {"prompt_tokens": 13, "completion_tokens": 7},
            },
        )

    cfg = Settings.model_construct(fast_model="small")
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        result, stats = Router(cfg, OpenAIClient(cfg, http)).call("triage", {})
        assert result == {"severity": "P2"}
        assert (stats["prompt_tokens"], stats["completion_tokens"]) == (13, 7)


def test_spikes():
    from aegisops.detector import signals

    baseline = {
        "p95_latency_ms": 15,
        "error_rate": 0,
        "db_pool_usage": 0,
        "memory_mb": 32,
    }
    assert signals(dict(baseline, p95_latency_ms=90), [baseline] * 3) == [
        "p95_latency_ms"
    ]
    assert (
        len(
            signals(
                {
                    "p95_latency_ms": 170,
                    "error_rate": 0.2,
                    "db_pool_usage": 1,
                    "memory_mb": 48,
                }
            )
        )
        == 4
    )


def test_mixed_claims_fail_closed(rig, monkeypatch):
    e, model, _ = rig
    complete = model.complete

    def mixed(name, node, data):
        result, p, c = complete(name, node, data)
        if node == "critic":
            result["claims"].append({"statement": "unverified", "evidence_refs": []})
        return result, p, c

    monkeypatch.setattr(model, "complete", mixed)
    e.start(storm(e))
    assert e.repo.detail(1)["status"] == "escalated"
    assert e.repo.detail(1)["root_cause"] is None


def test_resume_on_recompiled_graph(rig):
    e, _, _ = rig
    e.start(storm(e))
    restored = Engine(e.repo, e.fleet, e.router, e.graph.checkpointer)
    restored.resume(1, {"decision": "approve"})
    assert restored.repo.detail(1)["status"] == "resolved"


def test_invalid_model_plan(rig):
    e, model, calls = rig
    model.plan = dict(STORM, target_service=PAY)
    e.start(storm(e))
    assert e.repo.detail(1)["status"] == "escalated"
    assert not e.repo.detail(1)["remediation_actions"]
    assert not any("remediate" in p for _, p, _ in calls)


def restart(e, saver=None):
    return Engine(e.repo, e.fleet, e.router, saver or e.graph.checkpointer)


def test_log_eviction(rig):
    e, model, _ = rig
    model.plan = dict(STORM, action_type="rollback_config")
    e.fleet.inject(GW, "bad_config")
    e.start(e.detector.scan()[0])
    for _ in range(251):
        e.fleet.http.post(
            "http://order-gateway/simulate/request", headers={"X-Storm": "true"}
        )
    sample = e.fleet.read(GW)
    assert len(sample["logs"]) == 1000
    assert not any(x["message"] == "bad_config" for x in sample["logs"])
    restored = restart(e)
    assert restored.detector.scan() == []
    restored.resume(1, {"decision": "approve"})
    assert e.repo.detail(1)["status"] == "resolved"


@pytest.mark.parametrize("decision", ["modify", "approve", "reject"])
def test_claim_restart(rig, monkeypatch, decision):
    e, _, calls = rig
    e.start(storm(e))
    body = {"decision": decision, "approved_by": "operator-7"}
    if decision == "modify":
        body["plan"] = dict(STORM, rollback_plan="replacement")

    def crash(*args):
        raise SystemExit

    monkeypatch.setattr(e, "invoke", crash)
    with pytest.raises(SystemExit):
        e.resume(1, body)
    action = e.repo.detail(1)["remediation_actions"][0]
    assert action["approved_by"] == "operator-7"
    assert action["decision"] == decision
    assert action["modified_plan"] == body.get("plan")
    restored = restart(e)
    restored.recover_inflight()
    restored.recover_inflight()
    assert e.repo.detail(1)["status"] == (
        "escalated" if decision == "reject" else "resolved"
    )
    requests = [json.loads(b) for _, p, b in calls if p.endswith("/remediate")]
    assert len(requests) == int(decision != "reject")
    if requests:
        assert requests[0]["execution_key"] == action["execution_key"]
        assert restored.graph.get_state(e.config(1)).values["plan"] == body.get(
            "plan", STORM
        )


def test_startup_dispatch(rig):
    e, _, _ = rig
    storm(e)
    with TestClient(create_app(restart(e))) as c:
        assert "pending_approval" in c.get("/api/incidents/1/stream").text


def test_missing_checkpoint(rig):
    e, _, _ = rig
    e.start(storm(e))
    restart(e, MemorySaver()).recover_inflight()
    item = e.repo.detail(1)
    assert item["status"] == "escalated"
    assert "checkpoint" in item["traces"][-1]["node_name"]


def test_failed_dispatch(rig, monkeypatch):
    e, _, _ = rig

    def broken(i):
        raise ArithmeticError("private")

    monkeypatch.setattr(e, "start", broken)
    with TestClient(create_app(e)) as c:
        assert c.post("/api/faults/inject", json={"fault": "alert_storm"}).is_success
    item = e.repo.detail(1)
    assert item["status"] == "escalated"
    assert "private" not in str(item)


def test_admin_header():
    seen = []

    def handle(request):
        seen.append(request.headers.get("X-Admin-Token"))
        return httpx.Response(200, json={"service": GW})

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        fleet = Fleet({GW: "http://gateway"}, http, "test-token")
        fleet.inject(GW, "bad_config")
        fleet.remediate(GW, "rollback_config", "instance", "key")
        fleet.read(GW)
    assert seen == [None, None, "test-token", None, None, "test-token", None, None]


@pytest.mark.parametrize(
    "key",
    ["fixture-MARK\ninvalid", "fixture-MARK\x7f", "fixture-MARK 空", "fixture-MARK"],
)
def test_checkpoint_secret(rig, key):
    from pydantic import SecretStr

    from aegisops.llm_router import OpenAIClient

    e, _, _ = rig
    sent = []

    def handler(req):
        sent.append(True)
        raise httpx.LocalProtocolError("fixture-MARK")

    cfg = Settings.model_construct(
        llm_base_url="https://test.invalid", llm_api_key=SecretStr(key)
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        e.router = Router(cfg, OpenAIClient(cfg, http))
        e.start(storm(e))
    saver = e.graph.checkpointer
    assert saver.writes
    assert "fixture-MARK" not in repr((saver.storage, saver.writes, saver.blobs))
    assert e.repo.detail(1)["status"] == "escalated"
    assert sent == ([True] if key == "fixture-MARK" else [])


@pytest.mark.parametrize(
    "body",
    [
        [],
        {"choices": []},
        {"choices": [None]},
        {"choices": [{"message": {"content": 123}}]},
        {"choices": [{"message": {"content": "[]"}}]},
    ],
)
def test_provider_response(body):
    from aegisops.llm_router import OpenAIClient

    with (
        httpx.Client(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json=body))
        ) as http,
        pytest.raises(ValueError, match="Invalid model response"),
    ):
        OpenAIClient(Settings.model_construct(), http).complete("test", "triage", {})


def test_bad_critic_json_and_null_usage(rig):
    from aegisops.llm_router import OpenAIClient

    e, _, _ = rig

    def handler(req):
        system = json.loads(req.content)["messages"][0]["content"]
        content = '{"severity":"P1"}' if "Classify" in system else "bad json"
        return httpx.Response(
            200, json={"choices": [{"message": {"content": content}}], "usage": None}
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        e.router.client = OpenAIClient(Settings.model_construct(), http)
        e.start(storm(e))
    item = e.repo.detail(1)
    assert item["status"] == "escalated"
    assert item["traces"][0]["prompt_tokens"] == 0
    for trace in item["traces"]:
        if trace["node_name"] == "critic_node":
            assert trace["model_name"] == "small" and trace["model_tier"] == "fast"
            assert trace["usage_known"] is False and trace["estimated_cost_usd"] is None
    assert [t["node_name"] for t in item["traces"]].count("critic_node") == 2


def test_async_disconnect(rig):
    import asyncio
    from unittest.mock import AsyncMock

    e, _, _ = rig
    e.start(storm(e))
    app = create_app(e)
    app.state.engine = e
    stream = next(
        r.endpoint for r in app.routes if getattr(r, "path", "").endswith("/stream")
    )

    async def run():
        request = AsyncMock()
        request.is_disconnected.return_value = True
        response = await stream(request, 1, 0)
        assert [event async for event in response.body_iterator] == []
        request.is_disconnected.assert_awaited_once()

    asyncio.run(run())


def test_conflict_at_execution(rig, monkeypatch):
    e, _, _ = rig
    e.start(storm(e))
    original = e.fleet.remediate

    def race(service, action, instance, key):
        original(service, action, instance, "manual")
        e.fleet.inject(service, "alert_storm")
        return original(service, action, instance, key)

    monkeypatch.setattr(e.fleet, "remediate", race)
    with TestClient(create_app(e)) as c:
        assert (
            c.post("/api/incidents/1/approve", json={"decision": "approve"}).status_code
            == 409
        )
    assert e.fleet.read(GW)["metrics"]["active_faults"] == ["alert_storm"]
    assert e.repo.detail(1)["remediation_actions"][0]["approved_by"] == "local-operator"


def test_restart_after_remote_commit(rig, monkeypatch):
    e, _, calls = rig
    e.start(storm(e))

    def crash(*args):
        raise SystemExit

    with monkeypatch.context() as m:
        m.setattr(e.repo, "result", crash)
        with pytest.raises(SystemExit):
            e.resume(1, {"decision": "approve"})
    assert e.fleet.read(GW)["metrics"]["active_faults"] == []
    restart(e).recover_inflight()
    assert e.repo.detail(1)["status"] == "resolved"
    requests = [json.loads(b) for _, p, b in calls if p.endswith("/remediate")]
    assert len(requests) == 2 and requests[0] == requests[1]
    assert (
        sum(row["message"] == "clear_alert_storm" for row in e.fleet.read(GW)["logs"])
        == 1
    )


def test_restart_investigation(rig, monkeypatch):
    e, model, _ = rig
    complete = model.complete

    def interrupted(name, node, data):
        if node == "critic":
            raise SystemExit
        return complete(name, node, data)

    with monkeypatch.context() as m:
        m.setattr(model, "complete", interrupted)
        with pytest.raises(SystemExit):
            e.start(storm(e))
    assert e.repo.detail(1)["status"] == "investigating"
    restart(e).recover_inflight()
    item = e.repo.detail(1)
    assert item["status"] == "pending_approval"
    assert len(item["remediation_actions"]) == 1
    assert sum(t["node_name"] == "triage_node" for t in item["traces"]) == 1


def test_restart_after_gate_writes_before_checkpoint(rig, monkeypatch):
    e, _, calls = rig
    e.start(storm(e))

    def crash(*args):
        raise SystemExit

    with monkeypatch.context() as m:
        m.setattr(e.graph, "interrupt_before_nodes", ["execute_and_verify_node"])
        m.setattr(e.graph.checkpointer, "put", crash)
        with pytest.raises(SystemExit):
            e.resume(1, {"decision": "approve"})

    restored = restart(e)
    snap = restored.graph.get_state(e.config(1))
    assert not snap.next
    (gate,) = snap.tasks
    assert gate.name == "approval_gate" and gate.result["decision"] == "approve"
    assert (
        gate.result["execution_key"]
        == e.repo.detail(1)["remediation_actions"][0]["execution_key"]
    )
    assert not any(p.endswith("/remediate") for _, p, _ in calls)
    restored.recover_inflight()
    restored.recover_inflight()
    item = e.repo.detail(1)
    assert item["status"] == "resolved"
    assert [
        json.loads(b)["execution_key"] for _, p, b in calls if p.endswith("/remediate")
    ] == [item["remediation_actions"][0]["execution_key"]]


def test_poll_recovers_partial_scan_once_without_restart(rig, monkeypatch):
    e, _, _ = rig
    create, start = e.repo.create, e.start
    attempts, started = [], []
    rescanned, release = Event(), Event()

    def flaky_create(key, service, alerts):
        attempts.append(service)
        if len(attempts) == 2:
            assert e.repo.detail(1)["status"] == "open"
            raise TimeoutError("temporary write failure")
        if len(attempts) >= 6:
            rescanned.set()
        return create(key, service, alerts)

    def delayed_start(i):
        started.append(i)
        if i == 1:
            assert release.wait(10)
        start(i)

    monkeypatch.setattr(e.repo, "create", flaky_create)
    monkeypatch.setattr(e, "start", delayed_start)
    monkeypatch.setattr("aegisops.api.runtime", lambda _: nullcontext((e, 0.02)))
    with TestClient(create_app(e)):
        with e.detector.lock:
            e.fleet.inject(GW, "alert_storm")
            e.fleet.inject(INV, "slow_sql")
            e.fleet.probe(GW)
        try:
            assert rescanned.wait(5)
            assert e.repo.detail(1)["status"] == "open"
        finally:
            release.set()
    assert attempts[:2] == [GW, INV]
    assert started.count(1) == 1
    assert e.repo.detail(1)["status"] == "pending_approval"


def test_unreachable_peer_preserves_scan_overview_and_approval(rig, monkeypatch):
    e, _, _ = rig
    read = e.fleet.read

    def unavailable(s):
        if s == PAY:
            raise httpx.ReadTimeout("private diagnostic")
        return read(s)

    monkeypatch.setattr(e.fleet, "read", unavailable)
    with TestClient(create_app(e)) as c:
        e.fleet.inject(GW, "bad_config")
        overview = c.get("/api/overview").json()
        assert overview["services"][PAY] == {"status": "unreachable"}
        assert overview["services"][GW]["active_faults"] == ["bad_config"]
        assert overview["services"][INV]["service"] == INV
        assert overview["topology"] == EDGES
        e.router.client.plan = dict(STORM, action_type="rollback_config")
        e.start(e.detector.scan()[0])
        assert c.get("/api/overview").json()["incidents"][0]["id"] == 1
        assert "pending_approval" in c.get("/api/incidents/1/stream").text
        assert (
            c.post("/api/incidents/1/approve", json={"decision": "approve"}).json()[
                "status"
            ]
            == "resolved"
        )


@pytest.mark.parametrize(
    "target,fault,action",
    [
        (INV, "slow_sql", "terminate_slow_queries"),
        (PAY, "downstream_timeout", "reset_worker_state"),
    ],
)
@pytest.mark.parametrize("failure", [None, "health", "order"])
def test_gateway_verification(rig, target, fault, action, failure, monkeypatch):
    e, model, calls = rig
    model.plan = dict(STORM, target_service=target, action_type=action)
    e.fleet.inject(target, fault)
    e.fleet.probe(GW)
    assert e.detector.scan() == [1]
    e.start(1)
    if failure == "order":
        e.fleet.inject(GW, "bad_config")
    if failure == "health":
        get = e.fleet.http.get

        def unhealthy(url):
            if url == "http://" + GW + "/health":
                return httpx.Response(200, json={"service": GW, "status": "down"})
            return get(url)

        monkeypatch.setattr(e.fleet.http, "get", unhealthy)
    calls.clear()
    e.resume(1, {"decision": "approve"})
    item = e.repo.detail(1)
    assert item["status"] == ("escalated" if failure else "resolved")
    assert len(e.repo.docs()) == int(not failure)
    result = item["remediation_actions"][0]["execution_result"]
    assert result["verified"] is (failure is None)
    assert result["upstream"]["health"] is (failure != "health")
    assert result["upstream"]["order"] is (failure != "order")
    assert (GW, "/simulate/request", b"") in calls
    if not failure:
        assert (GW, "/health", b"") in calls
        assert json.loads(e.repo.docs()[0]["content"])["upstream"]["service"] == GW


@pytest.mark.parametrize("bad", [0, 2])
def test_threshold_terminal(rig, bad):
    e, model, calls = rig
    model.invalid = bad
    metrics = e.fleet.read(INV)["metrics"]
    metrics["memory_mb"] = 50
    i = e.repo.create(
        "inventory-service:threshold:1",
        INV,
        [
            {
                "service_name": INV,
                "alert_type": "threshold",
                "payload": {"metrics": metrics, "signals": ["memory_mb"]},
            }
        ],
    )
    e.start(i)
    with TestClient(create_app(restart(e, MemorySaver()))) as c:
        item = c.get("/api/incidents/1").json()
        assert item["status"] == ("escalated" if bad else "advisory")
        assert not item["remediation_actions"] and not item["pending_approval"]
        assert not any("remediate" in path for _, path, _ in calls)
        nodes = [t["node_name"] for t in item["traces"]]
        assert nodes.count("critic_node") == (2 if bad else 1)
        assert "remediate_node" not in nodes
        if not bad:
            cause = item["root_cause"]
            assert cause["claims"][0]["evidence_refs"][0] in item["evidence_refs"]
            assert "memory_mb" in cause["advisory"] and INV in cause["advisory"]
            assert "advisory" in c.get("/api/incidents/1/stream").text
            assert (
                c.post(
                    "/api/incidents/1/approve", json={"decision": "approve"}
                ).status_code
                == 409
            )


@pytest.mark.parametrize(
    "usage,expected",
    [
        (None, None),
        ({"prompt_tokens": 3}, None),
        ({"prompt_tokens": 0, "completion_tokens": 0}, 0),
        ({"prompt_tokens": 10, "completion_tokens": 2}, 0.000014),
    ],
)
def test_trace_cost(rig, usage, expected):
    from aegisops.llm_router import OpenAIClient

    e, _, _ = rig

    def handler(req):
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": '{"severity":"P1"}'}}],
                "usage": usage,
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        e.router.client = OpenAIClient(Settings.model_construct(), http)
        e.start(storm(e))
    assert e.repo.detail(1)["traces"][0]["estimated_cost_usd"] == expected


def test_unpriced_strong_trace(rig):
    e, _, _ = rig
    e.start(storm(e))
    traces = e.repo.detail(1)["traces"]
    assert traces[0]["estimated_cost_usd"] == 0.00015
    assert (
        next(t for t in traces if t["node_name"] == "remediate_node")[
            "estimated_cost_usd"
        ]
        is None
    )


@pytest.mark.parametrize("legacy", [False, True])
def test_modified_action_recovery(rig, monkeypatch, legacy):
    e, model, calls = rig
    model.plan = dict(STORM, target_service=INV, action_type="terminate_slow_queries")
    e.fleet.inject(INV, "slow_sql")
    e.start(e.detector.scan()[0])
    replacement = dict(model.plan, action_type="tune_db_pool", rollback_plan="manual")
    with monkeypatch.context() as patch:
        patch.setattr(e.graph, "interrupt_before_nodes", ["execute_and_verify_node"])
        e.resume(
            1, {"decision": "modify", "approved_by": "operator-9", "plan": replacement}
        )
    row = e.repo.items[1]["remediation_actions"][0]
    if legacy:
        row.update(parameters=replacement, action_type="tune_db_pool")
        row.pop("original_plan", None)
    else:
        assert row["action_type"] == "terminate_slow_queries"
        assert row["parameters"] == row["original_plan"] == model.plan
    restart(e).recover_inflight()
    item = e.repo.detail(1)
    assert item["status"] == "resolved"
    assert item["remediation_actions"][0]["modified_plan"] == replacement
    assert item["remediation_actions"][0]["approved_by"] == "operator-9"
    assert [
        json.loads(b)["action_type"]
        for _, path, b in calls
        if path.endswith("/remediate")
    ] == ["tune_db_pool"]


def test_checkpoint_key_mismatch_blocks_write(rig, monkeypatch):
    e, _, calls = rig
    e.start(storm(e))
    monkeypatch.setattr(e.graph, "interrupt_before_nodes", ["execute_and_verify_node"])
    e.resume(1, {"decision": "approve"})
    e.repo.items[1]["remediation_actions"][0]["execution_key"] = "replaced"
    restart(e).recover_inflight()
    assert e.repo.detail(1)["status"] == "escalated"
    assert not any(path.endswith("/remediate") for _, path, _ in calls)


def test_terminal_trace_visible_and_conflict_details(rig, monkeypatch):
    e, _, _ = rig
    e.start(storm(e))
    e.fleet.remediate(
        GW,
        "clear_alert_storm",
        e.fleet.read(GW)["metrics"]["fault_instance_id"],
        "manual",
    )
    e.fleet.inject(GW, "alert_storm")
    observations = []
    update = e.repo.update

    def observe(i, status, **fields):
        update(i, status, **fields)
        if status == "escalated":
            observations.append(e.repo.detail(i)["traces"][-1]["node_name"])

    monkeypatch.setattr(e.repo, "update", observe)
    with TestClient(create_app(e)) as c:
        for detail in ("Fault instance changed", "Approval already handled"):
            response = c.post("/api/incidents/1/approve", json={"decision": "approve"})
            assert response.status_code == 409
            assert response.json()["detail"] == detail
        assert observations == ["failed_Conflict"]
        stream = c.get("/api/incidents/1/stream").text
        assert stream.index("failed_Conflict") < stream.index("event: status")


def test_documented_configuration_and_admin_forwarding():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    keys = {
        line.split("=", 1)[0]
        for line in (root / ".env.example").read_text().splitlines()
        if line and not line.startswith("#")
    }
    assert keys == {k.upper() for k in Settings.model_fields} | {
        "NEXT_PUBLIC_API_BASE_URL"
    }
    readme = (root / "README.md").read_text()
    assert "前端和评测器尚未接入" not in readme
    assert "修复只向靶机发送 action_type" not in readme
    assert (
        "SANDBOX_ADMIN_TOKEN: ${SANDBOX_ADMIN_TOKEN:-}"
        in (root / "docker-compose.yml").read_text()
    )


def test_authenticated_fleet_round_trip(monkeypatch):
    monkeypatch.setenv("SANDBOX_ADMIN_TOKEN", "local-fixture")
    with TestClient(sandbox(INV)) as client:
        for headers in ({}, {"X-Admin-Token": "invalid"}):
            assert (
                client.post(
                    "/admin/faults/inject", json={"fault": "slow_sql"}, headers=headers
                ).status_code
                == 401
            )
        fleet = Fleet({INV: "http://testserver"}, client, "local-fixture")
        instance = fleet.inject(INV, "slow_sql")["fault_instance_id"]
        assert (
            fleet.remediate(INV, "tune_db_pool", instance, "fixture-key")[
                "active_faults"
            ]
            == []
        )


def test_restart_tampered_episode(rig, monkeypatch):
    e, _, calls = rig
    e.start(storm(e))
    monkeypatch.setattr(e.graph, "interrupt_before_nodes", ["execute_and_verify_node"])
    e.resume(1, {"decision": "approve"})
    old = e.fleet.read(GW)["metrics"]["fault_instance_id"]
    e.fleet.remediate(GW, "clear_alert_storm", old, "manual")
    new = e.fleet.inject(GW, "alert_storm")["fault_instance_id"]
    e.graph.update_state(e.config(1), {"episode": new}, as_node="approval_gate")
    assert e.graph.get_state(e.config(1)).next == ("execute_and_verify_node",)
    calls.clear()
    restart(e).recover_inflight()
    assert not any(path.endswith("/remediate") for _, path, _ in calls)
    assert e.repo.detail(1)["status"] == "escalated"
    assert e.fleet.read(GW)["metrics"]["fault_instance_id"] == new


def test_gateway_slow_sql_short_circuit(rig):
    e, model, calls = rig
    model.plan = dict(STORM, target_service=INV, action_type="terminate_slow_queries")
    e.fleet.inject(INV, "slow_sql")
    e.start(e.detector.scan()[0])
    e.fleet.inject(GW, "slow_sql")
    calls.clear()
    e.resume(1, {"decision": "approve"})
    assert e.fleet.read(INV)["metrics"]["active_faults"] == []
    assert (GW, "/simulate/request", b"") in calls
    assert (PAY, "/simulate/request", b"") not in calls
    assert e.repo.detail(1)["status"] == "escalated"
    assert not e.repo.docs()


def test_standalone_gateway_cannot_verify_without_payment():
    e, model, _ = make_rig(standalone=True)
    model.plan = dict(STORM, target_service=INV, action_type="terminate_slow_queries")
    e.fleet.inject(INV, "slow_sql")
    e.start(e.detector.scan()[0])
    e.resume(1, {"decision": "approve"})
    item = e.repo.detail(1)
    result = item["remediation_actions"][0]["execution_result"]
    assert result["metrics"]["active_faults"] == []
    assert result["upstream"] == {"service": GW, "health": True, "order": False}
    assert result["verified"] is False
    assert item["status"] == "escalated" and item["resolved_at"] is None
    assert not e.repo.docs()


def test_terminal_write_rollback(rig, monkeypatch):
    e, _, _ = rig
    e.start(storm(e))
    update = e.repo.update

    def fail_resolved(i, status, **fields):
        if status == "resolved":
            raise RuntimeError("terminal write failed")
        update(i, status, **fields)

    monkeypatch.setattr(e.repo, "update", fail_resolved)
    e.resume(1, {"decision": "approve"})
    item = e.repo.detail(1)
    assert item["status"] == "escalated"
    assert not e.repo.docs()
    assert item["resolved_at"] is None
    assert item["traces"][-1]["node_name"] == "failed_RuntimeError"
    assert all(t["node_name"] != "execute_and_verify_node" for t in item["traces"])
    receipt = item["remediation_actions"][0]["execution_result"]
    assert receipt["active_faults"] == [] and "verified" not in receipt


def test_offline_client(monkeypatch):
    import os

    from aegisops.llm_router import LLMTransportError, OpenAIClient

    monkeypatch.setenv("AEGISOPS_OFFLINE_MODE", "1")
    monkeypatch.setenv("LLM_API_KEY", "fictional")
    monkeypatch.setenv("LLM_BASE_URL", "https://example.invalid")
    getitem = type(os.environ).__getitem__

    def guarded_read(env, name):
        assert name != "LLM_API_KEY"
        return getitem(env, name)

    with monkeypatch.context() as guard:
        guard.setattr(type(os.environ), "__getitem__", guarded_read)
        cfg = Settings(_env_file=None)
    sent = []
    with (
        httpx.Client(
            transport=httpx.MockTransport(
                lambda request: sent.append(request) or httpx.Response(503)
            )
        ) as http,
        pytest.raises(LLMTransportError, match="offline"),
    ):
        OpenAIClient(cfg, http).complete("test", "triage", {})
    assert not sent
    assert not cfg.llm_api_key.get_secret_value()


def test_offline_preserves_inflight(rig, monkeypatch):
    e, _, _ = rig
    monkeypatch.setenv("AEGISOPS_OFFLINE_MODE", "1")
    e.router.cfg = Settings(_env_file=None)
    storm(e)
    e.repo.create("second", INV, [])
    e.repo.update(2, "remediating")
    before = [e.repo.detail(i) for i in (1, 2)]
    with TestClient(create_app(e)) as client:
        assert client.post("/api/faults/inject", json={"fault": "slow_sql"}).is_success
    assert [e.repo.detail(i) for i in (1, 2)] == before


@pytest.mark.parametrize("corruption", ["id", "service", "fault", "root", "dedup"])
def test_restart_rejects_mismatched_identity(rig, monkeypatch, corruption):
    e, _, calls = rig
    e.start(storm(e))
    monkeypatch.setattr(e.graph, "interrupt_before_nodes", ["execute_and_verify_node"])
    e.resume(1, {"decision": "approve"})
    if corruption == "root":
        del e.repo.items[1]["alerts"][0]["payload"]["metrics"]["fault_instance_id"]
    elif corruption == "dedup":
        e.repo.items[1]["dedup_key"] = f"{GW}:alert_storm:wrong"
    else:
        changes = {"id": 2, "service": INV, "fault": "bad_config"}
        e.graph.update_state(
            e.config(1), {corruption: changes[corruption]}, as_node="approval_gate"
        )
    restart(e).recover_inflight()
    assert e.repo.detail(1)["status"] == "escalated"
    assert not any(path.endswith("/remediate") for _, path, _ in calls)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"active_faults": [], "downstream_calls": [INV]},
        {"active_faults": [], "downstream_calls": [PAY, PAY]},
        {"active_faults": ["slow_sql"], "downstream_calls": [INV, PAY]},
        {"downstream_calls": [INV, PAY]},
        {"active_faults": [], "downstream_calls": [INV, PAY]},
        {"active_faults": [], "downstream_calls": [INV, PAY], "downstream_verified": False},
        {"active_faults": ["slow_sql"], "downstream_calls": [INV, PAY], "downstream_verified": True},
        {"active_faults": [], "downstream_calls": [INV], "downstream_verified": True},
    ],
)
def test_gateway_rejects_incomplete_200(body):
    with httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json=body))
    ) as http:
        assert Fleet({GW: "http://gateway"}, http).verify_gateway()["order"] is False


@pytest.mark.parametrize(
    "model,prices,expected",
    [
        ("gpt-4o-mini", (0, 0), 0.00003),
        ("gpt-4o", (0, 0), 0.00050),
        ("gpt-4o-mini-2024-07-18", (0, 0), 0.00003),
        (" OpenAI/GPT-4O-2024-11-20 ", (9, 0), 0.00050),
        ("gpt-4.1-mini", (0, 0), 0.00008),
        ("gpt-4.1-nano", (0, 0), 0.00002),
        ("gpt-4.1", (0, 0), 0.00040),
        ("o4-mini", (0, 0), 0.00022),
        ("gpt-4o-mini", (1, 2), 0.00015),
        ("gpt-4o-mini-custom", (0, 0), None),
        ("qwen2.5:3b", (0, 0), None),
    ],
)
def test_router_prices(model, prices, expected):
    cfg = Settings.model_construct(
        fast_model=model, fast_input_price=prices[0], fast_output_price=prices[1]
    )
    _, stats = Router(cfg, Model()).call("triage", {})
    assert stats["model_name"] == model
    assert stats["estimated_cost_usd"] == expected


def test_builtin_price_requires_usage(monkeypatch):
    client = Model()
    monkeypatch.setattr(client, "complete", lambda *args: ({}, None, 25))
    cfg = Settings.model_construct(strong_model="gpt-4o")
    _, stats = Router(cfg, client).call("remediate", {})
    assert not stats["usage_known"]
    assert stats["estimated_cost_usd"] is None


def test_swapped_services_block_writes(rig):
    e, model, calls = rig
    model.plan = dict(STORM, target_service=INV, action_type="tune_db_pool")
    e.fleet.inject(INV, "slow_sql")
    e.start(e.detector.scan()[0])
    assert e.repo.detail(1)["status"] == "pending_approval"
    urls = e.fleet.urls
    urls[INV], urls[PAY] = urls[PAY], urls[INV]
    calls.clear()
    with TestClient(create_app(e)) as api:
        response = api.post("/api/faults/inject", json={"fault": "slow_sql"})
        assert response.status_code in (409, 502)
    assert "metrics" not in e.fleet.snapshot()[INV]
    e.resume(1, {"decision": "approve"})
    assert not any("/admin/" in path for _, path, _ in calls)
    assert e.repo.detail(1)["status"] == "escalated"
    assert not e.repo.docs()


def test_storm_restart(rig):
    from aegisops.detector import Detector

    e, _, _ = rig
    e.start(storm(e))
    e.resume(1, {"decision": "approve"})
    assert e.repo.detail(1)["status"] == "resolved"
    assert e.fleet.read(PAY)["metrics"]["error_rate"] > 0.1
    detector = Detector(e.repo, e.fleet)
    assert detector.scan() == []
    e.fleet.inject(PAY, "downstream_timeout")
    assert detector.scan() == [2]


def test_late_peers(rig):
    e, _, _ = rig
    e.fleet.inject(GW, "alert_storm")
    assert e.detector.scan() == [1]
    assert len(e.repo.detail(1)["alerts"]) == 1
    e.fleet.probe(GW)
    assert e.detector.scan() == []
    alerts = e.repo.detail(1)["alerts"]
    assert sorted(a["service_name"] for a in alerts) == sorted(SERVICES)
    assert e.detector.scan() == []
    assert e.repo.detail(1)["alerts"] == alerts


@pytest.mark.parametrize("node", ["triage", "critic", "remediate"])
def test_failed_model_cost(rig, monkeypatch, node):
    from aegisops.llm_router import LLMTransportError

    e, model, _ = rig
    complete = model.complete

    def call(name, step, data):
        if step == node:
            raise LLMTransportError("unavailable")
        return complete(name, step, data)

    monkeypatch.setattr(model, "complete", call)
    e.start(storm(e))
    item = e.repo.detail(1)
    assert item["status"] == "escalated"
    models = [t for t in item["traces"] if t.get("model_name")]
    if node == "remediate":
        assert [t["estimated_cost_usd"] for t in models[:-1]] == [0.00015] * 2
    failed = models[-1]
    assert item["traces"][-1] == failed
    assert failed["node_name"] == f"failed_{node}_LLMTransportError"
    assert failed["model_name"] == ("large" if node == "remediate" else "small")
    assert failed["model_tier"] == ("strong" if node == "remediate" else "fast")
    assert failed["usage_known"] is False and failed["estimated_cost_usd"] is None


def test_proxy_separation(monkeypatch):
    from aegisops import api

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9901")
    monkeypatch.delenv("https_proxy", raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.delenv("no_proxy", raising=False)
    cfg = Settings.model_construct(memory_saver=True)
    monkeypatch.setattr(api, "Settings", lambda: cfg)
    monkeypatch.setattr(api, "ConnectionPool", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(api, "PostgresRepository", lambda _: MemoryRepository(EDGES))
    with api.runtime(None) as (e, _):
        llm = e.router.client.http
        target = httpx.URL("https://example.invalid")
        assert llm._transport_for_url(target) is not llm._transport
        assert llm._transport_for_url(httpx.URL("https://127.0.0.1")) is llm._transport
        direct = e.fleet.http
        assert direct._transport_for_url(target) is direct._transport


def test_peer_identity_concurrent_and_terminal():
    repo = MemoryRepository(EDGES)
    key = f"{GW}:alert_storm:abc"
    root = {"service_name": GW, "alert_type": "alert_storm", "payload": {}}
    assert repo.create(key, GW, [root]) == 1
    batch = [
        {"service_name": PAY, "alert_type": "threshold", "payload": {"metric_name": m, "message": msg}}
        for m, msg in [("error_rate", "a"), ("error_rate", "b"), ("memory_mb", "a")]
    ]
    with ThreadPoolExecutor(4) as workers:
        assert list(workers.map(lambda _: repo.create(key, GW, batch), range(8))) == [None] * 8
    original = repo.detail(1)["alerts"]
    assert len(original) == 4
    repo.update(1, "resolved")
    repo.create(key, GW, [dict(batch[0], service_name=INV)])
    assert repo.detail(1)["alerts"] == original


def test_wrong_remediation_receipt(rig, monkeypatch):
    e, _, _ = rig
    e.start(storm(e))
    post = e.fleet.http.post

    def wrong_receipt(url, **kwargs):
        response = post(url, **kwargs)
        if url.endswith("/admin/remediate"):
            return httpx.Response(200, request=response.request, json=dict(response.json(), service=INV))
        return response

    monkeypatch.setattr(e.fleet.http, "post", wrong_receipt)
    e.resume(1, {"decision": "approve"})
    assert e.repo.detail(1)["status"] == "escalated"
    assert not e.repo.docs()
