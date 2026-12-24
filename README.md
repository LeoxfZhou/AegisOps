# AegisOps · 多智能体故障诊断与人工审批

![Next.js 16](https://img.shields.io/badge/Next.js-16-111827) ![FastAPI](https://img.shields.io/badge/FastAPI-Python_3.12-009688) ![LangGraph](https://img.shields.io/badge/LangGraph-HITL-23534b) ![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16_·_pgvector-336791) ![Redis](https://img.shields.io/badge/Redis-7-b91c1c)

**[在线体验 War Room →](https://leoxfzhou.github.io/AegisOps/)** · 浏览器内模拟，无需登录或 API Key

订单网关报错，问题出在网关、库存还是支付？AegisOps 把服务拓扑、实时指标、模型证据与修复审批放在同一张工作台上。值班人员可以逐条检查根因引用，决定是否执行修复，再通过订单探测验证恢复。

![连接池耗尽、证据打回、人工批准与恢复复盘](docs/assets/war-room-demo.gif)

## 试一次连接池耗尽

1. 点击 **连接池耗尽**，观察库存服务和订单网关的 P95 与错误率。展开 Agent 执行流的证据链，查看 Critic 首轮打回的原因。
2. 在右侧选择 **批准执行**，或改用 `terminate_slow_queries`、填写回滚方案后选择 **修改并执行**。选择 **拒绝** 会保留审批记录并升级人工处理。
3. 等待订单探测通过，在 **Postmortem** 中打开本次复盘。**Reset Demo** 或刷新会清空本页演练记录。

![待审批时的服务拓扑、调查证据和修复方案](docs/assets/war-room-approval.png)

[查看恢复与复盘截图](docs/assets/war-room-resolved.png)

静态版用预设场景模拟日志、指标、模型用量和费用，所有决策仅影响浏览器内存。八篇演练手册按定位和处置分组。连接池耗尽与内存泄漏分别沿用 `slow_sql` 和 `downstream_timeout` 的告警及动作契约。错误发版设在库存端，以展示上游影响。本地靶机的故障类型、种子文档和真实执行边界见下文。

## 本地全栈架构

```mermaid
flowchart TD
  UI["Next.js War Room"] <-->|"HTTP / SSE"| API["FastAPI 事件与审批 API"]
  API --> G["订单网关"]
  G --> I["库存服务"]
  G --> P["支付服务"]
  I --> DB[("PostgreSQL + pgvector")]
  P --> Redis[("Redis")]
  API --> L["LangGraph 分诊与并行取证"]
  L --> E["日志、指标、变更与拓扑"]
  L --> R["全文与向量混合检索"]
  R --> DB
  E --> C["根因诊断与 Critic 引用校验"]
  R --> C
  C -->|补证| L
  C -->|通过| H["人工审批与检查点"]
  H <--> DB
  H -->|拒绝| T["人工升级"]
  H -->|批准或修改| X["白名单执行与订单探测"]
  X -->|恢复后写入复盘| DB
  X -->|验证失败| T
```

## OpenAI 兼容接口实测 · 24 条合成事件

[查看 LIVE 原始报告](eval/reports/live.md) · 下表来自真实模型调用。报告未列出供应商和具体模型版本。百分比差值以百分点（pp）表示。

| 指标 | 基线 | 对比方案 | 变化 |
| --- | --- | --- | --- |
| Runbook Top-1 | Vector 37.5% | Hybrid 45.8% | +8.3 pp |
| Runbook Top-3 | Vector 91.7% | Hybrid 91.7% | 持平 |
| 根因服务准确率 | Single-pass 75.0% | Multi-Agent + Critic 83.3% | +8.3 pp |
| 24 例估算总费用 | All-Strong $0.12136 | Cost-Aware $0.04553 | −62.5% |
| 平均串行耗时 | All-Strong 3302.0 ms | Cost-Aware 4088.3 ms | +786.3 ms/例 |

成本按每例三次串行调用统计，分档路由降低了费用，同时增加了平均耗时。检索使用 SQLite FTS5，样本量有限。两组无证据拦截率均为 N/A（0/0），无法据此评估拦截效果。

## 仅运行静态 Demo

```sh
cd frontend
npm ci
npm run build:demo
python3 -m http.server 3000 --bind 127.0.0.1 --directory out
```

打开 [本地演练](http://127.0.0.1:3000)。普通前端也可通过 `/?demo=1` 进入模拟模式。录制预览时，在 frontend 下运行 `node tests/capture-demo.mjs`，需要 Chrome 或 Playwright Chromium、Python 3 和 Pillow，可用 `CHROME_BIN` 指定浏览器。

GitHub Pages 的发布源选择 GitHub Actions。[工作流](.github/workflows/deploy-pages.yml) 在推送 main 或手动触发时按仓库名计算资源前缀，只上传静态导出目录。

## 本地全栈快速启动

准备 Make、Bash 3.2+、Docker Compose v2、uv、Python 3.12、Node.js 26.10.0、npm、curl 和 lsof。首次在根目录运行 `(cd frontend && npm install)`，uv 会在首次运行时同步 Python 环境。请留出 5432、6379、8001–8003、8000 和 3000 端口。

| 根目录命令 | 用途 |
| --- | --- |
| `make up-offline` | 无需密钥。启动全栈，临时清空模型密钥并将推理地址指向不可用的本机端口。可浏览控制台、体验靶机。跳过自动扫描和未完事件恢复，禁止审批，不调用外部模型。Compose 跳过项目 `.env`，管理令牌为空，使用本地演示 PostgreSQL 默认值。 |
| `make up` | 使用本机配置启动 Compose、后端和前端。外部模型调用可能产生费用。 |
| `make down` | 从另一终端停止本次启动的宿主机进程和 Compose，保留 PostgreSQL 数据。 |
| `make reset` | 输入 `yes` 后停止并删除数据卷，复盘和检查点也会删除。 |
| `make test` | 运行四模块测试、静态检查和前端构建。浏览器回归另见下文。 |
| `make eval` | 离线评测，使用确定性桩。 |
| `make eval-live` | 独立读取真实配置，发送 168 次推理请求。仅在确认供应商与费用后运行。 |

常规启动前，若无配置，执行 `cp .env.example .env`。在本机填写 `LLM_BASE_URL`、`LLM_API_KEY`、`FAST_MODEL` 和 `STRONG_MODEL`。使用本机 Ollama 时可显式设置 `LLM_BASE_URL=http://127.0.0.1:11434/v1` 并预先下载两个模型。请勿提交密钥。

**macOS 双击启动**。完成上述依赖和模型配置后，双击根目录的 `Start-AegisOps.command`，保留启动终端。若 Docker 未就绪，脚本会尝试启动 Docker Desktop，最多等 90 秒。前后端就绪后自动打开 [War Room](http://localhost:3000)，重复启动时仅同模式会重新打开页面。若运行模式不同或无法识别，脚本会提示当前模式并退出，请先停止原实例。双击 `Stop-AegisOps.command` 停止服务，保留 PostgreSQL 数据和复盘记录。离线自动打开可运行 `./scripts/dev.sh up --offline --auto-open`。普通 `make up` 不弹窗，若只想自动启动 Docker，可用 `AEGISOPS_AUTO_START_DOCKER=1 make up`。

**模型费用估算**。接入 OpenAI 时仍需配置端点、密钥和模型名。使用 `gpt-4o-mini`、`gpt-4o`、`gpt-4.1-mini`、`gpt-4.1-nano`、`gpt-4.1` 或 `o4-mini` 时无需另填价格。支持 `openai/` 前缀和日期快照。后端和真实评测按返回的用量与内置单价估算美元费用，价格不会自动更新，实际收费以供应商账单为准。

从命令行普通启动时，等待带前缀的前后端日志显示就绪，打开 [War Room](http://localhost:3000) 或 [API 文档](http://127.0.0.1:8000/docs)。在启动终端按 Ctrl+C 停止并保留卷。运行 `make help` 查看入口，`bash scripts/test_dev.sh` 在临时目录用命令桩验证启动脚本。

### 在任意目录使用 aegisops

在项目根目录运行一次 `make install-cmd`，将启动脚本软链接到 `~/.local/bin/aegisops`。若终端找不到命令，将 `export PATH="$HOME/.local/bin:$PATH"` 加入 `~/.zshrc` 后重新打开终端。移动项目后请重新安装。

运行 `aegisops up` 启动，在另一终端运行 `aegisops down` 停止。确认费用后可用 `aegisops eval-live` 执行真实评测。用 `aegisops help` 查看全部命令。

在 macOS 上，若未手动设置 HTTP 或 HTTPS 代理环境变量，`up` 和 `eval-live` 会自动使用系统已启用的 HTTP 和 HTTPS 代理，并让本机地址直连。`aegisops up --offline` 和 `aegisops eval` 不读取系统代理。

## 分步启动 Compose

安装 Docker Compose，确保本机 5432、6379、8001–8003 可用。在项目根目录执行以下命令。默认值仅用于本地演练，无需模型密钥。可复制 .env.example 为 .env 覆盖数据库参数，容器内部使用 Compose 服务名。

```sh
docker compose config -q
docker compose up --build -d
docker compose ps
docker compose exec postgres psql -U aegisops -d aegisops -c 'SELECT doc_type,count(*) FROM knowledge_docs GROUP BY doc_type'
curl http://127.0.0.1:8001/health
```

上面的查询统计全部文档。空卷初始化后应有 4 篇 runbook 和 4 篇 postmortem，后续成功复盘也计入后者。只看种子可在 GROUP BY 前加 `WHERE doc_id IN ('rb01','rb02','rb03','rb04','pm01','pm02','pm03','pm04')`。Compose 在容器内固定设置 REDIS_URL 和 PGHOST，宿主机后端使用 POSTGRES_HOST 和 POSTGRES_PORT。

首次创建空数据卷时自动执行 db/init.sql。已有卷不会重跑脚本。使用 docker compose down 停止并保留数据库。默认未启用管理令牌，只供本机隔离演练，勿对外开放。每台服务运行单进程，日志和故障状态随进程重启清空。

## 注入、观测与修复

```sh
target=http://127.0.0.1:8002
gateway=http://127.0.0.1:8001
curl -s "$target/admin/faults/inject" -H 'Content-Type: application/json' -d '{"fault":"slow_sql"}'
curl -s -X POST "$gateway/simulate/request"
curl -s "$target/metrics"
curl -s "$target/logs?limit=5"
instance=$(curl -fsS "$target/admin/faults/status" | python3 -c 'import json,sys; print(json.load(sys.stdin)["fault_instance_id"])')
key=$(python3 -c 'import uuid; print(uuid.uuid4())')
curl -s "$target/admin/remediate" -H 'Content-Type: application/json' -d "{\"action_type\":\"terminate_slow_queries\",\"fault_instance_id\":\"$instance\",\"execution_key\":\"$key\"}"
curl -s -X POST "$gateway/simulate/request"
curl -s "$target/metrics"
```

| 推荐注入端 | fault | 观测 | action_type |
| --- | --- | --- | --- |
| 库存 8002 | slow_sql | 单槽查询阻塞约 200ms，池使用率峰值 1 | terminate_slow_queries 或 tune_db_pool |
| 网关 8001 | bad_config | 500 和版本变更，注入与回滚均写 change_events | rollback_config |
| 支付 8003 | downstream_timeout | 支付 504，网关 502，积压增加 16 MiB | reset_worker_state 或 enable_circuit_breaker |
| 网关 8001 | alert_storm | 每次订单向两个下游各发送三次请求，共享 request_id，返回 503 | clear_alert_storm |

每台同时接受一个故障。GET /admin/faults/status 查看状态。GET /health 只探测进程存活。需主动 POST /simulate/request 产生流量。最近 10 秒最多 4096 个完成请求用于计算 QPS、P95、错误比例与模拟池占用峰值，切换本机故障状态会重置样本，下游恢复后上游旧样本最多保留 10 秒。memory_mb 使用 32 MiB 基线加实际分配的积压缓冲区大小。

慢查询在 Docker 中执行 pg_sleep，两个动作都停止后续延迟注入，已开始的查询自然结束。支付在 Redis PING 后模拟超时，熔断会绕过缓存直到下一次注入或进程重启。动作仅改变演练状态，不更改数据库服务器配置。

## 离线验证

```sh
cd sandbox-app
uv sync
uv run pytest -v
SERVICE_NAME=inventory-service uv run uvicorn sandbox.app:app --port 8002
```

默认离线模式省略外部依赖，变更记录保留在内存日志中。测试使用进程内 HTTP 传输验证级联和静态 SQL 检查。Compose 设置 LIVE_DEPS=1 后启用真实依赖，连接异常返回错误，避免误报修复成功。

## 后端

先启动上面的 Compose 服务。后端运行在宿主机，使用 Python 3.12 和根目录的 .env。留空 LLM_BASE_URL 时使用 Ollama 的 OpenAI 兼容接口，默认需要本地已有 qwen2.5:3b 和 qwen2.5:7b。使用其他模型时配置 FAST_MODEL、STRONG_MODEL。接入外部服务需自行配置 LLM_BASE_URL 和 LLM_API_KEY，日志、指标、知识和变更内容会发送给该服务。FAST_INPUT_PRICE、FAST_OUTPUT_PRICE、STRONG_INPUT_PRICE、STRONG_OUTPUT_PRICE 按每百万 token 的美元价格填写，每档输入和输出单价均为正数时优先使用该档配置，否则整档回退到内置表。缺用量或查不到价格时，模型费用返回 null，节点和含未知费用的事件显示 N/A。计价完整且用量确为零时显示零。

```sh
cd backend
uv sync
uv run pytest -v
uv run ruff check aegisops tests
uv run pytest ../eval/test_eval.py -v
uv run ruff check ../eval
uv run uvicorn aegisops.api:app --host 127.0.0.1 --port 8000
```

默认连接 Compose 暴露的 8001–8003，可用 SANDBOX_ORDER_GATEWAY_URL、SANDBOX_INVENTORY_SERVICE_URL、SANDBOX_PAYMENT_WORKER_URL 覆盖。POLL_SECONDS 默认 5，设为 0 关闭轮询。单进程启动时会创建 PostgresSaver 检查点表，并为缺失向量的文档生成 384 维本地特征哈希向量。MEMORY_SAVER=true 可临时使用进程内检查点，重启会失去待审批线程，业务表仍需要 PostgreSQL。

在另一个终端执行以下请求，将 1 替换为注入返回的 incident_ids 中的编号。SSE 在待审批或终态时结束，可带 Last-Event-ID 续读。设 detect 为 false 仅注入，后续轮询仍可能触发诊断。

```sh
api=http://127.0.0.1:8000/api
curl -s "$api/faults/inject" -H 'Content-Type: application/json' -d '{"fault":"alert_storm","detect":true}'
curl -N "$api/incidents/1/stream"
curl -s "$api/incidents/1"
```

核对详情中 remediation_actions 的 parameters 所保存的完整计划后，向 /api/incidents/1/approve 发送 POST JSON。批准用 `{"decision":"approve","approved_by":"local-operator"}`，拒绝用 `{"decision":"reject"}`，修改用 `{"decision":"modify","plan":{"target_service":"order-gateway","action_type":"clear_alert_storm","parameters":{},"risk_level":"low","rollback_plan":"需要复现时重新注入 alert_storm"}}`。修改即批准执行。模型原提案保存在 original_plan 和 parameters，修改版存入 modified_plan。后端向靶机发送 action_type、fault_instance_id 和 execution_key，后两项由后端绑定，无需审批者传入。目标探测和遥测通过，且库存或支付修复后的网关 /health 与 POST /simulate/request 均通过，才会标记 resolved 并在 /api/knowledge 写入复盘。独立 threshold 通过 Critic 后以 advisory 结束，可查看证据和人工分诊建议，无需审批。拒绝、两轮校验失败或执行异常均转 escalated，需人工跟进。

## War Room

启动上面的后端后，在另一个终端使用 Node.js 26.10.0 和 npm。

```sh
cd frontend
npm install
npm run dev
```

用 http://localhost:3000 打开控制台。后端 CORS 允许这个来源，前端端口和主机名需保持一致。浏览器默认直连 http://localhost:8000。需要修改时，在 frontend/.env.local 设置 NEXT_PUBLIC_API_BASE_URL，或在前端终端导出同名变量，然后重启开发服务或重新构建。Next.js 不自动读取仓库根目录的 .env，请勿复制后端密钥到前端。

选择故障后，核对事件编号、证据链和修复计划。批准执行使用原计划，修改并执行提交白名单动作、回滚说明和完整计划，当前后端只接受空参数对象 {}。拒绝会升级事件。验证通过后，在 Postmortem 查看自动沉淀的复盘。列表累计耗时为节点 latency_ms 之和，不包含人工等待。Critic 空引用表示诊断结构或引用未通过校验，接口未返回具体错误。健康标识按当前故障和静态阈值显示，空闲表示无请求样本。

```sh
npm run lint
npx tsc --noEmit
npm test
npm run build
npm run test:browser
npm start
```

浏览器回归使用默认 API 地址构建产物、已同步的 backend/.venv 与 Playwright Chromium。运行 npm run test:browser 前确保 3000 和 18080 端口空闲，已有 Chromium 可通过 CHROME_BIN 指定可执行文件。测试自动启动本机 Next.js，把浏览器 API 请求转到 18080 的 FastAPI 测试夹具，使用内存仓库、模拟模型和进程内靶机，退出时关闭测试服务。

## Eval · 离线验证与真实模型对比

复用 backend 的 Python 3.12 环境。离线命令不读取项目密钥，不启动数据库或靶机。

```sh
cd backend
uv run pytest ../eval/test_eval.py -v
uv run python ../eval/run_eval.py --mode offline --output-dir ../eval/reports
```

在 eval/reports/ 查看 offline.json 和 offline.md。**OFFLINE_DRY_RUN 使用确定性桩，不能用作真实模型成绩或简历数据。** 同模式重跑会覆盖报告。

真实评测需在项目根目录 .env 设置 LLM_BASE_URL、LLM_API_KEY、FAST_MODEL、STRONG_MODEL，使用两个不同模型和兼容 OpenAI Chat Completions 的端点。可按每百万 Token 的美元价格填写 FAST_INPUT_PRICE、FAST_OUTPUT_PRICE、STRONG_INPUT_PRICE、STRONG_OUTPUT_PRICE，覆盖内置单价。缺价格或用量时汇总成本显示 N/A。确认服务商与费用后在 backend 执行以下命令。完整运行发送 168 次推理请求，缺密钥或请求失败时退出，不回退到桩。

```sh
uv run python ../eval/run_eval.py --mode live
```

live.json 和 live.md 使用相同的 24 条合成事件。两种模式均用日志检索 8 篇种子文档，复用后端哈希向量和 RRF，全文检索用 SQLite FTS5，结果不能直接外推到 PostgreSQL。单次诊断使用 Fast，双档组用 Fast 分诊和 Critic 校验，再用 Strong 生成计划。根因按服务名精确匹配，拦截率只统计缺引用或引用不存在的事件，无此类事件记 N/A。成本对比固定每组每例三次调用，包括校验失败后的计划生成，仅计模型串行耗时，不执行修复或重试。


## 管理令牌与恢复

可选的 `SANDBOX_ADMIN_TOKEN` 应使用随机生成的可见 ASCII 字符串（不含空白），在后端和三台靶机设置同一值并重启。后端从环境或根目录配置读取，仅向靶机管理请求发送 `X-Admin-Token`。靶机设置令牌后，所有 `/admin/*` 请求缺少或错用该头都会返回 401。留空仅适用于本机演练。

Compose 自动向三台靶机透传根目录 .env 或环境中的 SANDBOX_ADMIN_TOKEN，默认留空。变更后用 `docker compose up -d --build` 重建受影响的容器，并重启后端。

手动调用上方管理示例时，启用认证后需加请求头 `X-Admin-Token`，并在修复 JSON 中传入注入响应里的 `fault_instance_id`。指标与管理状态也会返回该字段。后端始终传入实例 ID 和稳定的 `execution_key`。实例变更会返回 409。靶机仅在本进程内保留最近一次成功执行的回执，重启后无法确认的修复需人工处理。

审批请求可附带 `approved_by`，默认为 `local-operator`。该值由调用者声明，仅用于审计。令牌仅保护靶机管理接口，后端 API 仍须隔离。后端按单进程运行，启动时为旧库的 remediation_actions 表补齐五个可空字段，并扩展 incidents 的状态约束（需表所有者权限），随后根据检查点和审批记录恢复未完成事件。丢失检查点且无法安全续跑时，事件转为 escalated，具体原因见 traces。恢复期间可能发生模型调用。
