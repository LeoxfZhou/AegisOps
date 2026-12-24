import { chromium } from "playwright-core";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtemp } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import assert from "node:assert/strict";
const dir = await mkdtemp(join(tmpdir(), "war-room-"));
console.log(dir);
const children = [];
async function start(command, args, ready, env = {}) {
  const child = spawn(command, args, { env: { ...process.env, ...env } });
  children.push(child);
  await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(Error("startup timeout")), 30000);
    child.on("exit", (code) => {
      clearTimeout(timer);
      reject(Error("server exited " + code));
    });
    for (const stream of [child.stdout, child.stderr])
      stream.on("data", (chunk) => {
        console.log(String(chunk).trim());
        if (String(chunk).includes(ready)) {
          clearTimeout(timer);
          resolve();
        }
      });
  });
}
let browser;
try {
  await start(
    "node",
    [
      "node_modules/next/dist/bin/next",
      "start",
      "-H",
      "127.0.0.1",
      "-p",
      "3000",
    ],
    "Ready",
  );
  browser = await chromium.launch({ executablePath: process.env.CHROME_BIN });
  const page = await browser.newPage({
    viewport: { width: 1280, height: 920 },
  });
  page.setDefaultTimeout(12000);
  const errors = [],
    requests = [];
  page.on("pageerror", (e) => errors.push(e.message));
  page.on("request", (r) => requests.push(r.url()));

  await page.route("**/api/**", (route) => route.abort());
  await page.goto("http://localhost:3000");
  const button = (name) => page.getByRole("button", { name, exact: true });
  const wait = (text) => page.getByText(text).first().waitFor();
  await wait("离线 · 自动重连");
  assert.ok(await button("慢 SQL").isDisabled());
  await start(
    "../backend/.venv/bin/python",
    ["tests/rig.py"],
    "Uvicorn running",
    {
      PYTHONPATH: "../backend:../backend/tests:../sandbox-app",
      PYTHONDONTWRITEBYTECODE: "1",
    },
  );
  await page.route("http://localhost:8000/**", (route) =>
    route.continue({
      url: route.request().url().replace("localhost:8000", "127.0.0.1:18080"),
    }),
  );
  const overview = "**/api/overview";
  await page.route(overview, async (route) => {
    const response = await route.fetch({
      url: "http://127.0.0.1:18080/api/overview",
    });
    const json = await response.json();
    json.services["payment-worker"] = { status: "unreachable" };
    await route.fulfill({ response, json });
  });
  await button("立即重试").click();
  await wait("靶机降级");
  await wait("后端在线");
  await button("告警风暴").click();
  await wait("拦截");
  await wait("第 2 轮");
  await button("批准执行").waitFor();
  assert.ok(requests.some((u) => u.endsWith("/stream")));
  await page.unroute(overview);
  await page.route(overview, (route) => route.abort());
  await wait("总览暂不可用");
  assert.ok(await button("批准执行").isEnabled());
  await page.unroute(overview);
  await page.locator("button.line").getByText("N/A").first().waitFor();
  await page
    .locator("li")
    .filter({ hasText: "remediate" })
    .getByText(/N\/A/)
    .waitFor();
  await page.locator(".decision summary").first().click();
  for (const width of [1280, 1440, 390, 640]) {
    await page.setViewportSize({ width, height: 920 });
    assert.ok(
      await page.evaluate(
        () => document.documentElement.scrollWidth <= innerWidth,
      ),
    );
    await page.screenshot({ path: join(dir, width + ".png"), fullPage: true });
  }
  await page.setViewportSize({ width: 1280, height: 920 });
  await button("批准执行").click();
  await wait("已验证恢复");
  await button("Postmortem").click();
  await wait("pm-incident-1");
  await page.reload();
  await wait("已验证恢复");
  await button("慢 SQL").click();
  await page.getByLabel("参数 JSON").fill('{"x":1}');
  assert.ok(await button("修改并执行").isDisabled());
  await page.getByLabel("参数 JSON").fill("{}");
  await page.getByLabel("白名单动作").selectOption("tune_db_pool");
  await page.getByLabel("审批人 approved_by").fill("operator-9");
  await button("修改并执行").click();
  await wait("tune_db_pool · approved");
  await wait("已验证恢复");
  await page.reload();
  await wait("模型原提案 · terminate_slow_queries");
  await wait("tune_db_pool · approved");
  await wait("审批人 · operator-9");
  await wait("订单探测通过");
  await button("下游超时").click();
  await button("批准执行").click();
  await wait("reset_worker_state · approved");
  await wait("已验证恢复");
  await button("错误发版").click();
  for (const detail of ["Fault instance changed", "Approval already handled"]) {
    await page.route(
      "**/approve",
      (route) =>
        route.fulfill({
          status: 409,
          json: { detail },
          headers: { "access-control-allow-origin": "http://localhost:3000" },
        }),
      { times: 1 },
    );
    await button("批准执行").click();
    await wait(detail);
    await button("关闭").click();
  }
  let reads = 0; // The approval response already carried the first terminal snapshot.
  await page.route("**/api/incidents/4", async (route) => {
    const response = await route.fetch({
      url: "http://127.0.0.1:18080/api/incidents/4",
    });
    const json = await response.json();
    if (json.status === "escalated" && ++reads === 1) {
      const trace = {
        ...json.traces.at(-1),
        id: 999,
        node_name: "failed_late",
      };
      json.traces.push(trace, trace);
    }
    await route.fulfill({ response, json });
  });
  await button("拒绝").click();
  await wait("rollback_config · rejected");
  await wait("failed_late");
  assert.equal(await page.getByText("failed_late").count(), 1);
  await page.locator("button.line").filter({ hasText: /#1\b/ }).click();
  await wait("clear_alert_storm · approved");
  assert.equal(
    await page.locator("li strong").filter({ hasText: "critic" }).count(),
    2,
  );
  assert.ok(requests.some((u) => u.endsWith("/stream")));
  const advisory = await page.request.post(
    "http://127.0.0.1:18080/test/threshold",
  );
  assert.equal(advisory.status(), 200);
  await page.reload();
  await wait("人工分诊建议");
  await wait("请值班人员复核");
  assert.equal(await button("批准执行").count(), 0);
  assert.equal(await page.getByText("执行异常，请人工排查").count(), 0);
  assert.deepEqual(errors, []);
  console.log(
    "PASS",
    browser.version(),
    "offline, reconnect, four injections, SSE, retry, approval, postmortem, reload, modify, reject, recovery, widths, degradation, N/A, plans, operator, conflicts, terminal trace, advisory",
  );
} finally {
  await browser?.close();
  for (const child of children.reverse())
    if (child.exitCode === null && child.kill()) await once(child, "exit");
}
