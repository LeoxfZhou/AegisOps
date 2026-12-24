from copy import deepcopy
from datetime import UTC, datetime, timedelta
from threading import RLock
from uuid import uuid4

from psycopg.types.json import Jsonb

from .rag import document_text, embed, hybrid, rrf


def now():
    return datetime.now(UTC).isoformat()


def new_alerts(root, existing, incoming):
    # The original root is immutable approval evidence. Peer readings fluctuate.
    def identity(a):
        payload = a["payload"]
        metric = a.get("metric_name", payload.get("metric_name"))
        if metric is None:
            metric = tuple(sorted(payload.get("signals", [])))
        message = a.get("message", payload.get("message", a["alert_type"]))
        return a["service_name"], metric, message

    seen = {identity(a) for a in existing}
    has_root = any(a["service_name"] == root for a in existing)
    for alert in incoming:
        payload = dict(alert["payload"])
        for field in ("metric_name", "message"):
            if field in alert:
                payload[field] = alert[field]
        alert = dict(alert, payload=payload)
        key = identity(alert)
        if key in seen or (has_root and alert["service_name"] == root):
            continue
        seen.add(key)
        has_root |= alert["service_name"] == root
        yield alert


def enrich(item):
    item["evidence_refs"] = sorted(
        {ref for t in item["traces"] for ref in t["evidence_refs"]}
    )
    item["pending_approval"] = item["status"] == "pending_approval"
    return item


class MemoryRepository:
    def __init__(self, edges, changes=()):
        self.edges = edges
        self.events = changes
        self.items = {}
        self.knowledge = {}
        self.lock = RLock()

    def topology(self):
        return self.edges

    def changes(self, s):
        return [c for c in self.events if c["service_name"] == s][:5]

    def docs(self):
        with self.lock:
            return list(self.knowledge.values())[::-1]

    def add_doc(self, d):
        with self.lock:
            self.knowledge[d["doc_id"]] = d

    def search(self, q, limit=5):
        with self.lock:
            return hybrid(self.knowledge, q, limit)

    def create(self, key, s, alerts):
        with self.lock:
            for item in self.items.values():
                if item["dedup_key"] != key:
                    continue
                if item["status"] not in ("resolved", "escalated", "advisory"):
                    rows = item["alerts"]
                    for a in new_alerts(item["service_name"], rows, alerts):
                        rows.append(
                            dict(
                                a,
                                id=len(rows) + 1,
                                incident_id=item["id"],
                                created_at=now(),
                            )
                        )
                return
            i = len(self.items) + 1
            self.items[i] = {
                "id": i,
                "dedup_key": key,
                "service_name": s,
                "severity": "P2",
                "status": "open",
                "created_at": now(),
                "root_cause": None,
                "resolved_at": None,
                "alerts": [
                    dict(a, id=j, incident_id=i, created_at=now())
                    for j, a in enumerate(new_alerts(s, [], alerts), 1)
                ],
                "traces": [],
                "remediation_actions": [],
            }
            return i

    def recent_resolutions(self):
        cutoff = datetime.now(UTC) - timedelta(seconds=30)
        with self.lock:
            return [
                (
                    i["dedup_key"],
                    datetime.fromisoformat(i["resolved_at"]),
                    {a["service_name"] for a in i["alerts"]},
                )
                for i in self.items.values()
                if i["resolved_at"]
                and datetime.fromisoformat(i["resolved_at"]) >= cutoff
            ]

    def open_ids(self):
        with self.lock:
            return [i for i, row in self.items.items() if row["status"] == "open"]

    def incidents(self):
        with self.lock:
            return [
                {
                    k: v
                    for k, v in x.items()
                    if k not in ("alerts", "traces", "remediation_actions")
                }
                for x in reversed(self.items.values())
            ]

    def detail(self, i):
        with self.lock:
            return enrich(deepcopy(self.items[i])) if i in self.items else None

    def update(self, i, status, **fields):
        with self.lock:
            self.items[i].update(status=status, **fields)
            if status == "resolved":
                self.items[i]["resolved_at"] = now()

    def trace(self, i, node, refs, stats):
        with self.lock:
            traces = self.items[i]["traces"]
            traces.append(
                dict(
                    id=len(traces) + 1,
                    incident_id=i,
                    node_name=node,
                    evidence_refs=refs,
                    created_at=now(),
                    **stats,
                )
            )

    def pending(self, i, plan):
        with self.lock:
            if self.items[i]["remediation_actions"]:
                self.items[i]["remediation_actions"][0].update(
                    parameters=plan, original_plan=plan, action_type=plan["action_type"]
                )
                return
            self.items[i]["remediation_actions"].append(
                {
                    "id": i,
                    "incident_id": i,
                    "action_type": plan["action_type"],
                    "parameters": plan,
                    "original_plan": plan,
                    "approval_status": "pending",
                    "created_at": now(),
                    "execution_result": None,
                }
            )

    def claim(self, i, plan, decision):
        reject = decision["decision"] == "reject"
        with self.lock:
            if self.items[i]["status"] != "pending_approval":
                return False
            self.items[i]["remediation_actions"][0].update(
                decision=decision["decision"],
                modified_plan=decision["plan"],
                approved_by=decision["approved_by"],
                execution_key=str(uuid4()),
                approval_status="rejected" if reject else "approved",
            )
            self.update(i, "remediating")
            return True

    def result(self, i, result):
        with self.lock:
            self.items[i]["remediation_actions"][0]["execution_result"] = result

    def finish(
        self,
        i,
        status,
        node,
        refs,
        latency,
        verification=None,
        doc=None,
        *,
        model_stats=None,
    ):
        with self.lock:
            if self.items[i]["status"] in ("resolved", "escalated", "advisory"):
                return
            previous = deepcopy(self.items[i])
            knowledge = self.knowledge.copy()
            try:
                if verification is not None:
                    self.result(i, verification)
                if doc is not None:
                    self.add_doc(doc)
                self.trace(i, node, refs, model_stats or {"latency_ms": latency})
                self.update(i, status)
            except BaseException:
                self.items[i] = previous
                self.knowledge = knowledge
                raise


class PostgresRepository:
    def __init__(self, pool):
        self.pool = pool
        with pool.connection() as db, db.transaction():
            # Existing Compose volumes do not rerun init.sql.
            db.execute("""DO $$ BEGIN
                IF EXISTS (SELECT FROM pg_constraint
                    WHERE conrelid='incidents'::regclass AND conname='incidents_status_check'
                    AND pg_get_constraintdef(oid) NOT LIKE '%advisory%') THEN
                    ALTER TABLE incidents DROP CONSTRAINT incidents_status_check,
                    ADD CONSTRAINT incidents_status_check CHECK (status IN
                    ('open','investigating','pending_approval','remediating','verifying',
                     'resolved','escalated','advisory'));
                END IF;
            END $$""")
            db.execute(
                "ALTER TABLE agent_traces ADD COLUMN IF NOT EXISTS usage_known boolean"
            )
            db.execute("""ALTER TABLE remediation_actions
                ADD COLUMN IF NOT EXISTS original_plan jsonb,
                ADD COLUMN IF NOT EXISTS decision text,
                ADD COLUMN IF NOT EXISTS modified_plan jsonb,
                ADD COLUMN IF NOT EXISTS approved_by text,
                ADD COLUMN IF NOT EXISTS execution_key text""")
        with pool.connection() as db, db.transaction():
            for d in db.execute(
                "SELECT doc_id,title,service_name,content FROM knowledge_docs WHERE embedding IS NULL"
            ).fetchall():
                db.execute(
                    "UPDATE knowledge_docs SET embedding=%s::vector WHERE doc_id=%s AND embedding IS NULL",
                    (str(embed(document_text(d))), d["doc_id"]),
                )

    def rows(self, sql, *params):
        with self.pool.connection() as db:
            return db.execute(sql, params).fetchall()

    def topology(self):
        return self.rows("SELECT * FROM service_topology")

    def changes(self, s):
        return self.rows(
            "SELECT * FROM change_events WHERE service_name=%s ORDER BY deployed_at DESC LIMIT 5",
            s,
        )

    def docs(self):
        return self.rows(
            "SELECT doc_id,doc_type,title,content,service_name,tags,created_at FROM knowledge_docs ORDER BY created_at DESC"
        )

    def add_doc(self, d):
        with self.pool.connection() as db:
            self._write_doc(db, d)

    @staticmethod
    def _write_doc(db, d):
        db.execute(
            """INSERT INTO knowledge_docs(doc_id,doc_type,title,content,service_name,embedding)
            VALUES (%s,%s,%s,%s,%s,%s::vector)
            ON CONFLICT (doc_id) DO UPDATE SET doc_type=EXCLUDED.doc_type,
            title=EXCLUDED.title, content=EXCLUDED.content, service_name=EXCLUDED.service_name,
            embedding=EXCLUDED.embedding""",
            (
                d["doc_id"],
                d["doc_type"],
                d["title"],
                d["content"],
                d["service_name"],
                str(embed(document_text(d))),
            ),
        )

    def search(self, q, limit=5):
        lexical = self.rows(
            """SELECT doc_id FROM knowledge_docs, plainto_tsquery('simple',%s) query
            WHERE search_tsv @@ query ORDER BY ts_rank(search_tsv,query) DESC,doc_id LIMIT 20""",
            q,
        )
        vector = self.rows(
            """SELECT doc_id FROM knowledge_docs WHERE embedding IS NOT NULL
            ORDER BY embedding <=> %s::vector,doc_id LIMIT 20""",
            str(embed(q)),
        )
        ids = rrf(*[[d["doc_id"] for d in r] for r in (lexical, vector)])[:limit]
        return self.rows(
            """SELECT doc_id,doc_type,title,content,service_name,tags,created_at FROM knowledge_docs
            WHERE doc_id=ANY(%s::text[]) ORDER BY array_position(%s::text[],doc_id)""",
            ids,
            ids,
        )

    def create(self, key, s, alerts):
        with self.pool.connection() as db, db.transaction():
            row = db.execute(
                """INSERT INTO incidents(dedup_key,service_name,severity) VALUES (%s,%s,'P2')
                ON CONFLICT(dedup_key) DO NOTHING RETURNING id""",
                (key, s),
            ).fetchone()
            created = row is not None
            existing = []
            if not created:
                # Serialize competing scans with each other and terminal transitions.
                row = db.execute(
                    """SELECT id,service_name,status FROM incidents
                       WHERE dedup_key=%s FOR UPDATE""",
                    (key,),
                ).fetchone()
                if not row or row["status"] in ("resolved", "escalated", "advisory"):
                    return
                s = row["service_name"]
                existing = db.execute(
                    "SELECT service_name,alert_type,payload FROM alerts WHERE incident_id=%s",
                    (row["id"],),
                ).fetchall()
            for a in new_alerts(s, existing, alerts):
                db.execute(
                    "INSERT INTO alerts(incident_id,service_name,alert_type,payload) VALUES (%s,%s,%s,%s)",
                    (
                        row["id"],
                        a["service_name"],
                        a["alert_type"],
                        Jsonb(a["payload"]),
                    ),
                )
            if created:
                return row["id"]

    def recent_resolutions(self):
        return [
            (row["dedup_key"], row["resolved_at"], row["peers"])
            for row in self.rows(
                """SELECT dedup_key,resolved_at,
                   ARRAY(SELECT service_name FROM alerts WHERE incident_id=i.id) AS peers
                   FROM incidents i WHERE resolved_at >= now() - interval '30 seconds'"""
            )
        ]

    def open_ids(self):
        return [
            row["id"]
            for row in self.rows(
                "SELECT id FROM incidents WHERE status='open' ORDER BY id"
            )
        ]

    def incidents(self):
        return self.rows("SELECT * FROM incidents ORDER BY id DESC")

    def detail(self, i):
        with self.pool.connection() as db, db.transaction():
            item = db.execute("SELECT * FROM incidents WHERE id=%s", (i,)).fetchone()
            if not item:
                return
            item["alerts"] = db.execute(
                "SELECT * FROM alerts WHERE incident_id=%s ORDER BY id", (i,)
            ).fetchall()
            item["traces"] = db.execute(
                "SELECT * FROM agent_traces WHERE incident_id=%s ORDER BY id", (i,)
            ).fetchall()
            item["remediation_actions"] = db.execute(
                "SELECT * FROM remediation_actions WHERE incident_id=%s ORDER BY id",
                (i,),
            ).fetchall()
            return enrich(item)

    def update(self, i, status, severity=None, root_cause=None):
        self.rows(
            """UPDATE incidents SET status=%s,severity=coalesce(%s,severity),root_cause=coalesce(%s,root_cause),
            resolved_at=CASE WHEN %s='resolved' THEN now() ELSE resolved_at END WHERE id=%s RETURNING id""",
            status,
            severity,
            Jsonb(root_cause) if root_cause else None,
            status,
            i,
        )

    def trace(self, i, node, refs, stats):
        with self.pool.connection() as db:
            self._write_trace(db, i, node, refs, stats)

    @staticmethod
    def _write_trace(db, i, node, refs, stats):
        db.execute(
            """INSERT INTO agent_traces(incident_id,node_name,evidence_refs,latency_ms,model_name,model_tier,prompt_tokens,completion_tokens,estimated_cost_usd,usage_known)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                i,
                node,
                Jsonb(refs),
                stats["latency_ms"],
                *[
                    stats.get(k)
                    for k in (
                        "model_name",
                        "model_tier",
                        "prompt_tokens",
                        "completion_tokens",
                        "estimated_cost_usd",
                        "usage_known",
                    )
                ],
            ),
        )

    def pending(self, i, plan):
        with self.pool.connection() as db, db.transaction():
            db.execute("SELECT id FROM incidents WHERE id=%s FOR UPDATE", (i,))
            # The node can replay after the write but before its checkpoint.
            if not db.execute(
                """UPDATE remediation_actions SET action_type=%s, parameters=%s, original_plan=%s
                WHERE incident_id=%s AND approval_status='pending'""",
                (plan["action_type"], Jsonb(plan), Jsonb(plan), i),
            ).rowcount:
                db.execute(
                    "INSERT INTO remediation_actions(incident_id,action_type,parameters,original_plan) VALUES (%s,%s,%s,%s)",
                    (i, plan["action_type"], Jsonb(plan), Jsonb(plan)),
                )

    def claim(self, i, plan, decision):
        reject = decision["decision"] == "reject"
        with self.pool.connection() as db, db.transaction():
            row = db.execute(
                """UPDATE incidents SET status=%s WHERE id=%s AND status='pending_approval' RETURNING id""",
                ("remediating", i),
            ).fetchone()
            if not row:
                return False
            if (
                db.execute(
                    """UPDATE remediation_actions SET approval_status=%s,original_plan=coalesce(original_plan,parameters),
                        decision=%s,modified_plan=%s,approved_by=%s,execution_key=%s WHERE incident_id=%s AND approval_status='pending'""",
                    (
                        "rejected" if reject else "approved",
                        decision["decision"],
                        Jsonb(decision["plan"]) if decision["plan"] else None,
                        decision["approved_by"],
                        str(uuid4()),
                        i,
                    ),
                ).rowcount
                != 1
            ):
                raise RuntimeError("Missing pending action")
            return True

    def result(self, i, result):
        self.rows(
            "UPDATE remediation_actions SET execution_result=%s WHERE incident_id=%s RETURNING id",
            Jsonb(result),
            i,
        )

    def finish(
        self,
        i,
        status,
        node,
        refs,
        latency,
        verification=None,
        doc=None,
        *,
        model_stats=None,
    ):
        with self.pool.connection() as db, db.transaction():
            row = db.execute(
                "SELECT status FROM incidents WHERE id=%s FOR UPDATE", (i,)
            ).fetchone()
            if row["status"] in ("resolved", "escalated", "advisory"):
                return
            if verification is not None:
                count = db.execute(
                    "UPDATE remediation_actions SET execution_result=%s WHERE incident_id=%s",
                    (Jsonb(verification), i),
                ).rowcount
                if count != 1:
                    raise RuntimeError("Expected one remediation action")
            if doc is not None:
                self._write_doc(db, doc)
            self._write_trace(db, i, node, refs, model_stats or {"latency_ms": latency})
            db.execute(
                """UPDATE incidents SET status=%s,
                   resolved_at=CASE WHEN %s='resolved' THEN now() ELSE NULL END
                   WHERE id=%s""",
                (status, status, i),
            )
