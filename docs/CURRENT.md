# AegisOps 系统现状

## 已有能力与边界

- `docker-compose.yml` 启动三个 FastAPI 演练服务及 PostgreSQL 16（`pgvector`）和 Redis 7。`order-gateway` 通过 HTTP 调用 `inventory-service` 和 `payment-worker`，库存访问 PostgreSQL，支付探测 Redis。沙箱支持四类故障注入、遥测和白名单修复。
- 一个 PostgreSQL 底座保存 `service_topology`、`knowledge_docs`、`change_events`、`incidents`、`alerts`、`agent_traces`、`remediation_actions` 及预留的 `eval_runs`。空卷首次启动执行 `db/init.sql`。知识库含 8 篇种子文档，以 PostgreSQL FTS 和 384 维本地哈希向量做 RRF 混合检索。Eval 独立输出文件。
- FastAPI 和 LangGraph 引擎提供异常检测、拓扑聚合、防重、并行取证、Critic 引用校验（最多两轮）、Fast/Strong 路由、SSE、人工审批与独立 `threshold` 人工分诊建议（`advisory`）。下游修复后同步校验上游 `order-gateway` 健康与真实双下游穿透订单链路；最终验证、复盘 upsert、完成/失败 trace 与终态在同一事务原子提交。Next.js War Room 提供一键注入、单靶机降级容错总览、遥测与拓扑、事件与证据流、审批（保留模型原提案并记录 `approved_by`）、费用 `N/A` 展示与复盘回读。Eval 有 24 条合成用例，覆盖检索、诊断与模型路由对比，检索侧使用 SQLite FTS5。
- 每次注入使用独立 UUID `fault_instance_id`。修复门禁会重新绑定数据库原事件与根告警，交叉核对事件 ID、去重键、故障实例、审批计划与稳定 `execution_key` 后再调用靶机白名单修复。靶机只在进程内保留最近一次成功执行回执。后端单进程运行，LangGraph 用 `interrupt()` 暂停，默认由同一 PostgreSQL 的 PostgresSaver 持久化检查点，并结合审批记录恢复。无法安全续跑时升级人工处置。
- LLM 传输和响应异常使用脱敏错误。外部模型仍会接收诊断所需的演练证据。显式 `AEGISOPS_OFFLINE_MODE=1` 时后端禁用外部模型客户端、跳过 `.env` 读取、自动扫描与遗留事件恢复，禁止审批，前端锁定本机 API。可选 `SANDBOX_ADMIN_TOKEN` 已通过 `docker-compose.yml` 透传至三台靶机并由 `X-Admin-Token` 校验。后端 API 仍需本机隔离，`approved_by` 是调用方声明的审计字段。

## 入口与配置

| 入口 | 当前方式 |
| --- | --- |
| 一键启动（推荐） | 根目录 `make up`（常规模式，预检 Docker/端口/`.env`）或 `make up-offline`（离线隔离体验）；`make down`（保留 PG 数据卷）、`make reset`（交互确认清卷）、`make test`（四模块测试）、`make eval` / `make eval-live`。底层由 `scripts/dev.sh` 驱动。 |
| macOS 与全局命令 | 双击 `Start-AegisOps.command` 启动并在就绪后打开浏览器，`Stop-AegisOps.command` 停止并保留卷。`make install-cmd` 创建 `~/.local/bin/aegisops` 软链接，可运行 `aegisops up`、`aegisops up --offline --auto-open`、`aegisops down`。自动打开仅复用同模式实例。 |
| 底座及靶机 | 根目录 `docker compose up --build -d`。本机环回端口默认 PostgreSQL 5432、Redis 6379、网关 8001、库存 8002、支付 8003。 |
| 后端 | 在 `backend/` 执行 `uv run uvicorn aegisops.api:app --host 127.0.0.1 --port 8000`。GET `/health`、`/api/overview`、`/api/incidents`、`/api/incidents/{incident_id}`、`/api/incidents/{incident_id}/stream`、`/api/knowledge`。POST `/api/faults/inject`、`/api/incidents/{incident_id}/approve`。 |
| 靶机 HTTP | GET `/health`、`/metrics`、`/logs`、`/admin/faults/status`。POST `/simulate/request`、`/admin/faults/inject`、`/admin/remediate`。 |
| War Room | 在 `frontend/` 执行 `npm run dev`，通过 `http://localhost:3000` 访问。后端 CORS 允许该来源，浏览器默认访问 `http://localhost:8000`。 |
| Eval | 在 `backend/` 执行 `uv run python ../eval/run_eval.py --mode offline` 或 `--mode live`，默认写入 `eval/reports/`。 |

- 后端从进程环境或根目录 `.env` 取配置。PG 用 `POSTGRES_HOST`、`POSTGRES_PORT`、`POSTGRES_DB`、`POSTGRES_USER`、`POSTGRES_PASSWORD`。靶机地址用 `SANDBOX_ORDER_GATEWAY_URL`、`SANDBOX_INVENTORY_SERVICE_URL`、`SANDBOX_PAYMENT_WORKER_URL`，另有 `SANDBOX_ADMIN_TOKEN`、`POLL_SECONDS`（默认 5，设 0 关闭）和 `MEMORY_SAVER`（内存检查点，重启丢失，仍用 PG 业务表）。
- 模型配置为 `LLM_BASE_URL`、`LLM_API_KEY`、`OLLAMA_BASE_URL`、`FAST_MODEL`、`STRONG_MODEL`。后端无 `LLM_BASE_URL` 时使用 Ollama 兼容接口。`FAST_INPUT_PRICE`、`FAST_OUTPUT_PRICE`、`STRONG_INPUT_PRICE`、`STRONG_OUTPUT_PRICE` 为每百万 token 的美元单价。
- 前端在自身环境配置 `NEXT_PUBLIC_API_BASE_URL`。Compose 为靶机设置 `SERVICE_NAME`、`LIVE_DEPS`、`PGHOST`、`PGPORT`、`PGDATABASE`、`PGUSER`、`PGPASSWORD` 和 `REDIS_URL`。

## 验证记录

阶段 B 已开展真实联调与模型评测。[真实评测报告](../eval/reports/live.md) 使用 24 条合成事件。Hybrid 与 Vector-only 的 Top-1 分别为 45.8% 和 37.5%，Multi-Agent + Critic 与单次诊断的根因服务准确率分别为 83.3% 和 75.0%。Cost-Aware 估算费用为 `$0.04553`，All-Strong 为 `$0.12136`，降幅约 62.5%。两组缺引用或引用不存在的样本数均为 0，拦截率为 N/A。报告只衡量检索、模型诊断和计划生成，未执行修复。

本轮离线回归共 **135 项测试通过**（靶机 19、后端 104、Eval 6、前端 6）。后端和 Eval 的 Ruff、四个入口脚本语法检查、启动脚本回归、前端 lint 和 TypeScript 检查均通过。前端生产构建未通过，Turbopack 在处理 CSS 时绑定临时端口被运行环境拒绝（`Operation not permitted`）。

## Round 1 整改与复验边界

- 靶机写入前核验健康与指标身份，靶机在锁内校验 `expected_service`，后端复核返回身份和恢复回执。身份冲突时禁止成功复盘。
- 扫描从仓库读取近 30 秒已解决事件，按拓扑、日志与 10 秒指标窗口识别残留。未关闭事件可追加迟到的关联告警，保留原始根告警。
- 模型失败保留模型、档位与未知用量。任一调用费用未知时事件总费用显示 N/A。在线模型客户端读取环境代理，靶机直连。
- 离线 Compose 禁用默认环境文件并固定本地演示配置。启动脚本用 `.aegisops/mode` 区分在线与离线。
- 本轮未重跑真实外部模型或 Docker 联调。复验需覆盖现有 PostgreSQL 卷的 `agent_traces.usage_known` 增列、并发告警追加及真实修复链路。此前评测不能证明本轮修复已通过交付终审。
