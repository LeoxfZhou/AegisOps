import re
import unittest
from pathlib import Path


class SchemaTest(unittest.TestCase):
    def test_bootstrap(self):
        sql = (Path(__file__).resolve().parents[2] / "db/init.sql").read_text().lower()
        self.assertIn("create extension if not exists vector;", sql)
        for table in ("service_topology", "knowledge_docs", "change_events", "incidents",
                      "alerts", "agent_traces", "remediation_actions", "eval_runs"):
            self.assertIn(f"create table {table} (", sql)
        for clause in ("search_tsv tsvector generated always as", "using gin (search_tsv)",
                       "embedding vector(384)", "dedup_key text not null unique",
                       "evidence_refs jsonb", "execution_result jsonb", "config_diff jsonb"):
            self.assertIn(clause, sql)
        for source, target in [("order-gateway", "inventory-service"), ("order-gateway", "payment-worker"),
                               ("inventory-service", "postgres"), ("payment-worker", "redis")]:
            self.assertIn(f"('{source}', '{target}',", sql)
        docs = sql.split("insert into knowledge_docs")[1].split(";")[0]
        self.assertEqual(len(re.findall(r"'(?:runbook|postmortem)'", docs)), 8)
        for name in ("slow_sql", "bad_config", "downstream_timeout", "alert_storm"):
            self.assertEqual(docs.count(f"'{name}'"), 2)
        self.assertIn("insert into change_events", sql)
