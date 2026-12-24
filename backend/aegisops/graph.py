import json
import logging
from concurrent.futures import ThreadPoolExecutor
from threading import RLock
from time import perf_counter
from typing import Literal, TypedDict

import httpx
import psycopg
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .detector import ACTIONS, INV, PAY, Detector, identified, signals
from .llm_router import InvalidModelResponse, LLMTransportError
from .rag import topology


class ModelCallFailure(LLMTransportError):
    def __init__(self, node, reason, stats):
        super().__init__(reason)
        self.node, self.stats = node, stats


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Plan(Strict):
    target_service: Literal["order-gateway", "inventory-service", "payment-worker"]
    action_type: Literal[
        "terminate_slow_queries",
        "tune_db_pool",
        "rollback_config",
        "enable_circuit_breaker",
        "reset_worker_state",
        "clear_alert_storm",
    ]
    parameters: dict = Field(max_length=0)
    risk_level: Literal["low", "medium", "high"]
    rollback_plan: str = Field(min_length=1)


class Decision(Strict):
    approved_by: str = Field(default="local-operator", min_length=1, max_length=128)
    decision: Literal["approve", "modify", "reject"]
    plan: Plan | None = None

    @model_validator(mode="after")
    def validate_plan(self):
        if (self.decision == "modify") != (self.plan is not None):
            raise ValueError("Only modify requires a replacement plan")
        return self


class Claim(Strict):
    statement: str = Field(min_length=1)
    evidence_refs: list[str] = Field(min_length=1)


class Review(Strict):
    claims: list[Claim] = Field(min_length=1)


class State(TypedDict, total=False):
    id: int
    service: str
    fault: str
    episode: str
    alerts: list
    radius: dict
    evidence: dict
    refs: list
    attempts: int
    claims: list
    plan: dict
    decision: str
    execution_key: str
    outcome: str


class Conflict(Exception):
    pass


def validate_target(plan, s):
    if plan["target_service"] != s["service"] or plan["action_type"] not in ACTIONS.get(
        s["fault"], []
    ):
        raise ValueError("Action does not match incident")


def approved_plan(action):
    if action.get("decision") == "modify":
        return action.get("modified_plan")
    if action.get("decision") == "approve" and action.get("modified_plan") is None:
        return action.get("original_plan") or action.get("parameters")
    return None


class Engine:
    def __init__(self, repo, fleet, router, saver):
        self.repo, self.fleet, self.router = repo, fleet, router
        self.detector = Detector(repo, fleet)
        self._dispatch_lock = RLock()
        self._inflight = set()
        g = StateGraph(State)
        for fn in (
            self.triage_node,
            self.investigate_node,
            self.critic_node,
            self.advisory_node,
            self.remediate_node,
            self.approval_gate,
            self.execute_and_verify_node,
        ):
            g.add_node(fn.__name__, fn)
        g.add_edge(START, "triage_node")
        g.add_edge("triage_node", "investigate_node")
        g.add_edge("investigate_node", "critic_node")
        g.add_conditional_edges(
            "critic_node",
            lambda s: (
                ("advisory_node" if s["fault"] == "threshold" else "remediate_node")
                if s["claims"]
                else ("investigate_node" if s["attempts"] < 2 else END)
            ),
        )
        g.add_edge("advisory_node", END)
        g.add_edge("remediate_node", "approval_gate")
        g.add_conditional_edges(
            "approval_gate",
            lambda s: END if s["decision"] == "reject" else "execute_and_verify_node",
        )
        g.add_edge("execute_and_verify_node", END)
        self.graph = g.compile(checkpointer=saver)

    def config(self, i):
        return {"configurable": {"thread_id": str(i)}}

    def fail(self, i, reason):
        logging.getLogger(__name__).error("Incident %s failed (%s)", i, reason)
        self.repo.finish(i, "escalated", "failed_" + reason, [], 0)

    def dispatch_open(self, workers):
        # Keep the DB read under the same lock as release to avoid stale open IDs.
        # A completed future may run its callback inline, hence the reentrant lock.
        with self._dispatch_lock:
            for i in self.repo.open_ids():
                if i in self._inflight:
                    continue
                future = workers.submit(self.start, i)
                self._inflight.add(i)
                future.add_done_callback(lambda f, i=i: self._finished(i, f))

    def _finished(self, i, future):
        try:
            if (error := future.exception()) is not None:
                self.fail(i, type(error).__name__)
        finally:
            with self._dispatch_lock:
                self._inflight.remove(i)

    def recover_inflight(self):
        # Finish recovery before polling, including failures outside graph.invoke.
        with ThreadPoolExecutor(1) as workers:
            for row in self.repo.incidents():
                if row["status"] in ("resolved", "escalated", "advisory"):
                    continue
                i = row["id"]
                error = workers.submit(self.recover_one, i).exception()
                if error is not None:
                    self.fail(i, type(error).__name__)

    def recover_one(self, i):
        item = self.repo.detail(i)
        snap = self.graph.get_state(self.config(i))
        actions = item["remediation_actions"]
        action = actions[0] if actions else {}
        status = item["status"]
        if not snap.next:
            if (
                status == "open"
                and not snap.values
                and not actions
                and not item["traces"]
            ):
                self.start(i)
            elif status == "remediating" and self.completed_approval(i, snap, action):
                self.invoke(i, None)
            elif snap.values.get("decision") == "reject":
                self.repo.update(i, "escalated")
            else:
                self.fail(i, "missing_checkpoint")
            return
        if snap.interrupts:
            if status == "remediating" and action.get("execution_key"):
                reply = Decision(
                    decision=action["decision"],
                    plan=action["modified_plan"],
                    approved_by=action["approved_by"],
                )
                self.invoke(i, Command(resume=reply.model_dump()))
            elif (
                status in ("investigating", "pending_approval")
                and action.get("approval_status") == "pending"
            ):
                self.repo.update(i, "pending_approval")
            else:
                self.fail(i, "inconsistent_checkpoint")
            return
        if status in ("open", "investigating") or (
            status in ("remediating", "verifying")
            and action.get("execution_key")
            and snap.next == ("execute_and_verify_node",)
        ):
            self.invoke(i, None)
        else:
            self.fail(i, "inconsistent_checkpoint")

    @staticmethod
    def completed_approval(i, snap, action):
        # Pending writes can exhaust next before the next checkpoint is durable.
        if len(snap.tasks) != 1 or snap.interrupts:
            return False
        gate = snap.tasks[0]
        output = gate.result
        key = action.get("execution_key")
        return (
            gate.name == "approval_gate"
            and gate.error is None
            and isinstance(output, dict)
            and snap.values.get("id") == action.get("incident_id") == i
            and action.get("approval_status") == "approved"
            and action.get("decision") in ("approve", "modify")
            and output.get("decision")
            == action["decision"]
            == snap.values.get("decision")
            and isinstance(output.get("plan"), dict)
            and output["plan"] == approved_plan(action) == snap.values.get("plan")
            and action.get("modified_plan")
            == (output["plan"] if action["decision"] == "modify" else None)
            and bool(key)
            and output.get("execution_key") == key == snap.values.get("execution_key")
        )

    def start(self, i):
        item = self.repo.detail(i)
        s = item["service_name"]
        root = next(a for a in item["alerts"] if a["service_name"] == s)
        self.invoke(
            i,
            {
                "id": i,
                "service": s,
                "fault": root["alert_type"],
                "episode": item["dedup_key"].split(":", 2)[2],
                "alerts": item["alerts"],
                "attempts": 0,
            },
        )

    def invoke(self, i, payload):
        try:
            result = self.graph.invoke(payload, self.config(i))
            if result.get("decision") == "reject":
                self.repo.update(i, "escalated")
            elif result.get("__interrupt__"):
                self.repo.trace(i, "approval_gate", result["refs"], {"latency_ms": 0})
                self.repo.update(i, "pending_approval")
        except ModelCallFailure as exc:
            self.repo.finish(
                i,
                "escalated",
                f"failed_{exc.node}_{exc}",
                [],
                exc.stats["latency_ms"],
                model_stats=exc.stats,
            )
        except (
            Conflict,
            httpx.HTTPError,
            psycopg.Error,
            ValueError,
            LookupError,
            TypeError,
            RuntimeError,
            TimeoutError,
            ArithmeticError,
            AttributeError,
        ) as exc:
            self.fail(i, type(exc).__name__)
            if isinstance(exc, Conflict) or (
                isinstance(exc, httpx.HTTPStatusError)
                and exc.response.status_code == 409
            ):
                return False
        return True

    def resume(self, i, body):
        decision = Decision.model_validate(body)
        cfg = self.config(i)
        snap = self.graph.get_state(cfg)
        if not snap.interrupts:
            raise Conflict()
        plan = decision.plan.model_dump() if decision.plan else snap.values["plan"]
        validate_target(plan, snap.values)
        if not self.repo.claim(i, plan, decision.model_dump()):
            raise Conflict()
        return self.invoke(i, Command(resume=decision.model_dump()))

    def model_call(self, node, data):
        start = perf_counter()
        try:
            return self.router.call(node, data)
        except (
            httpx.HTTPError,
            OSError,
            RuntimeError,
            ValueError,
            LookupError,
            TypeError,
            ArithmeticError,
            AttributeError,
        ) as exc:
            tier, model = self.router.route(node)
            stats = {
                "model_name": model,
                "model_tier": tier,
                "latency_ms": int((perf_counter() - start) * 1000),
                "usage_known": False,
                "estimated_cost_usd": None,
            }
            if node == "critic" and isinstance(
                exc, (InvalidModelResponse, json.JSONDecodeError)
            ):
                return {}, stats
            failure = ModelCallFailure(node, type(exc).__name__, stats)
        raise failure

    def triage_node(self, s):
        radius = topology(self.repo.topology(), s["service"])
        result, stats = self.model_call(
            "triage", {"alerts": s["alerts"], "radius": radius}
        )
        self.repo.trace(s["id"], "triage_node", [], stats)
        severity = result["severity"]
        if severity not in ("P0", "P1", "P2", "P3"):
            raise ValueError("severity")
        self.repo.update(s["id"], "investigating", severity=severity)
        return {"radius": radius}

    def investigate_node(self, s):
        start = perf_counter()
        service = s["service"]
        with ThreadPoolExecutor(3) as pool:
            live = pool.submit(self.fleet.read, service)
            docs = pool.submit(self.repo.search, s["fault"])
            changes = pool.submit(self.repo.changes, service)
            sample = live.result()
            evidence = {
                "metrics": sample["metrics"],
                "logs": sample["logs"][-25:],
                "docs": docs.result(),
                "changes": changes.result(),
            }
        # Checkpoints and HTTP payloads share the same JSON representation.
        evidence = json.loads(json.dumps(evidence, default=str))
        refs = ["metric_window:" + service + ":" + evidence["metrics"]["timestamp"]]
        for category, key in [
            ("logs", "log_id"),
            ("docs", "doc_id"),
            ("changes", "commit_sha"),
        ]:
            refs.extend(key + ":" + x[key] for x in evidence[category] if x.get(key))
        self.repo.trace(
            s["id"],
            "investigate_node",
            refs,
            {"latency_ms": int((perf_counter() - start) * 1000)},
        )
        return {"refs": refs, "evidence": evidence, "attempts": s["attempts"] + 1}

    def critic_node(self, s):
        result, stats = self.model_call(
            "critic", {k: s[k] for k in ("service", "evidence", "refs", "attempts")}
        )
        try:
            claims = Review.model_validate(result).model_dump()["claims"]
        except ValidationError:
            claims = []
        if any(not set(c["evidence_refs"]).issubset(s["refs"]) for c in claims):
            claims = []
        self.repo.trace(
            s["id"],
            "critic_node",
            sorted({r for c in claims for r in c["evidence_refs"]}),
            stats,
        )
        if claims:
            self.repo.update(
                s["id"], "investigating", root_cause=dict(claims=claims, **s["radius"])
            )
        elif s["attempts"] >= 2:
            self.repo.update(s["id"], "escalated")
        return {"claims": claims}

    def advisory_node(self, s):
        service = s["service"]
        alert = next(a for a in s["alerts"] if a["service_name"] == service)
        metrics = ", ".join(alert["payload"]["signals"]) or "异常指标"
        advice = (
            f"请值班人员复核 {service} 的 {metrics} 趋势，"
            "对照同一时间窗的请求日志和近期变更。若持续异常，联系服务负责人排查依赖。"
        )
        self.repo.trace(s["id"], "advisory_node", s["refs"], {"latency_ms": 0})
        self.repo.update(
            s["id"],
            "advisory",
            root_cause={
                **s["radius"],
                "claims": s["claims"],
                "advisory": advice,
                "evidence": s["evidence"],
            },
        )
        return {"outcome": "advisory"}

    def remediate_node(self, s):
        result, stats = self.model_call(
            "remediate",
            {
                "service": s["service"],
                "actions": ACTIONS.get(s["fault"], []),
                "claims": s["claims"],
                "docs": s["evidence"]["docs"],
            },
        )
        self.repo.trace(s["id"], "remediate_node", s["refs"], stats)
        plan = Plan.model_validate(result).model_dump()
        validate_target(plan, s)
        self.repo.pending(s["id"], plan)
        return {"plan": plan}

    @staticmethod
    def incident_id(s, config):
        i = s.get("id")
        if type(i) is not int or str(i) != config["configurable"]["thread_id"]:
            raise Conflict("Checkpoint incident mismatch")
        return i

    def approval_gate(self, s, config: RunnableConfig):
        self.incident_id(s, config)
        reply = Decision.model_validate(
            interrupt({"plan": s["plan"], "claims": s["claims"]})
        )
        plan = reply.plan.model_dump() if reply.plan else s["plan"]
        validate_target(plan, s)
        self.repo.trace(s["id"], "approval_gate", s["refs"], {"latency_ms": 0})
        action = self.repo.detail(s["id"])["remediation_actions"][0]
        return {
            "plan": plan,
            "decision": reply.decision,
            "execution_key": action["execution_key"],
        }

    def execute_and_verify_node(self, s, config: RunnableConfig):
        start = perf_counter()
        i = self.incident_id(s, config)
        item = self.repo.detail(i)
        service, fault, episode = item["dedup_key"].split(":", 2)
        roots = [a for a in item["alerts"] if a["service_name"] == service]
        if (
            item["id"] != i
            or item["status"] not in ("remediating", "verifying")
            or not episode.strip()
            or service != item["service_name"]
            or (service, fault, episode)
            != (s.get("service"), s.get("fault"), s.get("episode"))
            or len(roots) != 1
            or roots[0]["payload"]["metrics"].get("service") != service
            or roots[0]["incident_id"] != i
            or roots[0]["alert_type"] != fault
            or roots[0]["payload"]["metrics"].get("fault_instance_id") != episode
        ):
            raise Conflict("Checkpoint fault mismatch")
        plan = s["plan"]
        action = item["remediation_actions"][0]
        validate_target(Plan.model_validate(plan).model_dump(), s)
        if (
            action["approval_status"] != "approved"
            or action.get("incident_id") != i
            or action.get("decision") != s.get("decision")
            or action.get("execution_key") != s.get("execution_key")
            or approved_plan(action) != plan
            or not action.get("execution_key")
        ):
            raise Conflict("Invalid approval")
        result = action["execution_result"]
        if result is None:
            before = self.fleet.read(service)["metrics"]
            if before["active_faults"] and (
                before["active_faults"] != [fault]
                or before["fault_instance_id"] != episode
            ):
                raise Conflict("Fault changed while awaiting approval")
            # A crash after the HTTP response may leave no local result.
            result = self.fleet.remediate(
                service, plan["action_type"], episode, action["execution_key"]
            )
            self.repo.result(i, identified(service, result))
        elif "verified" in result:
            result = result["response"]
        identified(service, result)
        self.repo.update(i, "verifying")
        ok = self.fleet.probe(service)
        m = self.fleet.read(service)["metrics"]
        healthy = ok and m["qps"] > 0 and not m["active_faults"] and not signals(m)
        upstream = None
        if service in (INV, PAY):
            upstream = self.fleet.verify_gateway()
            healthy = healthy and upstream["health"] and upstream["order"]
        verification = {
            "response": result,
            "metrics": m,
            "verified": healthy,
            "upstream": upstream,
        }
        doc = None
        if healthy:
            doc = {
                "doc_id": f"pm-incident-{i}",
                "doc_type": "postmortem",
                "service_name": service,
                "title": f"{s['fault']} incident {i}",
                "content": json.dumps(
                    {
                        "claims": s["claims"],
                        "plan": plan,
                        "recovery": m,
                        "upstream": upstream,
                    },
                    ensure_ascii=False,
                ),
            }
        outcome = "resolved" if healthy else "escalated"
        self.repo.finish(
            i,
            outcome,
            "execute_and_verify_node",
            ["metric_window:" + service + ":" + m["timestamp"]],
            int((perf_counter() - start) * 1000),
            verification,
            doc,
        )
        return {"outcome": outcome}
