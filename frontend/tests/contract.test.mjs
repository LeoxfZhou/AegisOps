import test from "node:test";
import assert from "node:assert/strict";
import { decision } from "../src/lib/contract.ts";
const plan = {
  target_service: "inventory-service",
  action_type: "tune_db_pool",
  parameters: {},
  risk_level: "medium",
  rollback_plan: "restore",
};
test("modification wraps the full plan and rejects unsupported parameters", () => {
  assert.deepEqual(decision("modify", plan, "{}"), {
    decision: "modify",
    plan,
  });
  for (const raw of ['{"size":2}', "null", "[]", "{"])
    assert.throws(() => decision("modify", plan, raw));
  for (const d of ["approve", "reject"])
    assert.deepEqual(decision(d, plan, "{"), { decision: d });
});
import { pick, merge } from "../src/lib/contract.ts";
test("scan may create unrelated incidents or deduplicate the target", () => {
  const rows = [
    { id: 9, dedup_key: "order-gateway:threshold:123", status: "open" },
    {
      id: 5,
      dedup_key: "inventory-service:slow_sql:aa",
      status: "pending_approval",
    },
  ];
  for (const incident_ids of [[9, 5], [], [9]])
    assert.equal(
      pick(
        { incident_ids, target_service: "inventory-service" },
        "slow_sql",
        rows,
      ),
      5,
    );
  assert.equal(
    pick(
      { incident_ids: [9], target_service: "payment-worker" },
      "downstream_timeout",
      rows,
    ),
    undefined,
  );
});
test("snapshot and replayed traces only count once, scoped to incident", () => {
  const a = { incident_id: 1, id: 2 },
    b = { incident_id: 1, id: 3 };
  assert.deepEqual(merge(1, [a], [b, a, { incident_id: 2, id: 1 }]), [a, b]);
});

test("only complete model costs contribute to the event total", async () => {
  const { totalCost } = await import("../src/lib/contract.ts");
  const paid = { model_tier: "fast", estimated_cost_usd: "0.00015000" };
  const free = { model_tier: "fast", estimated_cost_usd: 0 };
  const unknown = { model_tier: "strong", estimated_cost_usd: null };
  assert.equal(totalCost([paid, unknown]), null);
  assert.equal(totalCost([unknown]), null);
  assert.equal(totalCost([free]), 0);
  assert.equal(
    totalCost([paid, free, { node_name: "investigate_node" }]),
    0.00015,
  );
});
test("approval carries operator identity on each decision", () => {
  for (const d of ["approve", "modify", "reject"]) {
    assert.equal(
      decision(d, plan, "{}", "  operator-7 ").approved_by,
      "operator-7",
    );
    assert.equal(decision(d, plan, "{}", " ").approved_by, "local-operator");
  }
});

test("failed first call or final plan makes the incident cost unknown", async () => {
  const { totalCost } = await import("../src/lib/contract.ts");
  const failed = { model_name: "fast", usage_known: false };
  assert.equal(totalCost([{ ...failed, estimated_cost_usd: null }]), null);
  const paid = { model_name: "fast", estimated_cost_usd: 0.001 };
  for (const cost of [undefined, null, 0]) {
    assert.equal(totalCost([paid, paid, { ...failed, model_tier: "strong", estimated_cost_usd: cost }]), null);
  }
});
