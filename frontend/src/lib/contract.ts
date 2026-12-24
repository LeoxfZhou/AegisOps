import type { Decision, Plan } from "./types";
export function decision(
  d: Decision,
  plan: Plan,
  raw: string,
  operator?: string,
) {
  const identity =
    operator === undefined
      ? {}
      : { approved_by: operator.trim() || "local-operator" };
  if (d !== "modify") return { ...identity, decision: d };
  let parameters;
  try {
    parameters = JSON.parse(raw);
  } catch {
    throw Error("JSON 格式错误，请检查括号和引号。");
  }
  if (
    !parameters ||
    typeof parameters !== "object" ||
    Array.isArray(parameters) ||
    Object.keys(parameters).length
  )
    throw Error("当前接口仅接受空对象 {}，可调整白名单动作或回滚方案。");
  return { ...identity, decision: d, plan: { ...plan, parameters } };
}
import type { Fault, Incident, Injection, Trace } from "./types";
export function pick(result: Injection, fault: Fault, rows: Incident[]) {
  const matches = rows.filter((r) =>
    r.dedup_key.startsWith(result.target_service + ":" + fault + ":"),
  );
  return (
    matches.find((r) => result.incident_ids.includes(r.id)) ??
    matches.find((r) => r.status !== "resolved")
  )?.id;
}
export function merge(id: number, base: Trace[], extra: Trace[]) {
  const traces = new Map(
    [...base, ...extra]
      .filter((t) => t.incident_id === id)
      .map((t) => [t.id, t]),
  );
  return [...traces.values()].sort((a, b) => a.id - b.id);
}

export function totalCost(traces: Trace[]) {
  let sum = 0;
  for (const t of traces) {
    if (
      (t.model_tier ||
        t.model_name ||
        ["triage_node", "critic_node", "remediate_node"].includes(
          t.node_name,
        )) &&
      (t.estimated_cost_usd == null || t.usage_known === false)
    )
      return null;
    sum += Number(t.estimated_cost_usd ?? 0);
  }
  return sum;
}
