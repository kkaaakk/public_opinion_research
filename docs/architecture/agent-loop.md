# 业务执行与 Agent Loop

应用版本为 `por-manager-v13`，SDK Runtime 为 `sdk-manager-v12`。锁定依赖为 DBOS 3.3.0、官方 DBOSRunner 0.3.0 和 OpenAI Agents SDK 0.24.0。 [部署与恢复](dbos-deployment.md)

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

`por.generate_report` 首次输入包括完整获批 Brief、Manager 结论、全部专业成果及去重后的授权原文。相同来源和正文可共享一份正文，各 Ref 保留原有定位信息。模型使用配置的 `final_report_model_max_tokens`。输出截断后要求精简，供应商实际返回上下文超限后才缩减未被 Brief 或 Manager 直接引用的原文。连接错误、空输出和两类容量错误共享三次尝试。程序校验非空和完成状态，并标记未知 URL 与证据 ID。引用授权校验只检查来源可见性。根在 `deliver_report` 原子交付完整报告和预算摘要。

## Run 内记忆与上下文

每次 SDK 调用使用独立的 `AgentContext` 和 Harness。Harness 管理身份、工具记录、引用权限、模型轮次、实际 Usage 和压缩边界。SDK 维护包含已分页工具返回的原生历史。

| 环节 | 职责 |
| --- | --- |
| 保存结果 | ToolExecutor 将成功的普通工具原文保存为 `TOOL_...`，将 SDK 原生专业成果保存为 `RESEARCH_...`。成果附带 Harness 校验的证据来源授权。记忆回查复用原引用。 |
| L1 首次分页 | ToolExecutor 保存完整原文后，向 SDK 返回带 Ref、字符偏移和回查入口的第一页，默认 6,000 字符。专业成果页附有已授权证据引用和缺口。回查工具直接返回请求的页。 |
| L2 研究进度 | 上一轮实际输入 Usage 达到阈值时，按字符上限选择一批完整旧轮次，合并为关键发现与可见引用、已完成事项、证据缺口和后续方向。保留至少最近三个完整轮次及未闭合工具调用。 |

输入过滤器将原始任务、已接受的结构化研究进度和未压缩历史交给模型。进度更新失败时继续使用上次有效边界。摘要中舍弃的 Ref 仍保有原记录和授权。`get_research_result` 和 `get_tool_result` 在本 Run 内按 Harness 权限读原文。Manager 可访问已提交的专业成果和合法关联原文。专业 Agent 只继承此前可访问的引用，Internal Knowledge 也可读取 Public Signal 成果。 [原文与成果查询](tools.md#l1-工具原文与成果查询)

`on_llm_end` 从 SDK 响应记录本次输入 Usage。原始 Usage 字段区分真实零值和缺失，下一轮过滤器直接读当前 Harness。低于阈值或缺失时沿用已有进度。供应商返回上下文超限时沿现有失败边界退出。BudgetManager 按物理调用准入与结算，专业 Agent Tool 及内部读工具免占业务工具和搜索额度。

## 持久化和恢复

| 归属 | 写入内容 |
| --- | --- |
| 根 Workflow | 冻结请求、图片和规划、时钟、澄清、审批与阶段事件。 |
| DBOSRunner | `_model_call_step` 保存 Manager 的原生模型响应及其 Usage，重放后由同一 Hook 恢复。 |
| `por.agent_context` | Manager 的结构化研究进度、已覆盖边界和原历史前缀哈希。 |
| `por.manager_tool` | 工具执行回执、原始结果引用与内部查询已返回的页。重放时从不可变原文重建首次返回，内部查询沿用已提交的页。 |
| `por.research_conclusion` | `ManagerResult` 的结论与成果引用，以及兼容工作台的复核事件。 |
| `por.generate_report` | 前序可重试结果或已生成的完整 Markdown。 |
| `por_domain.agent_memory` | Run 与角色范围内的完整工具及专业成果。 |
| 业务预算 | `run_budget` 保存汇总，`model_attempts` 和 `tool_calls` 保存物理账本。 |

重启后 Harness 从同版 SDK 的历史和已提交回执重建。未提交的专业 Step 从子 Runner 的第一轮重跑，新的物理调用各自入账。失去提交确认的旧尝试留存在记忆中，经本次成功回执或此前已提交成果授权的引用才可读取。报告授权续跑复用已提交的研究结论，交付重试复用已提交的 Markdown。 [故障恢复](dbos-deployment.md#故障恢复和用户重试)

图片预处理在线程中运行，提交模型 Step 时回到所属 Workflow 的事件循环。模型、外部工具和搜索采用调用次数硬上限。输入和输出 Token 采用已结算用量上限，L2 和报告均使用统一模型账本。 [工具执行与预算](tools.md)
