# 业务执行与 Agent Loop

应用版本为 `por-manager-v11`，SDK Runtime 为 `sdk-manager-v10`。锁定依赖为 DBOS 3.3.0、官方 DBOSRunner 0.3.0 和 OpenAI Agents SDK 0.24.0。 [部署与恢复](dbos-deployment.md)

## 执行架构

~~~mermaid
flowchart TD
    Entry["FastAPI / por CLI"] --> Client["RunClient · DBOSClient"]
    Client --> Run
    Client --> Events["por.events · 原生 Event / Stream"]
    Client --> Lifecycle["por.lifecycle · 终态、取消、授权恢复"]
    subgraph Run["por.run · por-business（owner 分区）"]
        Intake["图片理解、普通 LLM 澄清与 Brief"]
        Approval["人工审批"]
        Manager["Manager · DBOSRunner"]
        Intake --> Approval --> Manager
        Manager <-->|"任务与成果"| Public["Public Signal · SDK Runner"]
        Manager <-->|"任务与成果"| Knowledge["Internal Knowledge · SDK Runner"]
        Manager --> Conclusion["por.research_conclusion · ManagerResult"]
        Conclusion --> Report["por.generate_report · 普通 LLM 生成 Markdown"]
        Report --> Deliver["原子交付"]
    end
    Public --> Tools["ToolExecutor · Tavily / MCP / Skills"]
    Knowledge --> RAG["ToolExecutor · RAG"]
    Run --> Events
    Run -->|"finished"| Lifecycle
    Lifecycle --> Events
    Events --> Output["Run 查询、History、SSE"]
~~~

`por.run` 传递明确的阶段输入与返回值。`por.events` 以单写者追加 Stream，记录人工等待及代次终态。`por.lifecycle` 根据 DBOS 原生状态和物理账本确认终态，处理取消及授权续跑。

## 研究、复核与终稿

普通 LLM 根据用户请求及已有澄清起草 Markdown Brief。根 workflow 维护人工交互的轮次、owner、版本及幂等检查，审批后锁定 Brief。 [Brief 与审批协议](research-brief.md)

Manager 自主拆解任务、并行取证、复核及补研。两个专业 Agent 通过 SDK 原生 `as_tool()` 暴露，各自接收任务及获批 Brief。它们的 `ResearchResult` 由 SDK 的 `output_type` 解析，包含 `report`、`evidence_refs` 和 `evidence_gaps`。Manager 模型返回自由文本综合结论。程序从 Harness 收集成功的专业成果引用，组成 `ManagerResult`，由 `por.research_conclusion` 提交。

`por.generate_report` 读取获批 Brief、已提交的结论、全部关联专业成果和已授权原文。输入超过报告模型窗口时，优先保留 Brief、结论、专业成果及引用关联。已核对的引用在原文被裁剪后仍有效。模型决定内容、结构与篇幅，程序检查非空、供应商完成状态和截断，并标记未知 URL 与证据 ID。连接失败、截断和空输出共用最多三次尝试，截断后提示精简次要细节。根在 `deliver_report` 附预算摘要并原子提交报告和事件，交付与取消在同一请求行锁下定序。

## Run 内记忆与上下文

每次 SDK 调用使用独立的 `AgentContext` 和 Harness。Harness 管理身份、轮次、工具记录、引用权限和压缩状态。SDK 管理原始会话历史。

| 环节 | 职责 |
| --- | --- |
| 保存结果 | ToolExecutor 将成功的普通工具原文保存为 `TOOL_...`，将 SDK 原生专业成果保存为 `RESEARCH_...`。成果附带 Harness 校验的证据来源授权。记忆回查复用原引用。 |
| L1 首次分页 | 模型输入过滤器展示完整短结果或长结果的第一页，保留引用、游标和回查方法。专业成果的证据引用和缺口与正文分页并列。 |
| L1 历史遮蔽 | 输入达到阈值时，较早完整轮次中的工具结果换成引用和短描述。近期结果、调用配对及待执行项仍在视图中。 |
| L2 滚动摘要 | L1 后仍达到阈值时，用现有摘要模型合并早期完整轮次，承接已完成事项、事实、缺口、可访问引用和后续进度。补回遗漏引用时一同保留已有记录的短描述。游标绑定原始 SDK 历史前缀。 |

两级压缩作用于发送给模型的输入视图。`get_research_result` 和 `get_tool_result` 在本 Run 内按 Harness 权限读原文。Manager 可访问已提交的专业成果和合法关联原文。专业 Agent 只继承此前可访问的引用，Internal Knowledge 也可读取 Public Signal 成果。每个专业调用的工具记录与压缩状态随调用结束释放。 [原文与成果查询](tools.md#l1-工具原文与成果查询)

SDK Hooks 提供轮次和工具阶段观察。BudgetManager 在实际调用各自的边界准入和结算。取消阻止新调用，Harness 等待 SDK 异常退出时仍在清算的回调。专业 Agent Tool 及内部读工具免占业务工具和搜索额度。

## 持久化和恢复

| 归属 | 写入内容 |
| --- | --- |
| 根 Workflow | 冻结请求、图片和规划、时钟、澄清、审批与阶段事件。 |
| DBOSRunner | `_model_call_step` 持久化 Manager 的原生模型响应。 |
| `por.agent_context` | Manager 的历史遮蔽游标与滚动摘要。模型输入视图从 SDK 历史和工具回执重建。 |
| `por.manager_tool` | 工具执行回执和原始结果引用。重放时从不可变记忆重建调用结果及可见权限。 |
| `por.research_conclusion` | `ManagerResult` 的结论与成果引用，以及兼容工作台的复核事件。 |
| `por.generate_report` | 前序可重试结果或已生成的完整 Markdown。 |
| `por_domain.agent_memory` | Run 与角色范围内的完整工具及专业成果。 |
| 业务预算 | `run_budget` 保存汇总，`model_attempts` 和 `tool_calls` 保存物理账本。 |

重启后 Harness 从同版 SDK 的历史和已提交回执重建。未提交的专业 Step 从子 Runner 的第一轮重跑，新的物理调用各自入账。失去提交确认的旧尝试留存在记忆中，经本次成功回执或此前已提交成果授权的引用才可读取。报告授权续跑复用已提交的研究结论，交付重试复用已提交的 Markdown。 [故障恢复](dbos-deployment.md#故障恢复和用户重试)

图片预处理在线程中运行，提交模型 Step 时回到所属 Workflow 的事件循环。模型、外部工具和搜索采用调用次数硬上限。输入和输出 Token 采用已结算用量上限，L2 和报告均使用统一模型账本。 [工具执行与预算](tools.md)
