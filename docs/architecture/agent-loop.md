# 业务执行与 Agent Loop

应用版本为 `por-manager-v2`，SDK Runtime 为 `sdk-manager-v2`。锁定依赖为 DBOS 3.3.0、官方 DBOSRunner 0.3.0 和 OpenAI Agents SDK 0.24.0。 [部署与恢复](dbos-deployment.md) · [迁移审计](../audits/manager-agent-finalization.md)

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
| `public_signal` | `task` | 获批 Brief、公开研究历史和本次任务。返回带出处的 Markdown、发现、证据缺口和实际证据状态。 |
| `internal_knowledge` | `task` | 获批 Brief、内部研究历史和本次任务。返回带本地引用的 Markdown、发现、证据缺口和实际证据状态。 |
| `report_agent` | `review`，初稿的 `feedback` 为 `null`，修订时传具体意见 | 从 State 读取当前证据、Brief、企业背景和报告要求。修订时读取当前候选。单轮生成完整 Markdown，程序包装报告 ID、Review 和证据版本。 |

Manager 决定何时并行取证、补研、结束取证、要求修改报告及结束运行。结束取证的 Review 可以列出未解决的问题、冲突和局限。Report Agent 综合证据，完成舆情分析、风险评估和企业响应方案。

`RunState` 保存获批 Brief、按 SDK call ID 保存的完整研究产物、绑定证据版本的 Review、当前候选和最终 Manager 审核。专业工具在各自的 Context 中完成并清算。Manager 的动态 `instructions` 在 SDK 汇合后接收成功提交或重放的结果，按模型轮次、取证优先及调用 ID 依次写入。新研究成果清除旧 Review、候选和审核。同批报告按证据版本校验。候选全文通过 SDK 工具结果给 Manager，并在压缩时保留当前候选所在轮次。

SDK 正常退出后 Manager 再接收一次结果，从 `RunResult.final_output` 读取 `ManagerResult(approved, report_id, reason)`。交付需要明确批准、当前候选 ID、当前证据版本和 Review，以及实质 Markdown 段落。根在报告正文之后附上实际账本摘要。Brief 的人工审批发生在研究启动前。

## 持久化和恢复

| 归属 | 写入内容 |
| --- | --- |
| 根 Workflow | 冻结请求、时钟、澄清、审批和阶段事件。Plan、图片及 Brief 修订沿用原生持久边界。 |
| DBOSRunner | Manager 的 `_model_call_step` 保存模型回复，包括最终结构化审核所用的回复。SDK 在正常执行和 journal 重放时解析同一输出。 |
| `por.agent_context` | Manager 的输入窗口、滚动摘要及摘要用量。 |
| `por.manager_tool` | 每次专业工具的完整取证结果或完整候选、Review、版本关联和局部用量。 |
| 业务账本 | `model_attempts`、`tool_calls` 和 `operations` 持有物理消耗、原子准入及受保护回执。 |

恢复在 SDK 中重放已提交模型及专业 Step，再从同一接收路径重建业务成果和审核。未提交的专业 Step 从子 Runner 的第一轮重新执行。新产生的物理消耗据实入账，现有 Apify Actor Run ID 用于原次调用的只读查回，无法核实的受保护效果停止执行。人工恢复由 Finalizer 在同一根 Run ID 上应用授权切点，保留 journal 前缀。 [工具及回执策略](tools.md) · [版本与恢复](dbos-deployment.md#应用版本切换)

Manager 通过 SDK 的 `manager_max_turns` 限制模型轮次。取证调用使用 `specialist_max_turns`，Report Agent 单轮运行。专业协调工具无需业务工具额度。Manager、专业 Agent 及工具内实际模型请求都走同一个物理账本。开启预算时，取证为 Manager 派工、报告生成和 Manager 审核保留模型调用与 Token 余量。已审核报告通过原生 Event 交付，后续查询读取同一结果。
