# 业务执行与 Agent Loop

应用版本为 `por-manager-v5`，SDK Runtime 为 `sdk-manager-v5`。锁定依赖为 DBOS 3.3.0、官方 DBOSRunner 0.3.0 和 OpenAI Agents SDK 0.24.0。 [部署与恢复](dbos-deployment.md) · [本轮改造审计](../audits/harness-simplification-round02.md)

## 执行架构

~~~mermaid
flowchart TD
    Entry["FastAPI / por CLI"] --> Client["RunClient · DBOSClient"]
    Client --> Run
    Client --> Events["por.events · 原生 Event / Stream"]
    Client --> Finalize["por.finalize · 取消、授权恢复与终态"]
    subgraph Run["por.run · por-business（owner 分区）"]
        Intake["图片理解、Plan、澄清、Brief 编辑与人工审批"]
        Manager["Manager · DBOSRunner"]
        Intake -->|"锁定获批 Brief"| Manager
        Manager <-->|"任务与证据"| Public["public_signal · SDK Runner"]
        Manager <-->|"任务与证据"| Knowledge["internal_knowledge · SDK Runner"]
        Manager <-->|"最终证据 Review 与候选报告"| Report["report_agent · SDK Runner"]
        Manager -->|"ManagerResult"| Deliver["校验当前候选与版本并交付"]
    end
    Public --> Tools["ToolExecutor · Tavily / MCP / Skills"]
    Knowledge --> RAG["ToolExecutor · RAG"]
    Run --> Events
    Run --> Finalize
    Finalize --> Events
    Events --> Output["Run 查询、History、SSE"]
~~~

| Workflow | 职责 |
| --- | --- |
| `por.run` | 根据冻结请求处理图片、Plan 和人工交互，锁定获批 Brief，启动 Manager 并交付通过审核的报告。 |
| `por.events` | 单写者按原生 offset 写入 Stream，保留取证产物索引、等待边界和代次终态。 |
| `por.finalize` | 接收取消意图并调用原生取消，执行已授权的一次 rewind，清算后交付终态。 |

## 研究、复核与终稿

Plan 的消息只用于前置规划。根以 `DBOS.recv_async` 等待 owner 与版本匹配的人类输入。澄清至多三轮，AI 修改 Brief 至多三次成功，人工编辑发布新版本。当前版本获批后记录 `brief_locked`。 [Brief 与审批协议](research-brief.md)

| Manager Tool | 模型传入 | 应用装配及工具返回 |
| --- | --- | --- |
| `public_signal` | `task` | 获批 Brief、公开研究历史和本次任务。原生结构化输出包括带出处的 Markdown、发现和证据缺口。Manager 先收到发现摘要、缺口、取证状态和稳定 ID。 |
| `internal_knowledge` | `task` | 获批 Brief、内部研究历史和本次任务。原生结构化输出保留本地引用。Manager 可按 ID 分页读取完整的已接收产物。 |
| `report_agent` | `review`，初稿的 `feedback` 为 `null`，修订时传具体意见 | 从 State 读取当前证据、Brief、企业背景和报告要求。修订时读取当前候选。完整 Markdown 和绑定证据版本的 Review 随原生专业 Step 提交。Manager 收到候选 ID、标题和分页信息。 |

Manager 决定何时并行取证、补研、结束取证、要求修改报告及结束运行。结束取证的 Review 可以列出未解决的问题、冲突和局限。Report Agent 综合证据，完成舆情分析、风险评估和企业响应方案。

`RunState` 保存获批 Brief、按 SDK call ID 保存的完整研究产物、绑定证据版本的 Review、当前候选和最终 Manager 审核。专业工具在各自的 Context 中完成并清算。Manager 的动态 `instructions` 在 SDK 汇合后接收成功提交或重放的结果，按模型轮次、取证优先及调用 ID 依次写入。新研究成果清除旧 Review、候选和审核。同批报告按证据版本校验。Manager 通过 `get_research_result(section=markdown)` 读取候选全文。正文页可并行读取，批准前程序校验当前候选的字符区间已经全部返回。

SDK 正常退出后 Manager 再接收一次结果，从 `RunResult.final_output` 读取 `ManagerResult(approved, report_id, reason)`。交付需要明确批准、当前候选 ID、当前证据版本和 Review，以及实质 Markdown 段落。根在报告正文之后附上实际账本摘要。Brief 的人工审批发生在研究启动前。

## Run 内记忆与上下文

四个角色的 Session 以 `run_id:role` 标识。SDK 管理单次调用的历史与工具配对。专业角色在下一次补研时从已提交的同角色 Session 批次继承任务、消息和原始输出。独立角色可以并行。Manager 将同一轮同一角色的任务合并派发，以保证 Session 和进度的单写顺序。

Research Progress 由模型用版本化 Patch 维护。Context Harness 在每次模型调用前注入最新进度和已覆盖历史的自由文本摘要。占用率达到 60% 时，先为较早的大型成功工具输出保存原文并替换为引用。引用、错误和最近的完整模型轮次保持可读。引用化后达到 80% 时，通过统一模型准入发起一次摘要调用，汇总完整的新增历史区段。摘要的覆盖位置绑定原始前缀摘要值。程序先保存摘要及覆盖范围，再对送入模型的一份副本应用裁剪。

本角色可用 `get_history` 和 `get_tool_result` 读取原始消息或工具输出。Manager 和 Report 可以读取当前 Run 的已接收产物。Internal Knowledge 可以查回公开和内部研究产物。Public Signal 可以查回自己的产物。

## 持久化和恢复

| 归属 | 写入内容 |
| --- | --- |
| 根 Workflow | 冻结请求、时钟、澄清、审批和阶段事件。Plan、图片及 Brief 修订沿用原生持久边界。 |
| DBOSRunner | Manager 的 `_model_call_step` 保存模型回复，包括最终结构化审核所用的回复。SDK 在正常执行和 journal 重放时解析同一输出。 |
| `por.agent_context` | Manager 实际使用的输入窗口与摘要覆盖。 |
| `por.manager_tool` | 专业工具的完整产物、模型可见摘要和记忆批次引用。 |
| `por.agent_session` | Manager 审核通过后提交自身 Session 批次的引用。 |
| `por_domain.agent_memory` | PostgreSQL JSONB 保存角色 Session 批次、进度版本、摘要和原始工具输出。 |
| 业务预算 | `run_budget` 保存当前 Run 汇总。 `model_attempts` 和 `tool_calls` 保存物理调用审计及结算状态。 |

DBOS 重放已提交的 Manager 模型回复及专业 Step，SDK 通过同一接收路径重建业务成果和审核。未提交的 Manager 模型调用重新执行。未提交的专业 Step 从子 Runner 的第一轮重新执行，起点包含此前已提交的角色记忆。已写入且匹配原始范围的摘要可以复用。专业 Agent 内的实际模型请求和工具调用可重复发生，每次准入据实入账。人工恢复由 Finalizer 在同一根 Run ID 上应用授权切点并保留 journal 前缀。 [工具执行与预算](tools.md) · [版本与恢复](dbos-deployment.md#应用版本切换)

Manager 使用 SDK 的 `manager_max_turns`。取证和报告使用 `specialist_max_turns`。所有真实 Run 模型请求，包括 L2 与工具内请求，都通过 `metered_model_response` 访问 BudgetManager。模型、业务工具及搜索次数采用硬上限，Input 和 Output Token 使用已经结算的软上限。专业 Agent Tool 和内部记忆工具免占业务工具及搜索额度。BudgetManager 拒绝准入时，控制异常经 SDK 和根 Workflow 交给 Finalizer，终态标记为 `budget_exhausted`。已通过 Manager 审核的报告由根 Workflow 读取 `run_budget` 后附上用量摘要，经原生 Event 交付。
