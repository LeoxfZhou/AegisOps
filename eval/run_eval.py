"""Read-only evaluation. No approval, remediation execution or database writes."""

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "backend"))
from aegisops.config import SERVICES, Settings
from aegisops.db import MemoryRepository
from aegisops.detector import ACTIONS
from aegisops.graph import Engine
from aegisops.llm_router import LLMTransportError, OpenAIClient, Router
from aegisops.rag import document_text, embed, rrf, tokens

OFFLINE = "MODE: OFFLINE_DRY_RUN (deterministic stub, not live LLM metrics)"


class Index:
    def __init__(self, db):
        sql = (ROOT / "db/init.sql").read_text()
        rows = re.findall(
            r"\('([^']+)','(?:runbook|postmortem)','([^']+)','([^']+)',\s*'([^']+)',ARRAY",
            sql,
        )
        self.docs = {
            key: {"doc_id": key, "title": t, "service_name": s, "content": c}
            for key, t, s, c in rows
        }
        if len(self.docs) != 8:
            raise ValueError(
                "Expected eight knowledge_docs seed rows, check SQL format"
            )
        self.db = db
        db.execute("CREATE VIRTUAL TABLE docs USING fts5(id UNINDEXED, body)")
        self.vectors = {}
        for key, d in self.docs.items():
            text = document_text(d)
            db.execute("INSERT INTO docs VALUES (?,?)", (key, " ".join(tokens(text))))
            self.vectors[key] = embed(text)

    def rank(self, query):
        q = embed(query)
        vector = sorted(
            self.docs, key=lambda k: -sum(a * b for a, b in zip(q, self.vectors[k]))
        )
        terms = " OR ".join(f'"{word}"' for word in sorted(set(tokens(query))))
        lexical = [
            r[0]
            for r in self.db.execute(
                "SELECT id FROM docs WHERE docs MATCH ? ORDER BY rank,id", (terms,)
            )
        ]
        return vector[:3], rrf(lexical, vector)[:3]


class Stub:
    def complete(self, model, node, data):
        if node == "triage":
            result = {"severity": "P1"}
        elif node == "remediate":
            result = {"action_type": data["actions"][0]}
        else:
            logs = data["evidence"]["logs"]
            row = logs[-2] if "severity" in data["evidence"] else logs[0]
            ref = "log_id:" + row["log_id"]
            if "重试预算耗尽" in logs[-1]["message"]:
                ref = "log_id:unknown"
            result = {
                "claims": [{"statement": row["service_name"], "evidence_refs": [ref]}]
            }
        return result, len(json.dumps(data, ensure_ascii=False)) // 3, 32


class Recorder(Router):
    def __init__(self, cfg, client):
        super().__init__(cfg, client)
        self.calls = []
        self.raw = None

    def call(self, node, data):
        result, stats = super().call(node, data)
        if isinstance(self.client, Stub):
            stats["latency_ms"] = 40 if stats["model_name"] == "stub-fast" else 100
        if self.cfg.fast_model == self.cfg.strong_model:
            stats["model_tier"] = "strong"
        self.calls.append(dict(node=node, **stats))
        if node == "critic":
            self.raw = result
        return result, stats


def diagnose(router, case, docs, multi):
    evidence = {k: case[k] for k in ("metrics_snapshot", "logs", "change_events")}
    evidence["docs"] = docs
    refs = ["log_id:" + l["log_id"] for l in case["logs"]]
    refs += ["doc_id:" + d["doc_id"] for d in docs]
    refs += ["commit_sha:" + c["commit_sha"] for c in case["change_events"]]
    service = case["service_name"]
    if multi:
        triage, _ = router.call("triage", {"alerts": evidence})
        evidence["severity"] = triage["severity"]
    evidence["task"] = (
        "Return exactly one claim. statement must be the exact root cause service from "
        + ", ".join(SERVICES)
        + ". The reporting service may differ."
    )
    state = {"service": service, "evidence": evidence, "refs": refs, "attempts": 1}
    if multi:
        repo = MemoryRepository([])
        incident = repo.create("eval", service, [])
        engine = Engine(repo, None, router, None)
        claims = engine.critic_node(dict(state, id=incident, radius={}))["claims"]
    else:
        router.call("critic", state)
        claims = router.raw.get("claims", [])
    if router.raw is None:
        raise ValueError("Invalid Critic response")
    raw = router.raw.get("claims", [])
    if not isinstance(raw, list):
        raw = claims = []
    citations = [c.get("evidence_refs") if isinstance(c, dict) else None for c in raw]
    invalid = any(
        not isinstance(x, list) or not x or any(r not in refs for r in x)
        for x in citations
    )
    pred = (
        claims[0].get("statement")
        if len(claims) == 1 and isinstance(claims[0], dict)
        else None
    )
    if multi:
        # Keep the routing workload fixed even for rejected claims. No plan is executed.
        router.call(
            "remediate",
            {
                "service": pred,
                "actions": [a for group in ACTIONS.values() for a in group],
                "claims": claims,
                "docs": docs,
            },
        )
    return {
        "prediction": pred if pred in SERVICES else None,
        "unsupported": invalid,
        "blocked": invalid and multi and not claims,
        "citations": citations,
    }


def evaluate(cfg, client, index, cases):
    strong = cfg.model_copy(
        update={
            f"fast_{k}": getattr(cfg, f"strong_{k}")
            for k in ("model", "input_price", "output_price")
        }
    )
    rows = []
    for case in cases:
        vector, hybrid = index.rank(" ".join(x["message"] for x in case["logs"]))
        docs = [index.docs[k] for k in hybrid]
        row = {
            k: v for k, v in case.items() if k.startswith("expected_") or k == "case_id"
        }
        row.update(vector=vector, hybrid=hybrid)
        row["single"] = diagnose(Recorder(cfg, client), case, docs, False)
        for arm, settings in (("strong", strong), ("routed", cfg)):
            router = Recorder(settings, client)
            row["multi" if arm == "routed" else "multi_strong"] = diagnose(
                router, case, docs, True
            )
            row[arm] = router.calls
        rows.append(row)
    n = len(rows)
    retrieval = {
        a: {
            f"top_{k}": sum(r["expected_runbook_doc_id"] in r[a][:k] for r in rows) / n
            for k in (1, 3)
        }
        for a in ("vector", "hybrid")
    }
    diagnosis = {}
    for a in ("single", "multi"):
        unsupported = sum(r[a]["unsupported"] for r in rows)
        blocked = sum(r[a]["blocked"] for r in rows)
        diagnosis[a] = {
            "accuracy": sum(
                r[a]["prediction"] == r["expected_root_cause_service"] for r in rows
            )
            / n,
            "unsupported": unsupported,
            "blocked": blocked,
            "block_rate": blocked / unsupported if unsupported else None,
        }
    routing = {}
    for a in ("strong", "routed"):
        calls = [c for r in rows for c in r[a]]
        priced = all(c["estimated_cost_usd"] is not None for c in calls)
        usage = all(c["usage_known"] for c in calls)
        routing[a] = {
            "tokens": sum(c["prompt_tokens"] + c["completion_tokens"] for c in calls)
            if usage
            else None,
            "usd": round(sum(c["estimated_cost_usd"] for c in calls), 8)
            if priced and usage
            else None,
            "avg_ms": sum(c["latency_ms"] for c in calls) / n,
        }
    return {
        "mode": OFFLINE if isinstance(client, Stub) else "MODE: LIVE",
        "retrieval": retrieval,
        "diagnosis": diagnosis,
        "routing": routing,
        "cases": rows,
    }


def markdown(report):
    lines = [
        report["mode"],
        "",
        f"# AegisOps 评测 · {len(report['cases'])} 条合成事件",
        "",
        "## Runbook 召回率（SQLite FTS5 + 后端哈希向量与 RRF）",
        "",
    ]
    for a, name in [("vector", "Vector-only"), ("hybrid", "Hybrid")]:
        s = report["retrieval"][a]
        lines.append(f"- {name} · Top-1 {s['top_1']:.1%} / Top-3 {s['top_3']:.1%}")
    lines += ["", "## 根因服务与无证据拦截", ""]
    for a, name in [
        ("single", "Single-pass baseline"),
        ("multi", "Multi-Agent + Critic"),
    ]:
        s = report["diagnosis"][a]
        rate = "N/A" if s["block_rate"] is None else f"{s['block_rate']:.1%}"
        lines.append(
            f"- {name} · 准确率 {s['accuracy']:.1%} · 拦截率 {rate} ({s['blocked']}/{s['unsupported']})"
        )
    lines += [
        "",
        "无证据指非空断言缺引用或引用不存在。按事件计数，空断言不进入分母。未评估引用语义。",
        "",
        "## 三次串行调用的成本及平均延迟",
        "",
    ]
    for a, name in [("strong", "All-Strong"), ("routed", "Cost-Aware (Fast+Strong)")]:
        s = report["routing"][a]
        lines.append(
            f"- {name} · {s['tokens'] or 'N/A'} tokens · USD {s['usd'] if s['usd'] is not None else 'N/A'} · {s['avg_ms']:.1f} ms/事件"
        )
    lines += ["", "缺用量或单价时成本为 N/A。离线用量、价格和延迟均为模拟值。"]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", required=True, choices=["offline", "live"])
    parser.add_argument("--output-dir", type=Path, default=HERE / "reports")
    args = parser.parse_args()
    with httpx.Client(trust_env=args.mode == "live") as http:
        if args.mode == "live":
            try:
                cfg = Settings()
            except ValueError:
                parser.error(
                    "Invalid live settings. Check LLM_API_KEY and model configuration."
                )
            if not cfg.llm_api_key.get_secret_value().strip():
                parser.error("LLM_API_KEY is required for live evaluation")
            if not cfg.llm_base_url.strip() or cfg.fast_model == cfg.strong_model:
                parser.error("Set LLM_BASE_URL and distinct FAST_MODEL / STRONG_MODEL")
            client = OpenAIClient(cfg, http)
        else:
            cfg = Settings.model_construct(
                fast_model="stub-fast",
                strong_model="stub-strong",
                fast_input_price=1,
                fast_output_price=2,
                strong_input_price=5,
                strong_output_price=10,
            )
            client = Stub()
        db = sqlite3.connect(":memory:")
        try:
            report = evaluate(
                cfg,
                client,
                Index(db),
                json.loads((HERE / "golden_dataset.json").read_text()),
            )
        except (
            LLMTransportError,
            IndexError,
            httpx.HTTPError,
            KeyError,
            ValueError,
            TypeError,
            AttributeError,
        ) as exc:
            parser.error(
                f"{args.mode} evaluation failed ({type(exc).__name__}), no fallback"
            )
        finally:
            db.close()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    out = args.output_dir / args.mode
    out.with_suffix(".json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    )
    out.with_suffix(".md").write_text(markdown(report))
    print(report["mode"], out.with_suffix(".json"), out.with_suffix(".md"), sep="\n")


if __name__ == "__main__":
    main()
