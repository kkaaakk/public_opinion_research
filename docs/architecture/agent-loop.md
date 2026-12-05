# 业务执行与 Agent Loop

应用版本为 `por-manager-v10`，SDK Runtime 为 `sdk-manager-v9`。锁定依赖为 DBOS 3.3.0、官方 DBOSRunner 0.3.0 和 OpenAI Agents SDK 0.24.0。 [部署与恢复](dbos-deployment.md)

## 执行架构

~~~mermaid
flowchart TD
    Entry["FastAPI / por CLI"] --> Client["RunClient · DBOSClient"]
    Client --> Run
    Client --> Events["por.events · 原生 Event / Stream"]
    Client --> Lifecycle["por.lifecycle · 终态确认、取消与授权恢复"]
    subgraph Run["por.run · por-business（owner 分区）"]
        Intake["图片理解、Plan、澄清、Brief 编辑与人工审批"]
        Manager["Manager · DBOSRunner"]
        Intake -->|"锁定获批 Brief"| Manager
        Manager <-->|"任务与证据"| Public["public_signal · SDK Runner"]
        Manager <-->|"任务与证据"| Knowledge["internal_knowledge · SDK Runner"]
        Manager --> Conclusion["por.research_conclusion · 最终研究结论"]
        Conclusion --> Report["por.generate_report · 普通模型生成 Markdown"]
        Report --> Deliver["校验与原子交付"]
    end
    Public --> Tools["ToolExecutor · Tavily / MCP / Skills"]
    Knowledge --> RAG["ToolExecutor · RAG"]
    Run --> Events
    Run -->|"finished"| Lifecycle
    Lifecycle --> Events
    Events --> Output["Run 查询、History、SSE"]
~~~

| Workflow | 职责 |
| --- | --- |
| `por.run` | 根据冻结请求处理图片、Plan 和人工交互，锁定获批 Brief，提交 Manager 研究结论、生成并交付 Markdown。 |
| `por.events` | 单写者按原生 offset 写入 Stream，保留取证产物索引、等待边界和代次终态。 |
| `por.lifecycle` | 根据原生状态、退出证据和调用账本确认终态，将结果交给事件流。处理显式取消和已授权的单代次 rewind。 |

## 研究、复核与终稿

Plan 的消息只用于前置规划。根以 `DBOS.recv_async` 等待 owner 与版本匹配的人类输入。澄清至多三轮，AI 修改 Brief 至多三次成功，人工编辑发布新版本。当前版本获批后记录 `brief_locked`。 [Brief 与审批协议](research-brief.md)

| Manager Tool | 模型传入 | 应用装配及工具返回 |
| --- | --- | --- |
| `public_signal` | `task` | 获批 Brief、本次任务和已接受的本角色成果引用。原生结构化输出包括带出处的 Markdown、发现和证据缺口。Manager 收到发现摘要、缺口、取证状态和成果 ID。 |
| `internal_knowledge` | `task` | 获批 Brief、本次任务和已接受的本角色成果引用。原生结构化输出保留本地引用。可按规则分页读取公开和内部研究成果。 |
Manager 先核实主体、目标材料及时间，调度并复核两类取证。补研针对有现成线索且可能改变结论的缺口。核心结论无法因继续取证得到改善时即可结束。证据不足、无法判定及公开信息不可得都是有效结论。

`RunState` 保存获批 Brief 及按 SDK call ID 接受的取证产物。专业 Tool 的原生 Step 提交或重放后，Manager 按模型轮次和调用 ID 接收成果，建立记忆可见性索引。Manager 在 `RunResult.final_output` 返回结构化 `ResearchReview`，包含核心发现、逐题结论、关键证据、未解主张、冲突、局限及任务需要的风险与建议。`por.research_conclusion` 以同一事务提交结论、证据版本、成果引用和复核事件。

独立阶段 `generate_final_report` 从获批 Brief、已提交结论、已接受的专业产物以及结论选定的少量原文引用生成 Markdown。输入按模型窗口限制，重复产物共用正文。报告 Step 调用同一 SDK Model 工厂的普通文本入口，所有物理请求由统一账本准入。它校验供应商完成状态、Markdown 标题和实质段落，以及可核对的原文链接和证据引用。连接失败、输出截断、空内容、Markdown 结构错误和引用错误共用最多三次生成尝试。连接重试沿用当前要求，截断时依次缩短至 1200–2000 和 600–1000 中文字，空内容及格式、引用错误在下次尝试加入对应修正提示。

根在 `deliver_report` 附账本摘要并提交报告。报告事件与交付检查点共享事务，交付和取消在同一请求行锁下定序。

## Run 内记忆与上下文

每个专业调用启动独立的原生 SDK Runner。其用户输入是本次任务、获批 Brief 和必要的成果引用，职责放在 Agent 指令中。同一角色的独立任务可以并行。后续补研通过成果引用获取之前的研究。

| 部分 | 职责与生命周期 |
| --- | --- |
| SDK 原生执行历史 | Runner 管理单次 Agent Run 的交互及工具配对。 |
| L1 工具结果外部化 | ToolExecutor 在返回 SDK 前把有证据价值或超过单次长度阈值的结果原文保存到 `agent_memory`。证据结果首次直接返回正文和引用，极端长度明确标记；其它大结果返回预览和引用。 |
| L2 模型输入压缩 | `call_model_input_filter` 在构建模型输入时保留任务、近期完整轮次和待完成调用。占用达到阈值后，摘要模型合并较早的完整轮次，一次生成自由文本摘要和研究进度。缺失的可读引用补回后，校验摘要输出上限和模型输入窗口。采用能缩小窗口且满足两个上限的候选。 |

L2 的游标绑定 SDK 输入前缀，模型看到压缩视图，Runner 保留原生历史。Manager 的动态指令保留已接受成果及研究轮次。专业角色的压缩状态随单次调用结束释放。

`agent_memory` 也保存每次有效专业调用的完整成果。`get_research_result` 按 ID 分页查已接受的成果，`get_tool_result` 分页查本次调用成功保存的原文或已接受成果公开的工具引用。Manager 读取本 Run 的全部已接受成果。各专业角色可读本角色已接受成果，Internal Knowledge 也可读 Public Signal。L2 复用同一可见规则，只补回本次覆盖的历史、旧摘要或旧进度中出现过的引用。空间不足时沿用有效摘要与游标，并在输入无法容纳时抛出 `SDKContextLimitExceeded`。 [原文与成果查询](tools.md#l1-工具原文与成果查询)

## Agent 退出与状态

每个专业工具从 SDK 的 `ToolContext` 安装该次调用独有的 `AgentContext` 和 Harness，退出时恢复父级上下文。`StageContext` 关联 Run、阶段、代次、配置、审批期限及负责取消的任务。已接受成果由 `RunState` 判定，全文通过 `agent_memory` 查询。

SDK Hooks 记录原生 Agent、模型和工具生命周期。模型完成响应提供完整轮次边界，模型开始轮次用于确定性接收成果。SDK 工具结束事件报告执行器记录的状态，SDK 用量只用于展示。

模型和工具在自己的 `finally` 内写入调用状态，模型同时结算已知 Usage。工具侧的协作式拒绝完成本批回调，已准入的兄弟调用可以自然收尾。后续模型准入或 Agent 返回边界完成协作退出。SDK 0.24.0 会在工具回调抛错时取消同批调用，并可能先于回调清理返回。Harness 在异常退出时等待现有去重 Future，关闭迟到的回调和线程准入。同步工具退出保护等待已开始的线程，账本提交保护处理准入提交与任务取消的竞争。专业成果通过取消检查后写入 `agent_memory` 并返回给父 Step。 [取消与终态](dbos-deployment.md#故障恢复和用户重试)

## 持久化和恢复

| 归属 | 写入内容 |
| --- | --- |
| 根 Workflow | 冻结请求、时钟、澄清、审批和阶段事件。Plan、图片及 Brief 修订沿用原生持久边界。 |
| DBOSRunner | Manager 的 `_model_call_step` 保存每轮回复与最终结构化结论，SDK 在执行及重放时解析同一输出。 |
| `por.agent_context` | Manager 发生变换的模型输入视图和对应的压缩状态。原始窗口从同版 SDK 历史重建。 |
| `por.manager_tool` | 专业工具的完整成果及模型可见回执。Manager 重新接收重放成果时重建可见引用索引。 |
| `por.research_conclusion` | 研究结论、证据版本、已接受成果角色和 ID，以及复核事件。 |
| `por.generate_report` | 各次尝试的可重放结果，包含可重试错误分类或通过校验的完整 Markdown。已提交的错误分类决定后续篇幅和修正提示。 |
| `por_domain.agent_memory` | Run 与角色范围内的取证工具结果及专业成果。 |
| 业务预算 | `run_budget` 保存当前 Run 汇总。 `model_attempts` 和 `tool_calls` 保存物理调用审计及结算状态。 |

图片预处理在线程中运行。它提交模型 Step 时回到所属 Workflow 的事件循环，使 DBOS 的共享线程池由原生 Executor 管理。

DBOS 重放已提交的 Manager 输入窗口、模型回复及专业 Step。已提交输入窗口重放直接复用压缩状态。未提交的 Manager 模型调用重新执行，未提交的专业 Step 用当前任务从子 Runner 的第一轮重新执行。每次实际发出的模型请求和业务工具调用据实准入。失败尝试遗留的行需要本次调用的成功回执或 Manager 接受的成果才能查询。人工恢复由 Lifecycle 在同一根 Run ID 上应用授权切点并保留 Journal 前缀。 [工具执行与预算](tools.md) · [版本与恢复](dbos-deployment.md#应用版本切换)

Manager 使用 SDK 的 `manager_max_turns`。专业取证使用 `specialist_max_turns`。所有真实 Run 模型请求，包括 L2 与报告，都通过 `metered_model_response` 访问 BudgetManager。模型、业务工具及搜索次数采用硬上限，Input 和 Output Token 使用已经结算的软上限。专业 Agent Tool 和内部记忆工具检查取消及现行执行权，免占业务工具及搜索额度。根记录预算耗尽错误，Lifecycle 确认终态。已通过程序校验的报告由根 Workflow 读取 `run_budget` 后附上用量摘要，报告交付事务与取消事务使用同一请求行锁。
