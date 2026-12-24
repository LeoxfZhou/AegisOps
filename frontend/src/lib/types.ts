export const services = [
  "order-gateway",
  "inventory-service",
  "payment-worker",
] as const;
export type Service = (typeof services)[number];
export type Fault =
  "slow_sql" | "bad_config" | "downstream_timeout" | "alert_storm";
export const actions = {
  slow_sql: ["terminate_slow_queries", "tune_db_pool"],
  bad_config: ["rollback_config"],
  downstream_timeout: ["reset_worker_state", "enable_circuit_breaker"],
  alert_storm: ["clear_alert_storm"],
} as const;
export type Plan = {
  target_service: Service;
  action_type: (typeof actions)[Fault][number];
  parameters: Record<string, never>;
  risk_level: "low" | "medium" | "high";
  rollback_plan: string;
};
export type Decision = "approve" | "modify" | "reject";
type Sandbox = {
  active_faults: Fault[];
  config_version: string;
  circuit_breaker: boolean;
};
export type Injection = Sandbox & {
  target_service: Service;
  incident_ids: number[];
};
export type Metrics = Sandbox & {
  status?: never;
  service: Service;
  timestamp: string;
  qps: number;
  p95_latency_ms: number;
  error_rate: number;
  db_pool_usage: number;
  memory_mb: number;
};
export type Edge = {
  source_service: string;
  target_service: string;
  dependency_type?: string;
  criticality?: string;
};
export type Overview = {
  services: Record<Service, Metrics | { status: "unreachable" }>;
  topology: Edge[];
  incidents: Incident[];
};
export type Incident = {
  id: number;
  service_name: Service;
  severity: string;
  dedup_key: string;
  status:
    | "open"
    | "investigating"
    | "pending_approval"
    | "remediating"
    | "verifying"
    | "advisory"
    | "resolved"
    | "escalated";
  created_at: string;
  resolved_at: string | null;
  root_cause: null | {
    advisory?: string;
    claims: { statement: string; evidence_refs: string[] }[];
    upstream: string[];
    downstream: string[];
    blast_radius: string[];
  };
};
type Row = { id: number; incident_id: number; created_at: string };
export type Trace = Row & {
  node_name: string;
  evidence_refs: string[];
  latency_ms: number;
  model_name?: string | null;
  model_tier?: "fast" | "strong" | null;
  prompt_tokens?: number | null;
  completion_tokens?: number | null;
  usage_known?: boolean | null;
  estimated_cost_usd?: number | string | null;
};
export type Detail = Incident & {
  pending_approval: boolean;
  evidence_refs: string[];
  alerts: (Row & {
    service_name: Service;
    alert_type: Fault | "threshold";
    payload: { metrics: Metrics; signals: string[] };
  })[];
  traces: Trace[];
  remediation_actions: (Row & {
    action_type: Plan["action_type"];
    parameters: Plan;
    original_plan?: Plan | null;
    modified_plan?: Plan | null;
    approved_by?: string | null;
    decision?: Decision | null;
    approval_status: "pending" | "approved" | "rejected";
    execution_result:
      | null
      | Sandbox
      | {
          response: Sandbox;
          metrics: Metrics;
          verified: boolean;
          upstream?: {
            service: string;
            health: boolean;
            order: boolean;
          } | null;
        };
  })[];
};
export type Doc = {
  doc_id: string;
  doc_type: "runbook" | "postmortem";
  service_name: string;
  title: string;
  content: string;
  tags?: string[];
  created_at?: string;
};
