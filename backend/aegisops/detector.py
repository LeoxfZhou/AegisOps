from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from statistics import median
from threading import RLock

import httpx

from .config import SERVICES
from .rag import topology

GW, INV, PAY = SERVICES
TARGETS = {
    "alert_storm": GW,
    "bad_config": GW,
    "slow_sql": INV,
    "downstream_timeout": PAY,
}
ACTIONS = {
    "alert_storm": ["clear_alert_storm"],
    "slow_sql": ["terminate_slow_queries", "tune_db_pool"],
    "bad_config": ["rollback_config"],
    "downstream_timeout": ["reset_worker_state", "enable_circuit_breaker"],
}


class ServiceMismatch(httpx.HTTPError):
    pass


def identified(service, body):
    if not isinstance(body, dict) or body.get("service") != service:
        raise ServiceMismatch("Unexpected sandbox identity")
    return body


class Fleet:
    def __init__(self, urls, http, token=""):
        if any(not 33 <= ord(char) <= 126 for char in token):
            raise ValueError("Invalid sandbox token")
        self.admin_headers = {"X-Admin-Token": token} if token else {}
        self.urls, self.http = urls, http

    def check_target(self, s):
        for path in ("/health", "/metrics"):
            identified(s, self.http.get(self.urls[s] + path).raise_for_status().json())

    def read(self, s):
        def get(path):
            return self.http.get(self.urls[s] + path).raise_for_status().json()

        return {
            "metrics": identified(s, get("/metrics")),
            "logs": get("/logs?limit=1000"),
        }

    def snapshot(self):
        def collect(service):
            try:
                return self.read(service)
            except (httpx.HTTPError, TimeoutError, OSError, ValueError):
                return {"status": "unreachable"}

        with ThreadPoolExecutor(3) as pool:
            return dict(zip(SERVICES, pool.map(collect, SERVICES)))

    def inject(self, s, fault):
        self.check_target(s)
        return identified(
            s,
            self.http.post(
                self.urls[s] + "/admin/faults/inject",
                headers=self.admin_headers,
                json={"fault": fault, "expected_service": s},
            )
            .raise_for_status()
            .json(),
        )

    def verify_gateway(self):
        def check(path):
            try:
                if path == "/health":
                    response = self.http.get(self.urls[GW] + path)
                    body = response.json()
                    return (
                        response.is_success
                        and isinstance(body, dict)
                        and body.get("service") == GW
                        and body.get("status") == "ok"
                    )
                return self.probe(GW)
            except (httpx.HTTPError, ValueError, OSError):
                return False

        return {
            "service": GW,
            "health": check("/health"),
            "order": check("/simulate/request"),
        }

    def probe(self, s):
        response = self.http.post(self.urls[s] + "/simulate/request")
        if not response.is_success:
            return False
        try:
            body = identified(s, response.json())
        except (ValueError, ServiceMismatch):
            return False
        return (
            s != GW
            or body.get("active_faults") == []
            and body.get("downstream_verified") is True
            and body.get("downstream_calls") == [INV, PAY]
        )

    def remediate(self, s, action, instance, execution_key):
        self.check_target(s)
        return identified(
            s,
            self.http.post(
                self.urls[s] + "/admin/remediate",
                headers=self.admin_headers,
                json={
                    "expected_service": s,
                    "action_type": action,
                    "fault_instance_id": instance,
                    "execution_key": execution_key,
                },
            )
            .raise_for_status()
            .json(),
        )


LIMITS = {
    "p95_latency_ms": 150,
    "error_rate": 0.1,
    "db_pool_usage": 0.9,
    "memory_mb": 45,
}


def signals(metrics, history=()):
    out = []
    for k, limit in LIMITS.items():
        value = metrics[k]
        if value >= limit or (
            len(history) >= 3
            and value >= limit * 0.5
            and value > median(x[k] for x in history) * 2
        ):
            out.append(k)
    return out


def request_ids(sample):
    end = datetime.fromisoformat(sample["metrics"]["timestamp"])
    return {
        x["metadata"]["request_id"]
        for x in sample["logs"]
        if x.get("metadata", {}).get("request_id")
        and 0 <= (end - datetime.fromisoformat(x["timestamp"])).total_seconds() <= 10
    }


class Detector:
    def __init__(self, repo, fleet):
        self.repo, self.fleet = repo, fleet
        self.lock = RLock()
        self.history = defaultdict(lambda: deque(maxlen=6))
        self.episodes = {}

    def residual(self, service, sample, edges, resolved):
        end = datetime.fromisoformat(sample["metrics"]["timestamp"])
        errors = [
            log
            for log in sample["logs"]
            if log["level"] == "ERROR"
            and 0
            <= (end - datetime.fromisoformat(log["timestamp"])).total_seconds()
            <= 10
        ]
        for key, when, peers in resolved:
            root, fault, *_ = key.split(":")
            if not 0 <= (end - when).total_seconds() <= 10:
                continue
            graph = topology(edges, root)
            if fault == "alert_storm" and service in graph["downstream"]:
                marker = "alert_storm"
            elif service in graph["upstream"]:
                marker = "downstream request failed"
            else:
                continue
            if not errors:
                if (
                    service in peers
                    and fault == "slow_sql"
                    and any(
                        row.get("metadata", {}).get("latency_ms", 0)
                        >= LIMITS["p95_latency_ms"]
                        and datetime.fromisoformat(row["timestamp"]) <= when
                        and (
                            end - datetime.fromisoformat(row["timestamp"])
                        ).total_seconds()
                        <= 10
                        for row in sample["logs"]
                    )
                ):
                    return True
                continue
            if all(
                marker in row["message"]
                and datetime.fromisoformat(row["timestamp"]) <= when
                for row in errors
            ):
                return True
        return False

    def scan(self):
        with self.lock:
            samples = {s: v for s, v in self.fleet.snapshot().items() if "metrics" in v}
            edges = self.repo.topology()
            resolved = self.repo.recent_resolutions()
            active = {
                s: v["metrics"]["active_faults"][0]
                for s, v in samples.items()
                if v["metrics"]["active_faults"]
            }
            alerts = {}
            for s, v in samples.items():
                m = v["metrics"]
                hits = signals(m, self.history[s])
                self.history[s].append(m)
                if not hits and s not in active:
                    self.episodes.pop(s, None)
                    continue
                alerts[s] = {
                    "service_name": s,
                    "alert_type": active.get(s, "threshold"),
                    "payload": {"metrics": m, "signals": hits},
                }
            groups = {s: [alerts[s]] for s in active}
            for s, a in alerts.items():
                if s in active:
                    continue
                for root, fault in active.items():
                    graph = topology(edges, root)
                    connected = s in graph["upstream"] or (
                        fault == "alert_storm" and s in graph["downstream"]
                    )
                    if not connected:
                        continue
                    shared = request_ids(samples[s]) & request_ids(samples[root])
                    if shared:
                        # Only the final request log carries status. Storm diagnostic
                        # lines for that same request are not separate metric alerts.
                        messages = {
                            row["message"]
                            for row in samples[s]["logs"]
                            if row.get("metadata", {}).get("request_id") in shared
                            and "status" in row["metadata"]
                            and (
                                row["level"] == "ERROR"
                                or row["metadata"].get("latency_ms", 0)
                                >= LIMITS["p95_latency_ms"]
                            )
                        }
                        for metric in a["payload"]["signals"]:
                            for message in sorted(messages or {"threshold"}):
                                payload = dict(
                                    a["payload"], metric_name=metric, message=message
                                )
                                groups[root].append(dict(a, payload=payload))
                        break
                else:
                    # Peer windows may retain the previous failure for ten seconds.
                    if not self.residual(s, samples[s], edges, resolved):
                        groups[s] = [a]
            created = []
            for s, batch in groups.items():
                fault = active.get(s, "threshold")
                if s in active:
                    token = samples[s]["metrics"]["fault_instance_id"]
                    if not token:
                        raise ValueError("Missing active fault instance")
                else:
                    token = self.episodes.setdefault(
                        s, samples[s]["metrics"]["timestamp"]
                    )
                i = self.repo.create(f"{s}:{fault}:{token}", s, batch)
                if i:
                    created.append(i)
            return created
