import { useState } from "react";
import {
  Check,
  X,
  PencilLine,
  GitCommitHorizontal,
  LockKeyhole,
} from "lucide-react";
import {
  actions,
  type Detail,
  type Doc,
  type Incident,
  type Plan,
  type Trace,
} from "../lib/types";
import { decision } from "../lib/contract";
const states = {
  open: ["新建", "amber"],
  investigating: ["调查中", "cyan"],
  pending_approval: ["待审批", "pendingText"],
  remediating: ["修复中", "cyan"],
  verifying: ["验证中", "cyan"],
  resolved: ["已恢复", "green"],
  advisory: ["人工分诊", "amber"],
  escalated: ["已升级", "red"],
};
export function Status({ value }: { value: Incident["status"] }) {
  const [text, color] = states[value];
  return <span className={color}>● {text}</span>;
}
export function money(n: number | null) {
  if (n === null) return "N/A";
  return "$" + n.toFixed(8).replace(/0{1,4}$/, "");
}
function Evidence({ refs }: { refs: string[] }) {
  if (!refs.length) return null;
  return (
    <details>
      <summary>证据链 · {refs.length}</summary>
      <div className="refs">
        {refs.map((ref) => (
          <code key={ref}>{ref}</code>
        ))}
      </div>
    </details>
  );
}
function summary(t: Trace, item: Detail, i: number) {
  const action = item.remediation_actions.at(-1);
  switch (t.node_name) {
    case "log_analyst":
      return t.evidence_refs[0]?.slice(4);
    case "metric_analyst":
      return t.evidence_refs[0]?.slice(7);
    case "knowledge_rag":
      return "命中定位与处置手册 · " + t.evidence_refs.join(" / ");
    case "rca_synthesizer":
      return t.evidence_refs[0]?.startsWith("metric:")
        ? "补充连接池占用证据，重新提交诊断"
        : "关联日志、遥测与处置手册，提交根因假设";
    case "critic_validator":
      return t.evidence_refs.length ? (
        item.root_cause?.claims[0]?.statement
      ) : (
        <span className="red">已打回 · 缺少连接池占用引用，需重新取证</span>
      );
    case "execute":
      return "已执行白名单动作 · " + action?.action_type;
    case "ingest":
    case "triage_node":
      return (
        item.severity +
        " · " +
        item.service_name +
        " · " +
        item.alerts.length +
        " 条告警"
      );
    case "investigate_node":
      return "已采集 " + t.evidence_refs.length + " 条现场证据";
    case "critic_node":
      return t.evidence_refs.length ? (
        (item.root_cause?.claims.map((c) => c.statement).join(" / ") ??
          "证据校验通过")
      ) : (
        <span className="red">
          拦截 · 诊断格式或证据引用未通过校验
          {item.traces
            .slice(i + 1)
            .some((x) => x.node_name === "investigate_node")
            ? "，已打回重查"
            : ""}
        </span>
      );
    case "advisory_node":
      return item.root_cause?.advisory ?? "人工分诊建议";
    case "remediate_node": {
      if (!action) return "修复计划校验中";
      if (action.decision === "modify" && !action.original_plan)
        return "旧记录未保留原提案";
      const original = action.original_plan ?? action.parameters;
      return (
        <>
          <span>模型原提案 · {original.action_type}</span> ·{" "}
          {original.target_service} · {original.risk_level} ·{" "}
          {original.rollback_plan}
        </>
      );
    }
    case "approval_gate":
      return item.traces
        .slice(0, i)
        .some((x) => x.node_name === "approval_gate")
        ? action?.approval_status === "rejected"
          ? "人工拒绝"
          : "人工批准"
        : "已请求人工审批";
    case "execute_and_verify_node":
      return action?.execution_result && "verified" in action.execution_result
        ? action.execution_result.verified
          ? "恢复验证通过"
          : "恢复验证失败"
        : "等待验证结果";
    default:
      return "执行异常，请人工排查";
  }
}
export function Flow({ item }: { item?: Detail }) {
  if (!item?.traces.length)
    return (
      <div className="empty">
        <GitCommitHorizontal />
        {item ? "等待首个节点返回" : "选中事件后查看执行记录"}
      </div>
    );
  return (
    <ol>
      {item.traces.map((t, i) => {
        const name = t.node_name.replace(/_node$/, "");
        const round = item.traces
          .slice(0, i + 1)
          .filter((x) => x.node_name === t.node_name).length;
        return (
          <li key={t.id}>
            <div className="flex items-center flex-wrap gap-2">
              <strong>{name}</strong>
              {t.model_tier && (
                <b
                  className={
                    t.model_tier === "strong" ? "tier amber" : "tier cyan"
                  }
                  title={t.model_name ?? undefined}
                >
                  {t.model_tier.toUpperCase()}
                </b>
              )}
              {[
                "critic",
                "investigate",
                "critic_validator",
                "rca_synthesizer",
              ].includes(name) && (
                <small>
                  第 {round} 轮{round > 1 ? " · 重试" : ""}
                </small>
              )}
              <small className="ml-auto">
                {new Date(t.created_at).toLocaleTimeString("en-GB")}
              </small>
            </div>
            <p>{summary(t, item, i)}</p>
            <small>
              {t.latency_ms} ms
              {t.model_tier &&
                `　${(t.prompt_tokens ?? 0) + (t.completion_tokens ?? 0)} tokens　${money(t.estimated_cost_usd == null ? null : Number(t.estimated_cost_usd))}`}
            </small>
            <Evidence refs={t.evidence_refs} />
          </li>
        );
      })}
    </ol>
  );
}
type Props = {
  item?: Detail;
  disabled: boolean;
  busy: string;
  send: (body: ReturnType<typeof decision>) => void;
};
function Editor({
  plan,
  item,
  disabled,
  busy,
  send,
}: Props & { plan: Plan; item: Detail }) {
  const [operator, setOperator] = useState("local-operator");
  const [raw, edit] = useState(JSON.stringify(plan.parameters));
  const [action, choose] = useState(plan.action_type);
  const [rollback, change] = useState(plan.rollback_plan);
  const fault = item.alerts.find(
    (a) => a.service_name === plan.target_service,
  )?.alert_type;
  const options =
    fault && fault !== "threshold" ? actions[fault] : [plan.action_type];
  let problem = "",
    replacement: ReturnType<typeof decision> | undefined;
  try {
    replacement = decision(
      "modify",
      { ...plan, action_type: action, rollback_plan: rollback.trim() },
      raw,
      operator,
    );
  } catch (e) {
    problem = (e as Error).message;
  }
  const dirty =
    action !== plan.action_type ||
    rollback !== plan.rollback_plan ||
    raw !== JSON.stringify(plan.parameters);
  return (
    <fieldset disabled={disabled}>
      <label>
        审批人 approved_by
        <input
          maxLength={128}
          value={operator}
          onChange={(e) => setOperator(e.target.value)}
        />
      </label>
      <label>
        白名单动作
        <select
          value={action}
          onChange={(e) => choose(e.target.value as Plan["action_type"])}
        >
          {options.map((o) => (
            <option key={o}>{o}</option>
          ))}
        </select>
      </label>
      <label>
        回滚方案
        <textarea
          rows={2}
          value={rollback}
          onChange={(e) => change(e.target.value)}
        />
      </label>
      <label>
        参数 JSON
        <input
          value={raw}
          spellCheck={false}
          onChange={(e) => edit(e.target.value)}
          aria-invalid={!!problem}
        />
      </label>
      <p className={problem || !rollback.trim() ? "red" : "muted"}>
        {problem ||
          (!rollback.trim()
            ? "必须填写回滚方案。"
            : "当前仅支持 {}，修改后将执行完整替代计划。")}
      </p>
      <div className="buttons">
        <button
          className="primary"
          disabled={dirty}
          onClick={() => send(decision("approve", plan, raw, operator))}
        >
          <Check />
          {busy === "approve" ? "执行中…" : "批准执行"}
        </button>
        <button
          disabled={!replacement || !rollback.trim()}
          onClick={() => replacement && send(replacement)}
        >
          <PencilLine />
          {busy === "modify" ? "执行中…" : "修改并执行"}
        </button>
        <button
          className="red"
          onClick={() => send(decision("reject", plan, raw, operator))}
        >
          <X />
          拒绝
        </button>
      </div>
    </fieldset>
  );
}
export function Approval(props: Props) {
  const { item } = props;
  if (!item)
    return (
      <div className="empty">
        <LockKeyhole />
        暂无待审计划
      </div>
    );
  const action = item.remediation_actions.at(-1),
    plan = action?.modified_plan ?? action?.parameters,
    result = action?.execution_result;
  return (
    <article className="decision">
      <div className="flex justify-between">
        <strong>
          {item.severity} · {item.service_name}
        </strong>
        <Status value={item.status} />
      </div>
      {item.root_cause?.claims.map((claim, i) => (
        <div key={i}>
          <p>{claim.statement}</p>
          <Evidence refs={claim.evidence_refs} />
        </div>
      ))}
      {item.status === "advisory" && (
        <>
          <strong>人工分诊建议</strong>
          <p>{item.root_cause?.advisory}</p>
          <Evidence refs={item.evidence_refs} />
        </>
      )}
      {action?.approved_by && <p>审批人 · {action.approved_by}</p>}
      {plan && action && (
        <>
          <div className="rule">
            目标　<code>{plan.target_service}</code>　
            <span className={plan.risk_level === "high" ? "red" : "amber"}>
              {plan.risk_level.toUpperCase()} 风险
            </span>
          </div>
          {item.pending_approval && action.approval_status === "pending" ? (
            <Editor {...props} item={item} plan={plan} />
          ) : (
            <>
              {action.approval_status === "approved" && (
                <strong>获批执行计划</strong>
              )}
              <p>
                {plan.action_type} · {action.approval_status}
              </p>
              <p>回滚方案　{plan.rollback_plan}</p>
            </>
          )}
        </>
      )}
      {result && "verified" in result && (
        <p className={result.verified ? "green" : "red"}>
          {result.verified ? "已验证恢复" : "验证未通过"} · P95{" "}
          {result.metrics.p95_latency_ms} ms · 错误率{" "}
          {(result.metrics.error_rate * 100).toFixed(1)}%
        </p>
      )}
      {result && "verified" in result && result.upstream && (
        <p>
          order-gateway · 健康检查{result.upstream.health ? "通过" : "失败"} ·
          订单探测{result.upstream.order ? "通过" : "失败"}
        </p>
      )}
      {item.status === "escalated" && (
        <p className="red">已升级，请人工跟进。</p>
      )}
    </article>
  );
}
function content(text: string) {
  try {
    return JSON.stringify(JSON.parse(text), null, 2);
  } catch {
    return text;
  }
}
export function Knowledge({ docs }: { docs?: Doc[] }) {
  const [tab, switchTab] = useState<Doc["doc_type"]>("runbook");
  const list = docs?.filter((d) => d.doc_type === tab);
  return (
    <>
      <div className="tabs">
        {(["runbook", "postmortem"] as const).map((t) => (
          <button key={t} aria-pressed={tab === t} onClick={() => switchTab(t)}>
            {t === "runbook" ? "Runbook" : "Postmortem"}
          </button>
        ))}
      </div>
      {list?.length ? (
        list.map((d) => (
          <details className="doc" key={d.doc_id}>
            <summary>
              {d.title}
              <small>
                {d.doc_id.startsWith("pm-incident-") ? "自动沉淀" : "预置"} ·{" "}
                {d.service_name} · {d.doc_id}
              </small>
            </summary>
            <pre>{content(d.content)}</pre>
          </details>
        ))
      ) : (
        <p className="empty">{docs ? "暂无记录" : "等待知识库同步"}</p>
      )}
    </>
  );
}
