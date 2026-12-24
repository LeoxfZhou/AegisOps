BEGIN;
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE service_topology (
    source_service text NOT NULL, target_service text NOT NULL,
    dependency_type text NOT NULL, criticality text NOT NULL,
    PRIMARY KEY (source_service, target_service), CHECK (source_service <> target_service)
);
INSERT INTO service_topology VALUES
('order-gateway', 'inventory-service', 'http', 'high'),
('order-gateway', 'payment-worker', 'http', 'high'),
('inventory-service', 'postgres', 'sql', 'high'),
('payment-worker', 'redis', 'cache', 'high');

CREATE TABLE knowledge_docs (
    doc_id text PRIMARY KEY, doc_type text NOT NULL CHECK (doc_type IN ('runbook','postmortem')),
    title text NOT NULL, service_name text NOT NULL, content text NOT NULL,
    tags text[] NOT NULL DEFAULT '{}',
    search_tsv tsvector GENERATED ALWAYS AS
        (to_tsvector('simple', title || ' ' || service_name || ' ' || content)) STORED,
    embedding vector(384), created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX knowledge_search_idx ON knowledge_docs USING gin (search_tsv);
INSERT INTO knowledge_docs (doc_id,doc_type,title,service_name,content,tags) VALUES
('rb01','runbook','slow_sql 库存查询排队','inventory-service',
 '对照网关与库存 P95。若库存超过 150ms、db_pool_usage 为 1 且出现 slow_sql 日志，先停止压测，再对库存执行 terminate_slow_queries。连续探测三次，确认池空闲且延迟恢复。若仍慢，检查数据库等待事件，禁止批量杀连接。',ARRAY['slow_sql','postgres']),
('pm01','postmortem','slow_sql 库存延迟传导','inventory-service',
 '演练中订单处理变慢但没有 5xx。按请求 ID 查到库存占用唯一查询槽，支付耗时正常。终止慢查询注入后吞吐恢复。后续增加等待时间监控，避免单凭错误率判定健康。',ARRAY['slow_sql','latency']),
('rb02','runbook','bad_config 发布后 500','order-gateway',
 '对齐 change_events 部署时间和首条 500。确认 config_version 为 v2.4.1-bad 且下游未收到请求后，在变更服务执行 rollback_config。核对回滚记录、稳定版本和新请求成功率，版本不符时暂停操作。',ARRAY['bad_config','rollback']),
('pm02','postmortem','bad_config 路由版本不兼容','order-gateway',
 '演练发布后所有新订单在入口报错，下游流量同时下降。配置差异指向不兼容路由版本，回滚至 v2.4.0 后恢复。发布检查应增加一笔穿透库存和支付的合成订单。',ARRAY['bad_config','500']),
('rb03','runbook','downstream_timeout 支付超时','payment-worker',
 '沿网关 502 的请求 ID 定位支付 504，检查内存增量和 Redis 可达性。执行 reset_worker_state 释放积压，或 enable_circuit_breaker 临时绕开缓存。验证支付和网关均成功，熔断期间仍须跟踪缓存健康。',ARRAY['downstream_timeout','redis']),
('pm03','postmortem','downstream_timeout 支付积压','payment-worker',
 '演练中支付先出现超时与内存上升，随后网关返回 502。库存延迟正常，重试放大了积压。重置工作状态后内存恢复。后续限制重试预算，并将支付超时作为关联事件的候选根因。',ARRAY['downstream_timeout','504']),
('rb04','runbook','alert_storm 关联告警','order-gateway',
 '按 request_id 和时间窗聚合三服务错误，利用 service_topology 区分共同入口与独立故障。确认演练标记后仅在注入端执行 clear_alert_storm。再次发起订单，检查三端无新增异常，保留原始日志。',ARRAY['alert_storm','dedup']),
('pm04','postmortem','alert_storm 重复通知','order-gateway',
 '一次演练同时产生库存、支付和网关异常，按服务分派导致重复处置。三端日志共享请求 ID，清除入口注入后新增错误归零。后续按拓扑和时间聚合，同时保留不同请求的独立证据。',ARRAY['alert_storm','cascade']);

CREATE TABLE change_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    commit_sha text NOT NULL, service_name text NOT NULL, author text NOT NULL,
    summary text NOT NULL, config_diff jsonb NOT NULL, deployed_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX changes_recent ON change_events(service_name, deployed_at DESC);
INSERT INTO change_events(commit_sha,service_name,author,summary,config_diff,deployed_at) VALUES
('a312c01','order-gateway','demo','Stable routing','{"version":"v2.4.0"}',now()-interval '1 hour'),
('b239f15','inventory-service','demo','Limit query concurrency','{"slots":1}',now()-interval '30 minutes'),
('c048ed2','payment-worker','demo','Cache timeout','{"timeout_ms":200}',now()-interval '10 minutes');

CREATE TABLE incidents (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, dedup_key text NOT NULL UNIQUE,
    service_name text NOT NULL, severity text NOT NULL CHECK (severity IN ('P0','P1','P2','P3')),
    status text NOT NULL DEFAULT 'open' CHECK (status IN
      ('open','investigating','pending_approval','remediating','verifying','resolved','escalated','advisory')),
    root_cause jsonb, created_at timestamptz NOT NULL DEFAULT now(), resolved_at timestamptz
);
CREATE TABLE alerts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, incident_id bigint REFERENCES incidents,
    service_name text NOT NULL, alert_type text NOT NULL, payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE agent_traces (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, incident_id bigint NOT NULL REFERENCES incidents,
    node_name text NOT NULL, model_name text, model_tier text,
    latency_ms integer NOT NULL CHECK (latency_ms >= 0), prompt_tokens integer, completion_tokens integer,
    estimated_cost_usd numeric(16,8), evidence_refs jsonb NOT NULL DEFAULT '[]',
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE remediation_actions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, incident_id bigint NOT NULL REFERENCES incidents,
    decision text, original_plan jsonb, modified_plan jsonb, approved_by text, execution_key text,
    approval_status text NOT NULL DEFAULT 'pending' CHECK (approval_status IN ('pending','approved','rejected')),
    action_type text NOT NULL, parameters jsonb NOT NULL DEFAULT '{}', execution_result jsonb,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE eval_runs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, scenario text NOT NULL,
    incident_id bigint REFERENCES incidents, results jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now()
);
COMMIT;
