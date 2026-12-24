import { Network } from "lucide-react";
import { services, type Overview } from "../lib/types";

type Sample = Overview["services"][keyof Overview["services"]];
function state(m?: Sample) {
  if (!m) return ["muted", "未知"];
  if (m.status === "unreachable") return ["amber", "靶机降级"];
  if (m.active_faults.length) return ["red", "故障"];
  if (
    m.error_rate >= 0.1 ||
    m.p95_latency_ms >= 150 ||
    m.memory_mb >= 45 ||
    m.db_pool_usage >= 0.9
  )
    return ["amber", "告警"];
  return m.qps ? ["green", "健康"] : ["muted", "空闲"];
}
export function Health({ name, m }: { name: string; m?: Sample }) {
  const [tone, label] = state(m);
  return (
    <span className="health">
      {name} <span className={tone}>● {label}</span>
    </span>
  );
}
function Chart({
  values,
  unit,
  label,
}: {
  values: number[];
  unit: string;
  label: string;
}) {
  const max = Math.max(unit === "%" ? 100 : 150, ...values);
  const points = values.map((n, i) => [
    3 + 6 * (19 - values.length + i + 1),
    44 - (40 * n) / max,
  ]);
  const end = points.at(-1);
  const value = values.at(-1)?.toFixed(1) ?? "—";
  return (
    <div className="chart">
      <small>{label}</small>
      <b>
        {value} <small>{unit}</small>
      </b>
      <svg
        viewBox="0 0 120 48"
        role="img"
        aria-label={label + " " + value + unit}
      >
        {[4, 24, 44].map((y) => (
          <path
            key={y}
            d={"M0 " + y + "H120"}
            stroke="#293343"
            strokeDasharray="3 3"
          />
        ))}
        <polyline
          points={points.join(" ")}
          stroke="currentColor"
          strokeWidth="1.75"
          fill="none"
        />
        {end && <circle cx={end[0]} cy={end[1]} r="2.5" fill="currentColor" />}
      </svg>
    </div>
  );
}
const positions: Record<string, number[]> = {
  "order-gateway": [160, 22],
  "inventory-service": [78, 103],
  "payment-worker": [242, 103],
  postgres: [78, 181],
  redis: [242, 181],
};
function Topology({ data }: { data?: Overview }) {
  const edges = data?.topology ?? [];
  const nodes = new Set([
    ...(services as readonly string[]),
    ...edges.flatMap((e) => [e.source_service, e.target_service]),
  ]);
  const sources = new Set<string>(
    services.filter(
      (s) =>
        data &&
        !data.services[s].status &&
        data.services[s].active_faults.length,
    ),
  );
  const impact = new Set<string>();
  for (const r of data?.incidents ?? [])
    if (sources.has(r.service_name))
      r.root_cause?.blast_radius.forEach((s) => impact.add(s));
  for (const e of edges)
    if (
      sources.has(e.target_service) ||
      (data &&
        !data.services["order-gateway"].status &&
        data.services["order-gateway"].active_faults.includes("alert_storm") &&
        e.source_service === "order-gateway")
    )
      impact.add(
        e.source_service === "order-gateway" && sources.has(e.source_service)
          ? e.target_service
          : e.source_service,
      );
  return (
    <>
      <h2>
        <Network />
        服务依赖 <small>TOPOLOGY</small>
      </h2>
      <svg
        className="topology"
        role="img"
        aria-label={
          "故障源 " +
          [...sources].join(",") +
          " 影响范围 " +
          [...impact].join(",")
        }
        viewBox="0 0 320 210"
      >
        <defs>
          <marker
            id="arrow"
            markerWidth="6"
            markerHeight="6"
            refX="5"
            refY="3"
            orient="auto"
          >
            <path d="M0 0L6 3L0 6Z" fill="#97aac1" />
          </marker>
        </defs>
        {edges.map(
          ({ source_service: s, target_service: t, dependency_type: type }) => {
            if (!positions[s] || !positions[t]) return null;
            const [x, y] = positions[s],
              [u, v] = positions[t];
            return (
              <g key={s + t}>
                <path
                  d={`M${x},${y + 18} V${(y + v) / 2} H${u} V${v - 20}`}
                  fill="none"
                  stroke={
                    sources.has(s) || sources.has(t) ? "#ffbc65" : "#70829b"
                  }
                  strokeWidth="1.5"
                  markerEnd="url(#arrow)"
                />
                <text
                  x={u + 9}
                  y={(y + v) / 2 + 14}
                  fontSize="10"
                  fill="#a4b4c9"
                >
                  {type}
                </text>
              </g>
            );
          },
        )}
        {[...nodes].map((n) => {
          if (!positions[n]) return null;
          const [x, y] = positions[n],
            source = sources.has(n),
            affected = impact.has(n);
          return (
            <g
              key={n}
              className={source ? "red" : affected ? "amber" : "muted"}
            >
              <rect
                x={x - 73}
                y={y - 18}
                width="146"
                height="36"
                rx="5"
                fill={source ? "#381e28" : affected ? "#30271b" : "#161c28"}
                stroke={source || affected ? "currentColor" : "#374459"}
              />
              <text
                textAnchor="middle"
                x={x}
                y={y + 4}
                fontSize="12"
                fill={source || affected ? "currentColor" : "#e0e8f2"}
              >
                {n}
              </text>
            </g>
          );
        })}
      </svg>
      <div className="legend">
        <span className="red">■ 故障源</span>
        <span className="amber">■ 影响范围</span>
        <span>→ 调用方向</span>
      </div>
    </>
  );
}
export function Telemetry({ samples }: { samples: Overview[] }) {
  const data = samples.at(-1);
  return (
    <>
      {services.map((s) => {
        const latest = data?.services[s];
        if (latest?.status)
          return (
            <article className="sensor" key={s}>
              <strong>{s}</strong>
              <p className="amber">遥测不可用</p>
            </article>
          );
        const history = samples.flatMap(({ services }) =>
          services[s].status ? [] : [services[s]],
        );
        return (
          <article className="sensor" key={s}>
            <div className="flex justify-between">
              <strong>{s}</strong>
              <small>
                {latest
                  ? new Date(latest.timestamp).toLocaleTimeString("en-GB")
                  : "--:--:--"}
              </small>
            </div>
            <div className="grid grid-cols-2 gap-5">
              <Chart
                values={history.map((x) => x.p95_latency_ms)}
                label="P95 延迟"
                unit="ms"
              />
              <Chart
                values={history.map((x) => x.error_rate * 100)}
                label="错误率"
                unit="%"
              />
            </div>
          </article>
        );
      })}
      <Topology data={data} />
    </>
  );
}
