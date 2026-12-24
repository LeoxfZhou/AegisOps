"use client";
import { useState, useEffect, useRef } from "react";
import {
  ShieldHalf,
  DatabaseZap,
  FileWarning,
  TimerOff,
  RadioTower,
  BookOpen,
  Activity,
  ShieldCheck,
  Workflow,
  ListFilter,
} from "lucide-react";
import type { Scenario } from "../lib/demo-engine";
import { api, demoMode } from "../lib/api";
import { pick, merge, totalCost } from "../lib/contract";
import {
  services,
  type Detail,
  type Doc,
  type Overview,
  type Incident,
  type Fault,
  type Trace,
} from "../lib/types";
import { Health, Telemetry } from "./telemetry";
import { Approval, Flow, Knowledge, Status, money } from "./response";

const faults = [
  ["slow_sql", "慢 SQL", DatabaseZap],
  ["bad_config", "错误发版", FileWarning],
  ["downstream_timeout", "下游超时", TimerOff],
  ["alert_storm", "告警风暴", RadioTower],
] as const;
const demoFaults = [
  faults[0],
  faults[1],
  ["conn_pool", "连接池耗尽", DatabaseZap],
  ["memory_leak", "内存泄漏", TimerOff],
] as const;
const size = 5;
const terminal = ["resolved", "escalated", "advisory"];
export default function Page() {
  const [samples, setSamples] = useState<Overview[]>([]);
  const [rows, setRows] = useState<Incident[]>([]);
  const [details, setDetails] = useState<Record<number, Detail>>({});
  const [docs, setDocs] = useState<Doc[]>();
  const [online, setOnline] = useState<boolean>();
  const [selected, select] = useState<number>();
  const [page, setPage] = useState(0);
  const [error, report] = useState("");
  const [busy, lock] = useState("");
  const [revision, refresh] = useState(0);
  const [partial, warn] = useState(false);
  const cache = useRef<Record<number, Detail>>({});
  const [overviewFailed, setOverviewFailed] = useState(false);
  const confirmed = useRef(new Set<number>());
  const lastSample = useRef(-Infinity);
  const current = samples.at(-1);
  const id = selected ?? rows[0]?.id;
  const item = details[id];
  const visible = rows.slice(page * size, page * size + size);
  const demo = online && demoMode;
  const streaming =
    !demoMode &&
    online &&
    !!item &&
    ![...terminal, "pending_approval"].includes(item?.status ?? "");
  function save(data: Detail) {
    // An older poll can finish just after an approval response.
    const previous = cache.current[data.id];
    if (
      previous?.dedup_key === data.dedup_key &&
      terminal.includes(previous.status) &&
      previous.status !== data.status
    )
      return;
    cache.current[data.id] = data;
    setDetails((old) => ({
      ...old,
      [data.id]: {
        ...data,
        traces: merge(data.id, data.traces, old[data.id]?.traces ?? []),
      },
    }));
  }
  useEffect(() => {
    let dead = false,
      timer: number;
    async function collect() {
      try {
        const baseline =
          demoMode && lastSample.current === -Infinity
            ? await api.history()
            : [];
        const snapshot = await api.overview();
        if (dead) return;
        setOverviewFailed(false);
        if (performance.now() - lastSample.current >= 1900) {
          setSamples((s) => [
            ...(s.length ? s.slice(-19) : baseline),
            snapshot,
          ]);
          lastSample.current = performance.now();
        } else setSamples((s) => [...s.slice(0, -1), snapshot]);
      } catch {
        if (!dead) setOverviewFailed(true);
      }
      if (!dead) timer = window.setTimeout(collect, 2000);
    }
    void collect();
    return () => {
      dead = true;
      clearTimeout(timer);
    };
  }, [online, revision]);
  useEffect(() => {
    let dead = false,
      timer: number,
      errors = 0,
      tick = 0;
    async function poll() {
      const start = performance.now();
      try {
        const list = await api.incidents();
        if (dead) return;
        errors = 0;
        setOnline(true);
        setRows(list);
        if (!selected && list.length) select(list[0].id);
        const ids = new Set(
          list.slice(page * size, page * size + size).map((r) => r.id),
        );
        if (selected && list.some((row) => row.id === selected))
          ids.add(selected);
        const requests: Promise<void>[] = [];
        for (const key of ids) {
          if (confirmed.current.has(key)) continue;
          requests.push(
            api.detail(key).then((data) => {
              if (dead) return;
              // Confirm a terminal snapshot with one additional detail read.
              if (
                terminal.includes(data.status) &&
                cache.current[key]?.status === data.status
              )
                confirmed.current.add(key);
              save(data);
            }),
          );
        }
        if (demoMode || tick++ % 5 === 0)
          requests.push(
            api.knowledge().then((data) => {
              if (!dead) setDocs(data);
            }),
          );
        const results = await Promise.allSettled(requests);
        if (!dead) warn(results.some((r) => r.status === "rejected"));
      } catch {
        if (!dead) {
          setOnline(false);
          errors++;
        }
      }
      if (!dead)
        timer = window.setTimeout(
          poll,
          errors
            ? Math.min(30000, 2000 * 2 ** errors)
            : demoMode
              ? 300
              : Math.max(100, 2000 - (performance.now() - start)),
        );
    }

    void poll();
    return () => {
      dead = true;
      clearTimeout(timer);
    };
  }, [selected, page, revision]);
  useEffect(() => {
    if (!streaming) return;
    const source = api.stream(id);

    let dead = false;
    source.addEventListener("trace", (event) => {
      const trace: Trace = JSON.parse(event.data);
      if (dead) return;
      setDetails((old) =>
        old[id]
          ? {
              ...old,
              [id]: { ...old[id], traces: merge(id, old[id].traces, [trace]) },
            }
          : old,
      );
    });
    source.addEventListener("status", () => {
      source.close();
      if (!dead) refresh((n) => n + 1);
    });
    // Native EventSource retries transient disconnects with Last-Event-ID.
    // The incidents poll closes this subscription when the backend goes offline.
    return () => {
      dead = true;
      source.close();
    };
  }, [id, streaming]);
  async function run(name: string, work: () => Promise<void>) {
    lock(name);
    report("");
    try {
      await work();
    } catch (e) {
      report(
        e instanceof Error && e.name === "Error"
          ? e.message
          : "请求中断，操作结果未知，请刷新核对后再试。",
      );
    } finally {
      lock("");
      refresh((n) => n + 1);
    }
  }
  function inject(fault: Fault | Scenario) {
    return run(fault, async () => {
      const result = await api.inject(fault);
      const list = await api.incidents();
      const key = demoMode
        ? result.incident_ids[0]
        : pick(result, fault as Fault, list);
      if (!key) throw Error("注入已提交，暂未匹配到对应事件，请检查列表。");
      setRows(list);
      select(key);
      setPage(Math.floor(list.findIndex((r) => r.id === key) / size));
    });
  }
  return (
    <>
      <header>
        {demo && (
          <div className="bar demo-banner">
            <strong>
              Interactive Demo Mode · Simulated Replay (Zero API Cost)
            </strong>
            <button onClick={() => window.location.reload()}>Reset Demo</button>
          </div>
        )}
        <div className="bar">
          <h1>
            <ShieldHalf size={24} />
            AegisOps <span>War Room</span>
          </h1>
          <span
            className={online ? "green" : online === false ? "red" : "muted"}
            role="status"
          >
            ●{" "}
            {online
              ? demo
                ? "模拟在线"
                : "后端在线"
              : online === false
                ? "离线 · 自动重连"
                : "正在连接"}
          </span>
          <div className="fleet">
            {services.map((s) => (
              <Health
                key={s}
                name={s}
                m={online ? current?.services[s] : undefined}
              />
            ))}
          </div>
        </div>
        <div className="bar tools">
          <strong>故障注入</strong>
          {(demo ? demoFaults : faults).map(([fault, label, Icon]) => (
            <button
              key={fault}
              disabled={!online || !!busy}
              onClick={() => inject(fault)}
            >
              <Icon size={15} />
              {busy === fault ? "注入中…" : label}
            </button>
          ))}
          <small className="ml-auto">
            {demo ? "REPLAY　/　BROWSER" : "SANDBOX　/　LOCAL"}
          </small>
        </div>
      </header>
      {online === false && (
        <aside role="status">
          无法连接后端，请检查 API 地址与服务。
          {current ? "保留上次快照，操作已暂停。" : ""}{" "}
          <button onClick={() => refresh((n) => n + 1)}>立即重试</button>
        </aside>
      )}
      {overviewFailed && online && <aside>总览暂不可用，将自动重试。</aside>}
      {partial && online && (
        <aside>部分详情或知识库暂不可用，将自动重试。</aside>
      )}
      {error && (
        <aside role="alert">
          {error} <button onClick={() => report("")}>关闭</button>
        </aside>
      )}
      <main>
        <div>
          <section>
            <h2>
              <Activity />
              实时遥测 <small>2 s · {samples.length}/20</small>
            </h2>
            <Telemetry samples={samples} />
          </section>
        </div>
        <div>
          <section>
            <h2>
              <ListFilter />
              事件队列 <small>{rows.length} INCIDENTS</small>
            </h2>
            <div className="line labels">
              <span>ID / 主服务</span>
              <span>告警</span>
              <span>状态</span>
              <span>累计耗时</span>
              <span>估算费用</span>
            </div>
            {visible.map((r) => {
              const d = details[r.id],
                traces = d?.traces;
              return (
                <button
                  className="line"
                  key={r.id}
                  aria-pressed={r.id === id}
                  disabled={!!busy}
                  onClick={() => {
                    select(r.id);
                    report("");
                  }}
                >
                  <span>
                    #{r.id} <b>{r.service_name}</b>
                  </span>
                  <span>{d?.alerts.length ?? "—"}</span>
                  <Status value={d?.status ?? r.status} />
                  <span>
                    {traces
                      ? traces.reduce((a, t) => a + t.latency_ms, 0) + " ms"
                      : "—"}
                  </span>
                  <span>{traces ? money(totalCost(traces)) : "—"}</span>
                </button>
              );
            })}
            {!rows.length && (
              <p className="empty">
                {online
                  ? "暂无事件，选择上方故障进行演练。"
                  : "等待后端同步事件"}
              </p>
            )}
            {rows.length > size && (
              <div className="pager">
                <button disabled={!page} onClick={() => setPage(page - 1)}>
                  上一页
                </button>
                {page + 1} / {Math.ceil(rows.length / size)}
                <button
                  disabled={(page + 1) * size >= rows.length}
                  onClick={() => setPage(page + 1)}
                >
                  下一页
                </button>
              </div>
            )}
          </section>
          <section>
            <h2>
              <Workflow />
              Agent 执行流 <small>{id ? "#" + id + " · " : ""}LANGGRAPH</small>
            </h2>
            <Flow item={item} />
          </section>
        </div>
        <div>
          <section className={item?.pending_approval ? "pending" : ""}>
            <h2>
              <ShieldCheck />
              人工审批 <small>HITL {id ? " / #" + id : ""}</small>
            </h2>
            <Approval
              key={id}
              item={item}
              disabled={
                !online ||
                !!busy ||
                !rows.some(
                  (row) => row.id === id && row.status === "pending_approval",
                )
              }
              busy={busy}
              send={(body) =>
                run(body.decision, async () =>
                  save(await api.approve(id, body)),
                )
              }
            />
          </section>
          <section>
            <h2>
              <BookOpen />
              知识与记忆库 <small>{docs?.length ?? "—"} DOCS</small>
            </h2>
            <Knowledge docs={docs} />
          </section>
        </div>
      </main>
    </>
  );
}
