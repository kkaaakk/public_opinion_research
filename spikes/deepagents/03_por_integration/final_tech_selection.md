# 最终技术选型：能力矩阵与结论

综合三轮 Spike（`codex/spike-01-native-harness`、`codex/spike-02-runtime-governance`、
`codex/spike-03-por-integration`）的实验证据。分类口径：

- **直接复用**：框架原生能力，MVP 不改或只做配置。
- **配置使用**：框架已有，但必须显式设置阈值/参数。
- **轻量扩展**：在框架接口上补小量代码或中间件。
- **应用层实现**：框架不提供，POR 必须自研。
- **暂不建设**：本轮未验证且不影响 MVP 的能力。

## 能力矩阵

| 架构能力 | 选定技术或机制 | 实验证据 | 已知限制 | MVP 处理方式 |
|---|---|---|---|---|
| Agent Harness / 主循环 | Deep Agents `create_deep_agent` + LangChain middleware + LangGraph runtime | S1 A–D；S3 A/B/D 端到端 | 组合层而非独立 runtime；默认 middleware 栈不能整体替换 | 直接复用 |
| 模型接入 | DeepSeek-V4.1-Flash，OpenAI 兼容接口 | S1/S2 官方端点；S3 DashScope 端点 | 官方端点余额中断；无 model profile；reasoning 计入 `max_tokens` | 配置使用 |
| 子 Agent 委派 | `SubAgentMiddleware` + `task` | S1 A；S3 A/B/D 实际委派 | 父 Agent 只看到最终文本；子 Agent 默认不继承 Skill；不保证从内部续跑 | 直接复用 |
| 并行研究 | 同一条 AIMessage 多个 `task` | S1 A；S3 A（58.6s/74.4s 重叠）、B | 依赖模型主动并行；单轮单调用串行 | 直接复用 + 提示引导 |
| Skills | `SkillsMiddleware` + backend source | S1 C；S3 A/B 正文与参考按需读取 | 正文不自动注入；thread 级缓存；StateBackend 需预置文件 | 直接复用 + Skill 规范 |
| Workspace / 文件工具 | `StateBackend` + `FilesystemMiddleware` | S1 B；S2 C；S3 A/B/D | 文件写入 checkpoint，大文件放大存储；无自动 GC；thread 级 | 轻量扩展（保留/GC 策略） |
| 工具结果外部化 | `FilesystemMiddleware(tool_token_limit_before_evict)` | S1 D1；S3 B（3 个结果） | 默认 20k tokens 对普通结果不触发；预览只有头尾 5 行 | 配置使用 |
| 历史上下文压缩 | `SummarizationMiddleware` | S1 D2；S3 B（7 次摘要） | 摘要不保证保留证据 ID；额外模型调用；历史文件持续增长 | 配置使用 + 回查提示 |
| 证据原文回查 | `read_file`/`grep` 读 `/conversation_history`、`/large_tool_results`、参考文件 | S3 B（13 次回查） | 依赖模型主动回查；无强制校验 | 应用层提示 + 离线核验 |
| 持久化 / Checkpoint | `AsyncPostgresSaver`，`durability="sync"` | S2 A/B；S3 D | 超步/节点级，不是工具内部；无自动 GC | 直接复用 |
| 故障恢复 | 显式 `ainvoke(None)` + checkpoint | S2 B；S3 D（2 次模型调用完成恢复） | 无自动 supervisor/租约；未完成子 Agent 重新委派 | 应用层实现（Run 状态 + 重入） |
| 取消 / 超时 | asyncio cancellation + `asyncio.wait_for` 包装 | S2 D2 | 同步阻塞工具不停止；无原生工具 timeout | 轻量扩展 |
| 模型/工具重试 | `ModelRetryMiddleware` / `ToolRetryMiddleware` | S2 D2 | 进程内重试，不是 exactly-once | 配置使用 |
| HITL 审批 | `HumanInTheLoopMiddleware` + `interrupt` | S2 D4 | 无审批 UI/任务状态；需应用层入口 | 轻量扩展 + 应用层 |
| 文件权限 | `FilesystemPermission` deny/interrupt | S2 D4 | 只覆盖文件工具层，不是通用工具权限 | 配置使用 |
| 执行事件 / 追踪 | `astream_events` + 应用侧 collector | S2 D3；S3 C | 摘要无专用事件；中断不在事件流；需应用侧脱敏 | 轻量扩展 |
| Usage 采集 | provider `usage_metadata`（输入/输出/缓存/推理） | S3 A/B/D；S2 A | 摘要调用需单独识别；进程终止需增量落盘；无账单对账 | 应用层实现（BudgetManager） |
| 调用次数限制 | `ModelCallLimitMiddleware` / `ToolCallLimitMiddleware` | S2 D1 | 无 Token 预算；摘要绕过；父子独立 | 配置使用 |
| Token 预算 / 物理回执 | 无原生能力 | S2 D1；S3 C | 必须应用层实现，含摘要、重试、子 Agent、恢复 | 应用层实现 |
| Run 生命周期 / 队列 / 自动恢复 | 无原生能力 | S2 B；S3 D | 本地库无异常任务扫描、租约、自动重启 | 应用层实现 |
| 业务状态 / 证据授权 / 审计 | 无原生能力 | 三轮一致 | 框架只保存模型可见消息与文件，不保存业务回执 | 应用层实现 |
| 工具幂等 / 外部副作用 | 无原生能力 | S2 B | 工具可能重执行，外部副作用有重复窗口 | 应用层实现 + 幂等键 |
| 企业知识 RAG | 既有 POR RAG（本轮未接） | 未在本轮验证 | Milvus/索引未接入；需与新版 Run 边界对接 | 直接复用（既有） |
| 社交平台数据 | 既有 Apify MCP + social-research Skills | 本轮未接 | 需真实 Apify 账号与工具治理 | 配置使用 / 后续验证 |
| Web 搜索 | Tavily REST 工具 | S3 A/B/D 真实检索 | 结果长度需截断；中文来源质量参差 | 直接复用（既有凭证） |
| DBOS | 不引入 | S2/S3 | 未发现必须保留的阻塞理由 | 暂不建设 |
| QuickJS 动态 Subagent | 未引入 | 未验证 | 运行时新增 Agent 定义需重建图 | 暂不建设 |
| AsyncSubAgent | 未引入 | 未验证 | 远程部署、沙箱、治理未验证 | 暂不建设 |
| StoreBackend / 对象存储 | 未引入 | S1 只读源码 | 跨 thread 长期记忆与文件保留策略未验证 | 暂不建设 |
| Sandbox / 宿主 Shell | 未引入 | S1/S2 只读源码 | 安全边界未验证 | 暂不建设 |
| 跨会话用户长期记忆 | 未引入 | 未验证 | MemoryMiddleware 未验证 | 暂不建设 |
| 前端 / 正式 API | 既有 POR Web/CLI | 本轮未改 | 需适配新 Run/Thread 模型 | 直接复用 + 轻量改造 |

## 六个问题的回答

### 1. Deep Agents + LangGraph + PostgreSQL 是否满足新版 POR 核心需求？

满足最小闭环：真实网页检索、固定证据、Skill、并行子 Agent、Workspace、压缩、
PostgreSQL checkpoint、进程终止后恢复、带引用报告，均在本轮实际完成。A/B/D 三份
报告都是完整研判，引用核验未发现虚构 REF 或未知 URL。

但“满足核心需求”不等于“生产就绪”。缺口集中在 Run 级治理：统一预算、自动恢复
supervisor、多租户隔离、Workspace 保留/GC、证据授权、外部副作用幂等、交付与审计。
这些都需要应用层实现，不需要更换框架。

### 2. 哪些旧版自研模块可以不再迁移？

- Agent 基类、手写 Harness、工具执行主循环。
- 文件系统工具、工作区管理、工具结果截断/外部化。
- 历史压缩、上下文归档、压缩后回查。
- Skill 加载与按需读取。
- 子 Agent 编排、上下文隔离、并行 `task`。
- 会话/状态 checkpoint、跨进程恢复骨架。
- HITL 中断骨架、模型/工具瞬时重试、调用次数限流。
- 部分执行事件采集（模型、工具、委派、文件事件）。

### 3. 哪些应用层能力必须自行实现？

- Run 生命周期/状态机、队列、租约、自动恢复 supervisor。
- Token 预算、物理调用回执、Usage 汇总（主/子/摘要/重试/恢复）与账单对账。
- 业务权限、证据授权、引用审计。
- 工具幂等、外部副作用策略、取消意图与重试授权。
- Workspace 保留/GC、对象存储、多租户隔离。
- 报告交付、前端/API 适配、审计与合规。
- 业务 Skill 库与结果契约（`response_format`/结构化输出）。

### 4. 哪些框架能力存在已知限制，但 MVP 可以接受？

- 子 Agent 不保证内部续跑：MVP 接受重委派；D 证明父层已完成结果可复用。
- 摘要不保证保留证据 ID：MVP 用低阈值 + 回查提示 + 离线核验；不承诺 100% 保留。
- StateBackend 存储放大：MVP 控制单文件大小，后续把大原文移出 State。
- DeepSeek 无 model profile：显式配置压缩阈值，不依赖 85% 回退。
- reasoning 计入输出预算：把 `max_tokens` 设为“推理 + 正文”的联合预算。
- 并行依赖模型决策：用提示引导，不保证每次并行。
- 摘要无专用事件：用输入提示标记识别，应用层单独记账。
- 无工具级 exactly-once：MVP 对外部副作用工具做幂等键。

### 5. 是否存在需要重新选型的关键阻塞？

没有架构级阻塞，不需要重新选型，也不需要保留 DBOS。观察到三类需要治理的风险：

1. **供应商可用性/余额**：直连 DeepSeek 在 A 首轮因余额中断；这是运营风险，不是框架缺陷。
2. **存储增长**：StateBackend 把文件写入 checkpoint，B 的 112 个 checkpoint 产生
   1.45MB blob 与 2.01MB write；没有自动 GC，长期运行必须处理。
3. **恢复自动化**：D 的恢复由应用显式发起；生产需要 supervisor/租约/任务扫描，
   否则进程终止后不会自动继续。

### 6. MVP 详细技术设计需要重点解决哪些问题？

1. Run/Thread/Tenant 模型：thread 与业务 Run 的映射、Workspace 分区、跨 Run 隔离。
2. 恢复 supervisor：异常任务发现、租约、重入、取消，避免重复执行已提交工作。
3. 预算与记账：主/子/摘要/重试/恢复的物理请求回执，Token 与费用上限，超支拦截。
4. 证据治理：引用授权、证据 ID 生命周期、压缩后回查审计、离线/在线引用校验。
5. 压缩与存储：生产阈值、外部化阈值、历史文件保留、Workspace GC/对象存储。
6. 工具治理：幂等键、超时、取消、权限、外部副作用补偿。
7. 模型适配：reasoning token 预算、provider 切换、失败重试与降级。
8. 交付：Markdown 生成、引用渲染、前端/API、审计与历史查询。
9. 与既有能力的边界：RAG、Apify、Tavily、旧 Run/History 投影的迁移顺序。
10. 评测：固定场景、引用核验、压缩后证据保留率、恢复重复调用率。

## 未验证、且 MVP 不阻塞的能力

- QuickJS 动态 Subagent、AsyncSubAgent、远程 Agent Server。
- StoreBackend 跨 thread 长期记忆、MemoryMiddleware、跨会话用户记忆。
- Sandbox / LocalShell 的安全边界。
- 多租户/多副本部署、对象存储、自动扩缩容。
- HITL 的 edit/respond 决策与审批 UI。
- 供应商账单对账与真实计费。
- 结构化子 Agent 结果契约与批量扇出。
- 旧版 POR 全量回归与性能压测。

这些保留为后续按需研究事项，不作为 MVP 的前置条件。

## 验收补充结论

三轮 Spike 已通过人工技术可行性验收，正式确定采用 Deep Agents + LangGraph + PostgreSQL，
新版 MVP 不引入 DBOS。以下结论用于限定证据边界，不改变实验原始记录：

1. **成本口径**：成功及失败迭代运行合计 **282 次模型请求记录、4,565,222 条已记录
   tokens**（输入 4,132,015、输出 433,207；最终证据运行 94 次 + 失败/迭代 188 次）。
   这是运行记录，不是供应商账单，不能用于财务结算。
2. **压缩阈值**：实验 B 使用人为降低的压缩阈值（20,000 tokens，生产配置为 111,411）
   和外部化阈值（1,200，生产为 20,000），只用于在有限成本内触发机制，不代表生产环境
   性能或生产 token 水平。
3. **中间件配置**：通过 `middleware=` 追加 `SummarizationMiddleware` 与
   `FilesystemMiddleware` 是实验配置方式；默认栈中仍存在同类实例。正式设计必须确认
   框架提供的替换或配置机制，不应把重复实例当作生产方案。
4. **引用核验边界**：离线引用核验只在固定参考材料与少量报告上检查 REF 存在性、锚点与
   URL 回查，属于有限场景下的规则核验，不代表完整的语义事实核验，也不替代人工事实核查。
5. **Usage 与计费**：原生事件与 `usage_metadata` 能支持运行级汇总，但不代表已实现物理
   请求级精确计费；没有供应商账单对账、重试去重入账或超支拦截。
6. **MVP 范围**：工具幂等、Workspace GC、多租户治理、完整审计等是已知需要治理的方向，
   但不默认扩大为 MVP 必须建设的完整子系统；MVP 只建设支撑核心研究闭环所需的最小能力。
7. **选型状态**：正式技术选型通过；上述已知限制进入后续 MVP 详细技术设计，不阻塞本轮
   验收，也不在本轮继续开展 Spike。
