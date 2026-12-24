import type {
  Incident,
  Detail,
  Overview,
  Fault,
  Injection,
  Doc,
} from "./types";
import type { decision } from "./contract";
const base =
  (process.env.NEXT_PUBLIC_API_BASE_URL || "http://localhost:8000").replace(
    /\/+$/,
    "",
  ) + "/api";
async function request<T>(path: string, body?: unknown): Promise<T> {
  const r = await fetch(base + path, {
    signal: AbortSignal.timeout(
      body ? 45000 : path === "/overview" ? 22000 : 10000,
    ),
    cache: "no-store",
    ...(body
      ? {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        }
      : {}),
  });
  if (r.status === 409 && path.endsWith("/approve")) {
    const body = await r.json().catch(() => null);
    throw Error(
      typeof body?.detail === "string"
        ? body.detail
        : "审批冲突，请核对最新状态。",
    );
  }
  if (!r.ok)
    throw Error(
      r.status === 409
        ? "靶机已有故障，请先处理当前事件。"
        : r.status === 422
          ? "计划未通过后端校验。"
          : "接口异常 HTTP " + r.status,
    );
  return r.json();
}
import { actions } from "./types";
import type { Scenario } from "./demo-engine";

export const demoMode =
  process.env.NEXT_PUBLIC_DEMO_MODE === "1" ||
  (typeof window !== "undefined" &&
    new URLSearchParams(window.location.search).get("demo") === "1");
const replay = demoMode
  ? import("./demo-engine").then(({ createDemo }) => createDemo(actions))
  : null;
export const api = {
  history: async () => {
    if (!replay) return [];
    const engine = await replay;
    const now = Date.now();
    return Array.from({ length: 19 }, (_, i) =>
      engine.overview(now - (19 - i) * 2000),
    );
  },
  overview: () =>
    replay
      ? replay.then((app) => app.overview())
      : request<Overview>("/overview"),
  incidents: () =>
    replay
      ? replay.then((app) => app.incidents())
      : request<Incident[]>("/incidents"),
  detail: (id: number) =>
    replay
      ? replay.then((app) => app.detail(id))
      : request<Detail>("/incidents/" + id),
  stream: (id: number) =>
    new EventSource(base + "/incidents/" + id + "/stream"),
  inject: async (fault: Fault | Scenario) => {
    if (replay) {
      if (fault === "alert_storm" || fault === "downstream_timeout")
        throw Error("请选择演练场景");
      return (await replay).inject(fault);
    }
    if (fault === "memory_leak" || fault === "conn_pool")
      throw Error("仅 Demo 支持该场景");
    return request<Injection>("/faults/inject", { fault });
  },
  approve: (id: number, body: ReturnType<typeof decision>) =>
    replay
      ? replay.then((app) => app.approve(id, body))
      : request<Detail>("/incidents/" + id + "/approve", body),
  knowledge: () =>
    replay
      ? replay.then((app) => app.knowledge())
      : request<Doc[]>("/knowledge"),
};
