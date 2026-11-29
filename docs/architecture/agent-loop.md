# 业务执行与 Agent Loop

应用版本为 `por-manager-v1`，SDK Runtime 版本为 `sdk-manager-v1`。依赖锁使用 DBOS 3.3.0、官方 DBOSRunner 0.3.0 和 OpenAI Agents SDK 0.24.0。 [部署与恢复](dbos-deployment.md) · [三版本审计](../audits/manager-agent-finalization.md)

## 执行架构

~~~mermaid
flowchart TD
    Web["FastAPI / Web"] --> Client["RunClient → DBOSClient"]
    CLI["por run / smoke"] --> Client
    Client --> Run
    Client --> Events["por.events · 原生 Event / Stream"]
    Client --> Finalize["por.finalize · 取消、授权恢复与终态"]
    subgraph Run["por.run · por-business（owner 分区）"]
        Intake["图片理解、Plan、澄清、Brief 编辑与审批"]
        Manager["Manager Agent · DBOSRunner"]
        Intake -->|"锁定当前 Brief"| Manager
        Manager --> Public["Public Signal Agent Tool"]
        Manager --> Knowledge["Internal Knowledge Agent Tool"]
        Manager --> Review["Review Tool"]
        Manager --> Risk["Risk Assessment Agent Tool"]
        Manager --> Strategy["Response Strategy Agent Tool"]
        Manager -->|"业务门禁通过"| Report["有界报告合成"]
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
| `por.run` | 从已冻结请求重建 State。解释图片、生成 Plan，经持久化消息完成澄清与当前 Brief 的批准，再运行 Manager 和最终报告。 |
| `por.events` | 消费原生消息。单写者按 DBOS offset 写入 Stream，保留角色报告位置、等待边界和代次终态位置。 |
| `por.finalize` | 接收取消意图，调用原生取消。恢复时应用本代次授权。读取根状态和效果账本，等待清算后交给 relay 交付终态。 |

## 规划和业务门禁

`por.run` 的确定性代码处理图片、结构化 Plan、Brief 和人工交互。根以 `DBOS.recv_async` 等待已验证的 owner 和版本。澄清至多三轮，AI 修改至多三次成功，人工编辑发布新版本。当前版本获批后才记录 `brief_locked`，并开始正式取证。 [Brief 与审批协议](research-brief.md)

Manager 决定并行派工、Review 和补研。应用只接受当前轮的任务结果。Review 等启用的取证角色返回报告及本轮任务执行结束。失败或空结果不会完成任务。轮次达到上限时保留缺口，风险评估与应对策略消费已评审的报告和已知限制。若两者均启用，应对策略等待风险结果。未完成必要阶段的 Manager 交还会被拒绝。

报告综合获批 Brief、各角色正式报告和最新 Review。应用检查 Markdown 有实质段落，并把尚未解决的证据缺口追加到报告。事实准确度和引文仍需业务验收。

## 持久化和恢复

| 归属 | 写入内容 |
| --- | --- |
| 根 Workflow | `por.load_request`、时钟、版本交互、阶段事务和报告 Event。图片、Plan、AI 修改和终稿复用有界 `por.llm`。 |
| DBOSRunner | Manager 的 `_model_call_step` 和确定性的批次 Step 进入顺序。`por.agent_context` 保存 Manager 输入窗口、滚动摘要和摘要用量。 |
| `por.manager_tool` | 一次专业 Agent Tool 或一次 Review 的完整结果和局部用量。子 Agent 在整体 Step 内由 SDK Runner 运行，独立装配 Context、Harness 和 Executor。 |
| 业务账本 | `model_attempts`、`tool_calls`、`operations` 记录物理消耗、原子准入和受保护效果。 |

同版本自动接管时，已提交的模型和 Manager Tool 结果直接重放。Manager 根据工具记录重建报告、任务和 Review。未提交的专业 Step 从子 Agent 的第一轮重执行，新发生的模型和业务工具调用如实记账。已有外部回执先核对，同一 Apify Actor Run ID 只读查询。无法确认的受保护效果阻止执行。 [工具及回执策略](tools.md) · [版本与恢复](dbos-deployment.md#应用版本切换)

人工恢复在同一个根 Run ID 上选择 rewind 切点。DBOS 保留切点之前的前缀，清除后缀。并行批次中晚于切点的已提交记录也属于后缀。授权前核对相应范围的 Operations 和预算。 [DBOS rewind](https://docs.dbos.dev/python/tutorials/workflow-management#rewinding-workflows)

## 交付与执行状态

SDK Hooks 在专业工具运行期间直接写入既有 relay mailbox。角色、外层任务、子尝试和 SDK call ID 共同区分并行调用。应用验收的角色报告与 Review 只从已提交的 Manager Tool 结果发布。报告 Event 提供根 Run 的终稿，角色报告由 Stream 中的 offset 定位。

取消意图和发给 Finalizer 的原生消息在一个事务中提交。根收到 native cancellation 后退出 SDK，已开始的调用用有界清算排空。Finalizer 等待所属 Executor 的退出消息和账本清算；无法在宽限内确认退出时标记未决。Relay 消费已提交的事件前缀后才写终态批次。SSE 以原生 Stream offset 重连，失败尝试的晚到观察不追加到已终态的代次。
