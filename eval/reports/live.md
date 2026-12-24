MODE: LIVE

# AegisOps 评测 · 24 条合成事件

## Runbook 召回率（SQLite FTS5 + 后端哈希向量与 RRF）

- Vector-only · Top-1 37.5% / Top-3 91.7%
- Hybrid · Top-1 45.8% / Top-3 91.7%

## 根因服务与无证据拦截

- Single-pass baseline · 准确率 75.0% · 拦截率 N/A (0/0)
- Multi-Agent + Critic · 准确率 83.3% · 拦截率 N/A (0/0)

无证据指非空断言缺引用或引用不存在。按事件计数，空断言不进入分母。未评估引用语义。

## 三次串行调用的成本及平均延迟

- All-Strong · 41443 tokens · USD 0.12136 · 3302.0 ms/事件
- Cost-Aware (Fast+Strong) · 42089 tokens · USD 0.0455295 · 4088.3 ms/事件

缺用量或单价时成本为 N/A。离线用量、价格和延迟均为模拟值。
