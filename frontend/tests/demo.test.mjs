import test from "node:test";
import assert from "node:assert/strict";
import { actions } from "../src/lib/types.ts";
import { createDemo } from "../src/lib/demo-engine.ts";

for (const [scenario, service] of Object.entries({
  conn_pool: "inventory-service",
  slow_sql: "inventory-service",
  memory_leak: "payment-worker",
  bad_config: "inventory-service",
})) {
  test(scenario + " pauses, validates and verifies", () => {
    let time = 0;
    const app = createDemo(actions, () => time);
    assert.equal(app.knowledge().length, 8);
    assert.equal(app.overview().incidents.length, 0);
    const {
      incident_ids: [id],
    } = app.inject(scenario);
    assert.equal(app.detail(id).traces.length, 1);
    assert.throws(() => app.approve(id, { decision: "approve" }));
    assert.ok(app.overview().services[service].p95_latency_ms > 150);
    assert.ok(app.overview().services["order-gateway"].error_rate > 0.1);
    time = 60000;
    const d = app.detail(id);
    assert.equal(d.status, "pending_approval");
    assert.equal(d.traces.at(-1).node_name, "approval_gate");
    assert.equal(
      d.traces.filter(
        (t) => t.node_name === "critic_validator" && !t.evidence_refs.length,
      ).length,
      scenario === "conn_pool" ? 1 : 0,
    );
    const plan = d.remediation_actions[0].parameters;
    assert.throws(() =>
      app.approve(id, {
        decision: "modify",
        plan: { ...plan, action_type: "shell" },
      }),
    );
    const edited = {
      ...plan,
      action_type: "terminate_slow_queries",
      rollback_plan: "restore v1",
    };
    app.approve(
      id,
      scenario === "conn_pool"
        ? { decision: "modify", plan: edited }
        : { decision: "approve" },
    );
    time += 4000;
    const result = app.detail(id).remediation_actions[0];
    assert.equal(app.detail(id).status, "resolved");
    assert.ok(result.execution_result.upstream.order);
    if (scenario === "conn_pool") {
      assert.deepEqual(result.modified_plan, edited);
      assert.equal(result.original_plan.action_type, "tune_db_pool");
    }
    assert.equal(app.knowledge().length, 9);
    assert.ok(app.overview().services[service].p95_latency_ms < 150);
    assert.throws(() => app.approve(id, { decision: "approve" }));
  });
}
test("reject retains audit and fault without generating a postmortem", () => {
  let time = 0;
  const app = createDemo(actions, () => time);
  const {
    incident_ids: [id],
  } = app.inject("memory_leak");
  time = 30000;
  const d = app.approve(id, { decision: "reject", approved_by: "SRE" });
  assert.equal(d.status, "escalated");
  assert.equal(d.remediation_actions[0].approved_by, "SRE");
  assert.equal(app.knowledge().length, 8);
  assert.equal(
    app.overview().services["payment-worker"].active_faults.length,
    1,
  );
});
