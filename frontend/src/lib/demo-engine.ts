import type {
  actions,
  Detail,
  Doc,
  Fault,
  Incident,
  Injection,
  Metrics,
  Overview,
  Plan,
  Service,
  Trace,
} from "./types";
import type { decision } from "./contract";

const gateway = "order-gateway",
  inventory = "inventory-service",
  payment = "payment-worker";
const scenarios = {
  slow_sql: {
    service: inventory,
    fault: "slow_sql",
    action: "terminate_slow_queries",
    title: "库存慢查询",
    log: "statement timeout · SELECT stock",
    reason: "库存全表扫描占用查询槽，订单读取超时。",
    rollback: "恢复原查询策略并限制重试流量。",
  },
  conn_pool: {
    service: inventory,
    fault: "slow_sql",
    action: "tune_db_pool",
    title: "连接池耗尽",
    log: "pool acquire timeout · idle=0",
    reason: "库存连接全部占用，新订单等待连接，网关出现 502。",
    rollback: "恢复原连接池上限，分批释放等待请求。",
  },
  memory_leak: {
    service: payment,
    fault: "downstream_timeout",
    action: "reset_worker_state",
    title: "支付内存泄漏",
    log: "worker heap growing · GC pressure",
    reason: "支付队列未释放内存，频繁 GC 导致支付超时。",
    rollback: "回切旧工作进程，按幂等键重放积压订单。",
  },
  bad_config: {
    service: inventory,
    fault: "bad_config",
    action: "rollback_config",
    title: "库存错误发版",
    log: "v2.4.1-bad · invalid route",
    reason: "库存新版本路由失效，500 错误传导至网关。",
    rollback: "恢复版本快照，先用单笔订单验证路由。",
  },
} as const;
export type Scenario = keyof typeof scenarios;
const topology = [
  [gateway, inventory, "HTTP"],
  [gateway, payment, "HTTP"],
  [inventory, "postgres", "SQL"],
  [payment, "redis", "PING"],
].map(([source_service, target_service, dependency_type]) => ({
  source_service,
  target_service,
  dependency_type,
}));
const iso = (ms: number) => new Date(ms).toISOString();
type Run = { key: Scenario; start: number; detail: Detail; approved?: number };

export function createDemo(allowed: typeof actions, clock = Date.now) {
  const runs: Run[] = [];
  const docs: Doc[] = Object.entries(scenarios).flatMap(([key, s]) =>
    ["定位", "处置"].map((phase, i) => ({
      doc_id: key + "-" + i,
      doc_type: "runbook" as const,
      service_name: s.service,
      title: s.title + " · " + phase,
      content: i
        ? "审批后执行 " + s.action + "。复测网关健康与订单。" + s.rollback
        : "检查 " + s.log + "，对照下游与网关 P95 和错误率。" + s.reason,
    })),
  );
  function metrics(service: Service, now: number, run?: Run): Metrics {
    const s = run && scenarios[run.key];
    const root = s?.service === service,
      affected = root || (!!s && service === gateway);
    const wave = Math.round(
      8 * Math.sin(now / 733 + service.length) + 5 * Math.cos(now / 411),
    );
    return {
      service,
      timestamp: iso(now),
      qps: (affected ? 45 : 128) + wave,
      p95_latency_ms: (affected ? (root ? 380 : 455) : 36) + wave,
      error_rate: affected ? 0.28 + wave / 100 : 0.003 + Math.abs(wave) / 1000,
      memory_mb:
        root && run?.key === "memory_leak"
          ? 64 + Math.min(96, Math.floor((now - run.start) / 500))
          : 32,
      db_pool_usage: root && s.fault === "slow_sql" ? 1 : 0.24,
      config_version:
        root && s.fault === "bad_config" ? "v2.4.1-bad" : "v2.4.0",
      active_faults: root ? [s.fault] : [],
      circuit_breaker: false,
    };
  }
  function trace(
    d: Detail,
    node_name: string,
    at: number,
    evidence_refs: string[],
    tier?: Trace["model_tier"],
  ) {
    const id = d.id * 100 + d.traces.length + 1;
    const strong = tier === "strong",
      prompt_tokens = 650 + (id % 13) * 63,
      completion_tokens = 88 + (id % 9) * 13;
    d.traces.push({
      id,
      incident_id: d.id,
      created_at: iso(at),
      node_name,
      evidence_refs,
      latency_ms: tier ? (strong ? 840 : 420) + (id % 83) : 38,
      ...(tier
        ? {
            model_tier: tier,
            model_name: strong ? "gpt-4o" : "gpt-4o-mini",
            prompt_tokens,
            completion_tokens,
            usage_known: true,
            estimated_cost_usd:
              ((prompt_tokens + 4 * completion_tokens) *
                (strong ? 2.5 : 0.15)) /
              1e6,
          }
        : {}),
    });
  }
  function advance(run: Run) {
    const { detail: d, key, start, approved } = run,
      s = scenarios[key],
      now = clock();
    if (d.status === "investigating") {
      const [log, metric, book, fix] = d.evidence_refs;
      const steps: [string, string[], Trace["model_tier"]?][] = [
        ["ingest", ["alert:" + d.id]],
        ["log_analyst", [log], "fast"],
        ["metric_analyst", [metric], "fast"],
        ["knowledge_rag", [book, fix], "fast"],
        [
          "rca_synthesizer",
          key === "conn_pool" ? [log, book, fix] : d.evidence_refs,
          "strong",
        ],
      ];
      if (key === "conn_pool")
        steps.push(
          ["critic_validator", [], "fast"],
          ["rca_synthesizer", [metric, log, book, fix], "strong"],
        );
      steps.push(
        ["critic_validator", d.evidence_refs, "fast"],
        ["approval_gate", [fix]],
      );
      while (d.traces.length < steps.length) {
        const i = d.traces.length,
          at = start + i * 850;
        if (now < at) break;
        const [node, refs, tier] = steps[i];
        trace(d, node, at, refs, tier);
        if (node === "critic_validator" && refs.length)
          d.root_cause = {
            claims: [{ statement: s.reason, evidence_refs: refs }],
            upstream: [gateway],
            downstream: [],
            blast_radius: [gateway],
          };
        if (node === "approval_gate") {
          const plan: Plan = {
            target_service: s.service,
            action_type: s.action,
            parameters: {},
            risk_level: "medium",
            rollback_plan: s.rollback,
          };
          d.status = "pending_approval";
          d.pending_approval = true;
          d.remediation_actions.push({
            id: d.id,
            incident_id: d.id,
            created_at: iso(at),
            action_type: s.action,
            parameters: plan,
            original_plan: plan,
            approval_status: "pending",
            execution_result: null,
          });
        }
      }
    }
    if (approved === undefined || d.status === "resolved") return;
    const a = d.remediation_actions[0];
    if (now - approved >= 850 && d.status === "remediating") {
      d.status = "verifying";
      trace(d, "execute", approved + 850, [a.action_type]);
    }
    if (now - approved >= 1800) {
      const m = metrics(s.service, now);
      a.execution_result = {
        response: {
          active_faults: [],
          config_version: m.config_version,
          circuit_breaker: a.action_type === "enable_circuit_breaker",
        },
        metrics: m,
        verified: true,
        upstream: { service: gateway, health: true, order: true },
      };
      d.status = "resolved";
      d.resolved_at = iso(now);
      trace(d, "execute_and_verify_node", now, [
        "GET /health 200",
        "POST /simulate/request 200",
      ]);
      docs.unshift({
        doc_id: "pm-incident-" + d.id,
        doc_type: "postmortem",
        service_name: s.service,
        title: "#" + d.id + " " + s.title + " · 已恢复",
        created_at: d.resolved_at,
        content: [
          s.reason,
          ...d.evidence_refs,
          "审批人 " + a.approved_by,
          "执行 " + a.action_type,
          (a.modified_plan ?? a.parameters).rollback_plan,
          "网关健康与订单探测通过。",
        ].join("\n"),
      });
    }
  }
  function find(id: number) {
    const r = runs.find((r) => r.detail.id === id);
    if (!r) throw Error("事件不存在");
    advance(r);
    return r;
  }
  function active() {
    const r = runs[0];
    if (r) advance(r);
    return r?.detail.status === "resolved" ? undefined : r;
  }
  function incidents(): Incident[] {
    active();
    return runs.map(({ detail: d }) => ({
      id: d.id,
      created_at: d.created_at,
      resolved_at: d.resolved_at,
      status: d.status,
      service_name: d.service_name,
      severity: d.severity,
      root_cause: d.root_cause,
      dedup_key: d.dedup_key,
    }));
  }
  return {
    incidents,
    knowledge() {
      active();
      return structuredClone(docs);
    },
    detail(id: number) {
      return structuredClone(find(id).detail);
    },
    overview(now = clock()): Overview {
      const run = active();
      const sample = (service: Service) =>
        metrics(service, now, run && now >= run.start ? run : undefined);
      return {
        topology,
        incidents: incidents(),
        services: {
          "order-gateway": sample(gateway),
          "inventory-service": sample(inventory),
          "payment-worker": sample(payment),
        },
      };
    },
    inject(key: Scenario): Injection {
      if (active())
        throw Error("请先处理当前事件，已升级的事件请用 Reset Demo 重置。");
      const start = clock(),
        id = 101 + runs.length,
        s = scenarios[key],
        created_at = iso(start);
      const d: Detail = {
        id,
        created_at,
        service_name: s.service,
        status: "investigating",
        severity: "P1",
        dedup_key: s.service + ":" + s.fault + ":" + key + ":" + id,
        resolved_at: null,
        root_cause: null,
        pending_approval: false,
        traces: [],
        alerts: [],
        remediation_actions: [],
        evidence_refs: [],
      };
      const run = { key, start, detail: d },
        m = metrics(s.service, start, run);
      d.evidence_refs = [
        "log:" + s.log,
        "metric:P95=" +
          m.p95_latency_ms +
          "ms · pool=" +
          m.db_pool_usage +
          " · RSS=" +
          m.memory_mb +
          "MiB",
        "doc:" + key + "-0",
        "doc:" + key + "-1",
      ];
      d.alerts.push({
        id,
        incident_id: id,
        created_at,
        service_name: s.service,
        alert_type: s.fault,
        payload: { metrics: m, signals: [key, s.log] },
      });
      runs.unshift(run);
      advance(run);
      return {
        target_service: s.service,
        active_faults: [s.fault],
        config_version: m.config_version,
        circuit_breaker: false,
        incident_ids: [id],
      };
    },
    approve(id: number, body: ReturnType<typeof decision>) {
      const r = find(id),
        d = r.detail,
        a = d.remediation_actions[0],
        s = scenarios[r.key];
      if (!d.pending_approval) throw Error("当前没有待审批计划。");
      if (!["approve", "reject", "modify"].includes(body.decision))
        throw Error("审批决定无效。");
      if (body.decision === "modify") {
        const p = body.plan,
          options: readonly string[] = allowed[s.fault as Fault];
        if (
          !p ||
          p.target_service !== s.service ||
          !options.includes(p.action_type) ||
          !p.rollback_plan.trim() ||
          Object.keys(p.parameters).length ||
          p.risk_level !== a.parameters.risk_level
        )
          throw Error("计划未通过白名单校验。");
        a.modified_plan = structuredClone(p);
        a.action_type = p.action_type;
      }
      const reject = body.decision === "reject";
      a.approval_status = reject ? "rejected" : "approved";
      a.decision = body.decision;
      a.approved_by = body.approved_by || "local-operator";
      d.pending_approval = false;
      d.status = reject ? "escalated" : "remediating";
      trace(d, "approval_gate", clock(), [a.approved_by, body.decision]);
      if (!reject) r.approved = clock();
      return structuredClone(d);
    },
  };
}
