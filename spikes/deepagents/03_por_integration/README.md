# 03 — 最小舆情场景集成与最终技术选型验收

本轮把 Spike 01/02 已验证的能力组合成一个真实舆情研究任务，验证 Deep Agents +
LangGraph + PostgreSQL + DeepSeek 是否满足新版 POR 的核心需求。它是最后一轮技术
Spike，不是生产 MVP。

- 分支：`codex/spike-03-por-integration`
- 场景：西贝莜面村 2025 年 9 月「预制菜」舆情事件（2025-09-10 至 2025-09-30）
- 模型：DeepSeek-V4.1-Flash（`deepseek-v4.1-flash`），OpenAI 兼容接口
- 依赖：沿用 `spikes/deepagents` 锁定版本，未修改根依赖
- 数据库：独立实验库 `por_spike03`（容器 `por-spike03-postgres`，端口 `15543`）

## 模型供应说明

首次 A 运行直连 `api.deepseek.com`，在读取 Skill、完成 10 次检索并并行委派两个子
Agent 后收到 `402 Insufficient Balance`，余额仅剩 0.41 元。该失败运行保留在
`results/03_por_integration/a_autonomy_provider_402.json`。后续运行改用 DashScope
OpenAI 兼容端点调用同族 DeepSeek-V4.1-Flash（`SPIKE03_MODEL` /
`SPIKE03_MODEL_BASE_URL` / `SPIKE03_MODEL_API_KEY_ENV` 可覆盖）。

这不改变模型家族，但意味着本轮结论不依赖 DeepSeek 官方端点的稳定性；Spike 01/02
已验证官方端点的 Agent Loop、工具调用与 Usage。正式 MVP 需要重新确认供应商与预算。

## 场景与材料

任务要求：梳理事件经过、争议焦点、利益相关方立场、风险等级和带引用的研判结论。

固定参考材料（`fixtures/references/`）为人工摘录的公开报道要点，每条有唯一编号
（`REF-01-A` 等）与原文 URL：

| 编号 | 内容 | 主要来源 |
|---|---|---|
| REF-01 | 事件起点与 72 小时时间线、经营损失 | 时代周报（新浪财经转载） |
| REF-02 | 西贝致歉信与九项整改、后续争议 | 财联社、21 世纪经济报道 |
| REF-03 | 监管表态、预制菜定义、国家标准进展 | 南方都市报、时代周报 |
| REF-04 | 第三方舆情评价与公关得失 | 21 世纪经济报道《消费舆警指数》 |
| REF-05 | 价格锚点、消费者讨论、来源冲突记录 | 时代周报、21 世纪经济报道 |

舆情研判 Skill（`fixtures/skills/public-opinion-assessment/`）包含风险矩阵
（五维加权、`POR-RISK-L1..L4` 结论码）与引用规则（事实分级、引用格式、回查要求）。
Skill 正文校验标记为 `SKILL-BODY-MARKER-703`。

## 目录

```text
03_por_integration/
├── README.md
├── scenario.md
├── porlib.py                  # Tavily、参考工具、Agent 组装、事件与 Usage 采集
├── a_autonomy.py              # 实验 A
├── b_context_evidence.py      # 实验 B（含 --refresh）
├── c_trace_usage.py           # 实验 C
├── d_child.py                 # 实验 D 子进程
├── d_recovery.py              # 实验 D 父进程（含 --refresh）
├── e_metrics.py               # 实验 E
├── verify_citations.py        # 离线引用核验
└── fixtures/
    ├── references/REF-01..05.md
    └── skills/public-opinion-assessment/
```

## 环境与运行

```powershell
docker run -d --name por-spike03-postgres `
  -e POSTGRES_PASSWORD=spike -e POSTGRES_DB=por_spike03 `
  -p 15543:5432 postgres:17.6

cd spikes/deepagents
uv sync --python 3.11
$env:SPIKE_PG_DSN = "postgresql://postgres:spike@localhost:15543/por_spike03"

uv run python 03_por_integration/a_autonomy.py
uv run python 03_por_integration/b_context_evidence.py
uv run python 03_por_integration/c_trace_usage.py
uv run python 03_por_integration/d_recovery.py
uv run python 03_por_integration/e_metrics.py
uv run python 03_por_integration/verify_citations.py
```

`b_context_evidence.py --refresh` 与 `d_recovery.py --refresh` 只从同一 PostgreSQL
thread 重新读取派生的文件字段，不重新调用模型。原始事件日志写入被忽略的
`results/03_por_integration/raw/` 与 `results/03_por_integration/child/`。

## 实验 A：原生能力组合

生产阈值：压缩 111,411 tokens（131,072 应用窗口的 85%）、工具结果外部化 20,000
tokens。没有代码编排业务步骤，只通过 system prompt、Skill 和工具描述引导。

| 观察项 | 实际结果 |
|---|---|
| 识别并使用 Skill | 首次系统提示只含 name/description/path；模型读取了 `SKILL.md` 与 `risk-matrix.md`，正文标记未预加载 |
| 真实网页检索 | 10 次 Tavily 调用，全部成功 |
| 自主委派 | 2 个 `task`，同一轮发出，执行区间重叠（58.6s / 74.4s） |
| 子 Agent 写入 Workspace | 2 个文件：`notes_regulator_industry.md`、`notes_consumer_kol.md`，共 42,400 bytes |
| 主 Agent 使用子 Agent 成果 | 读取了 `task` 返回摘要并纳入报告；**没有**直接 `read_file` 子 Agent 文件 |
| 根据缺口继续检索 | 主 Agent 自行补充 10 次检索，并标注未补齐的监管检查记录 |
| 最终产物 | 11,146 字符完整研判，35 个 REF 编号、21 个 URL，`POR-RISK-L4` |
| 成本/耗时 | 25 次模型请求（主 10 / 子 15），输入 294,037 / 输出 33,905 tokens，173.1s |
| 压缩/外部化 | 均未触发（生产阈值下正常结果不会达到阈值） |

模型选择的是两个同名 `evidence-researcher`，没有选择 `stakeholder-analyst`；利益
相关方分析由主 Agent 自己完成。这属于自主决策结果，不视为缺陷，但说明专业子 Agent
的 description 与任务描述的区分度仍需在 MVP 中打磨。

主 Agent 未读取子 Agent 文件，是因为 `task` 返回摘要已足够支撑报告。Workspace 的
价值在 B/D 中得到验证：B 的子 Agent 笔记和 D 的恢复都依赖文件。

## 实验 B：上下文压缩与证据完整性

实验阈值：压缩 20,000 tokens、保留 6 条消息、外部化 1,200 tokens。生产阈值同时
记录在证据 JSON 中，两组阈值不得混用。

| 观察项 | 实际结果 |
|---|---|
| 原生摘要 | 7 次摘要模型调用；历史归档 71,067 字符，7 个 `## Summarized at` 段 |
| 大工具结果外部化 | 3 个结果写入 `/large_tool_results/`（7,035 / 6,368 / 7,035 字符） |
| 摘要输入/输出中的证据 ID | 摘要输入包含全部 36 个 REF 条目；输出保留 26–36 个，未保证逐条保留 |
| 压缩后回查 | 13 次：读取 offload 原文 6 次、重读 REF 文件 7 次 |
| 历史文件是否保留原文 | 是，包含 REF-01/REF-02 的原始条目 |
| 最终产物 | 13,569 字符完整研判，31 个 REF 编号、15 个 URL，`POR-RISK-L4` |
| 事实标注 | 21 处「已确认事实」、15 处「当事方主张」、8 处「分析推断」、9 处「待核实」 |
| 成本/耗时 | 45 次模型请求（主 24 / 子 14 / 摘要 7），输入 594,334 / 输出 104,302 tokens，553.2s |
| 存储 | 112 个 checkpoint、133 个 blob（1.45MB）、307 个 write（2.01MB） |

结论：压缩后关键事实仍可获取，但依赖模型主动回查；摘要本身不保证保留所有证据 ID。
生产配置必须显式设置阈值，并通过提示/Skill 要求回查原文；不能把“摘要保留”当作
“原文可回查”的替代。

## 实验 C：轨迹与实际 Usage

C 是离线汇总，不重新调用模型。A/B/D 合计 **94 次模型请求、输入 1,148,397 tokens、
输出 175,501 tokens、129 次工具调用**。

| 能力 | 结果 |
|---|---|
| 主/子 Agent 关联 | `lc_agent_name` + `checkpoint_ns`（`model:*` / `tools:*`）可区分 |
| 模型调用与 Usage | 每次响应都有 `usage_metadata`；输入/输出/缓存/推理明细可读 |
| 工具调用与耗时 | `on_tool_start/end` 可配对，耗时由 collector 计算 |
| 子任务委派 | `task` 工具事件可关联 `subagent_type` 与执行时长 |
| 摘要模型调用 | 无专用事件；按输入中的 `Context Extraction Assistant` 标记识别 |
| Workspace 文件操作 | `read_file` / `write_file` 作为普通工具事件可见 |
| 逻辑调用 vs 物理请求 | A/B/D 的 `on_chat_model_start` 与唯一 `run_id` 数一致，未观察到重试重复 |
| 重试/恢复 | D 的恢复进程 2 次请求可单独统计；初始进程的已完成请求由增量 trace 恢复 |
| 计费对账 | 未做；没有供应商账单接口，只做本地事件与响应 Usage 一致性核对 |

摘要调用、子 Agent 调用、恢复调用都必须由应用层分别记账；不能只依赖
`ModelCallLimit` 的 graph 计数。

## 实验 D：真实研究任务恢复

故障点由受控慢工具 `slow_evidence_scan` 构造：两个子 Agent 已返回并写入 workspace
后，父进程用 `taskkill /T /F` 终止整个进程树；恢复进程用同一 thread 执行
`ainvoke(None)`，`durability="sync"`。

| 观察项 | 实际结果 |
|---|---|
| 终止前 | 22 次模型请求（主 6 / 子 16）、5 次检索、2 个子 Agent 完成、2 个 workspace 文件（6,016 + 15,987 字符） |
| 恢复 | 2 次模型请求（输入 37,363 / 输出 9,623）、0 个子 Agent 重跑、1 次受控工具重执行、2 次读取 workspace |
| 已完成成果 | 子 Agent 的 `task` 结果与 workspace 文件均保留并复用 |
| 未完成任务 | 受控工具重执行 1 次；没有从工具内部续跑 |
| 最终产物 | 11,568 字符完整研判，34 个 REF 编号、8 个 URL，`POR-RISK-L4` |
| Checkpoint | 57 → 64；blob 82 → 87；writes 147 → 163（376,581 → 449,062 bytes） |
| 耗时 | 初始 142.6s 后被终止，恢复约 60.0s |

恢复没有重跑子 Agent，也没有重复检索；额外开销是 1 次工具重执行和 2 次模型调用。
这符合 Spike 02 的结论：父层已完成结果可复用，未完成任务按框架原生机制重跑。

## 实验 E：运行开销

| Run | 耗时 | 模型请求 | 工具调用 | 输入峰值 | Checkpoint | Blob | Write |
|---|---|---|---|---|---|---|---|
| A | 173.1s | 25 | 38 | 37,921 | 68 | 1.02MB | 0.49MB |
| B | 553.2s | 45 | 56 | 23,633 | 112 | 1.45MB | 2.01MB |
| D | 202.6s | 24 | 35 | 未知（初始进程） | 64 | 1.22MB | 0.45MB |

观察：

- 没有发现重复检索相同关键词；但 A/B 都重复读取了同一批 REF 文件 2–4 次。
- 生产阈值下 A 的输入峰值 37,921 tokens，远低于 111,411 的压缩阈值。
- B 的低阈值把输入压在 23,633 以内，但产生 7 次摘要调用和 71,067 字符历史文件。
- StateBackend 把 workspace、offload、history 全部写入 checkpoint，存储放大明显，
  且没有自动 GC；MVP 需要文件保留策略或把大原文移出 State。
- 以上是实际观测，不是压力测试，也不与旧版 POR 做 A/B 对照。

## 引用核验

`verify_citations.py` 是离线脚本，检查 REF 编号是否存在、引用句是否包含被引条目的
数字/引语锚点、URL 是否由工具实际返回过，以及关键事实是否与预期 REF 相邻。

| Run | REF 引用 | 虚构 REF | 弱匹配 | 可能错配 | URL 引用 | 未知 URL | 关键事实命中 | 事实-引用相邻 |
|---|---|---|---|---|---|---|---|---|
| A | 91 | 0 | 0 | 0 | 48 | 0 | 9/10 | 8/10 |
| B | 119 | 0 | 0 | 0 | 37 | 0 | 10/10 | 9/10 |
| D | 133 | 0 | 0 | 0 | 17 | 0 | 9/10 | 6/10 |

未命中是报告取舍而非引用错误：A 未使用 6173 亿元市场规模数据；D 未使用 9 月 21 日
监管表态；部分事实与引用的距离超过 260 字符窗口。A 报告没有显式使用「分析推断」
标签（只有当事方主张/待核实），B 的标注最完整。这些都需要在 MVP 的提示或后处理中
继续约束。

## 失败与限制

- 首次 A 运行因 DeepSeek 官方端点余额不足中断（402，21 次请求、479,663 输入 tokens），
  证据保留在 `a_autonomy_provider_402.json`。
- 后续 A 运行依次遇到：递归上限 25（40 次请求、1,069,937 输入 tokens）、输出预算
  2,500 导致推理占满（35 次请求、595,583 输入 tokens）、输出预算 8,000 导致报告被截断
  （24 次请求、315,345 输入 tokens）。这些运行分别保留为 `a_autonomy_recursion_25.json`、
  `a_autonomy_reasoning_budget.json`、`a_autonomy_truncated_report.json`，不掩盖。
- B 早期版本未触发外部化（`b_context_no_offload.json`）或因递归上限中断
  （`b_context_recursion_60.json`）；最终版本使用 20,000 压缩阈值与 1,200 外部化阈值。
- B 的文件派生字段在运行后从同一 thread 重算（`--refresh`），模型事件仍是原始运行。
- 主 Agent 在 A 中没有直接读取子 Agent 文件；它使用了 `task` 摘要。D 证明了文件与
  摘要都可跨进程保留。
- DeepSeek 的 reasoning tokens 计入 `max_tokens`；预算必须按“推理 + 正文”设置，
  否则会出现空回复或截断。
- `create_deep_agent` 没有直接暴露压缩/外部化阈值参数，本轮通过 `middleware=` 追加
  `SummarizationMiddleware` 与 `FilesystemMiddleware` 实例；默认栈中仍有一个实例。
  低阈值实例先触发，工具按名称去重，本轮未观察到双摘要冲突。生产应以框架正式参数或
  HarnessProfile 为准，不应长期依赖重复实例。
- 未接入 Milvus、Apify、生产数据库、正式 API 或前端；未实现 BudgetManager、
  RunManager、Lifecycle、自动恢复 supervisor、工具幂等账本。
- 未做真实计费对账；Token 来自 provider `usage_metadata`，不是供应商账单。

## 成本

最终证据运行（A/B/C/D/E + 引用核验）合计 **94 次模型请求、输入 1,148,397 tokens、
输出 175,501 tokens**。失败与迭代运行另计 **188 次请求、输入 2,983,618 tokens、
输出 257,706 tokens**（含余额中断、递归上限、输出预算和阈值调试）。这些数字来自
运行记录，不是估算。

## 证据索引

| 文件 | 内容 |
|---|---|
| `results/03_por_integration/a_autonomy.json` | A 的完整轨迹、检查项、报告、Usage、PG 统计 |
| `b_context_evidence.json` | B 的摘要事件、offload、历史文件、回查、报告 |
| `c_trace_usage.json` | A/B/D 的轨迹关联与 Usage 汇总 |
| `d_recovery.json` | D 的终止、恢复、重复调用、workspace 与 checkpoint 变化 |
| `e_metrics.json` | 运行开销、重复检索/读取、存储 |
| `citation_verification.json` | 离线引用核验结果 |
| `a_autonomy_*.json` / `b_context_*.json` | 失败与迭代运行，单独保留 |
