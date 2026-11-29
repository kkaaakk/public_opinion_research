# 第 01 轮 Manager Agent 迁移与功能复杂度审计

2026-11-29 · 开发基线 `953d33579961340b6c9aca08db2b020244d8eb36` · 第 00 轮方案 B。本文对照该提交的生产入口与本轮 PR 中可执行的 `workflow.manager.run_manager`。Web 和 CLI 本轮仍提交 `por.run`，其生产路径调用 `por.plan`、`por.research` 与 `por.role`。Manager 入口由 SQLite 验收 Workflow 调用，借用相同的锁定 Brief 和报告业务边界。 [基线提交](https://github.com/kkaaakk/public_opinion_research/commit/953d33579961340b6c9aca08db2b020244d8eb36) · [#75 实验审计](manager-agent-settlement.md) · [Manager 入口](../../src/open_deep_research/workflow/manager.py#L362)

## 架构和边界决策

~~~mermaid
flowchart LR
    subgraph Before["基线生产链"]
        API["Web / CLI · RunClient"] --> Run["por.run"]
        Run --> Plan["por.plan · 图片与 Brief"]
        Plan --> Gate["DBOS 澄清 / 审批"]
        Gate --> Research["por.research"]
        Research --> Public["por.role · Public Signal + DBOSRunner"]
        Research --> Knowledge["por.role · Internal Knowledge + DBOSRunner"]
        Public --> Merge["归并 → Review / 补研"]
        Knowledge --> Merge
        Merge --> Risk["风险 / 策略 · por.llm"]
        Risk --> Report["报告 · por.llm"]
        Run --> Terminal["por.events / por.finalize"]
    end
    subgraph After["本轮 Manager 验收链"]
        Candidate["run_manager · 由 DBOS Workflow 调用"] --> Prepared["prepare_research · 复用 por.plan"]
        Prepared --> Approved["锁定版本的人工审批"]
        Approved --> Manager["Manager · DBOSRunner"]
        Manager --> Fanout["por.manager_tool · Agent.as_tool"]
        Fanout --> Producers["公开 / 内部取证 · SDK Runner"]
        Fanout --> Analysts["风险 / 策略 · SDK Runner"]
        Manager --> Review["Review · 同一管理工具 Step"]
        Producers --> Projection["从已提交工具结果归并 State"]
        Analysts --> Projection
        Review --> Projection
        Projection --> Manager
        Projection --> Finish["完成门禁 → 报告 / publish_stage"]
        Finish -.-> Ports["SDK 观察与报告发布接入点"]
    end
~~~

- **调度和生命周期。** 延续方案 B。SDK 负责 Agent Loop、Agent Tool 参数和返回协议、同批并行、Hooks 与 `max_turns`。POR 给每次调用装配独立 Context、Harness 和 Executor，保持预算与领域事实共享。仅使用 SDK 清算的方案在 #75 中仍有在途任务。单独建立调用作用域会制造与公开 `ToolContext` 重叠的状态。 [调用级装配](../../src/open_deep_research/runtime/agent_tool.py#L33) · [方案比较](manager-agent-settlement.md#方案比较)
- **恢复与外部效果。** DBOSRunner 持久化 Manager 模型响应并按模型顺序发放同批 Step 的开始权。POR 明确给每个管理工具一个 `por.manager_tool` Step，在该 Step 内运行专业 Agent。已提交结果支撑 State 重建。重执行的推理和取证依旧受真实消耗账本以及既有 Operation 约束。逐子模型和逐工具提交会使恢复槽位重新依赖子 Agent 的动态输出，违背第 00 轮选择的边界。 [DBOSRunner 固定依赖](../../uv.lock) · [Step 执行](../../src/open_deep_research/runtime/tool_executor.py#L218)
- **控制面与结果。** 保留审批等待、版本校验、证据门禁、受限报告和发布接口。Manager 可以改变调用次序和并行批次，应用按已完成证据决定哪些调用合法。研究状态沿用 `DeepResearchState`。Round 02 负责生产根 Workflow 切换、重试目标和正式终态投影。 [审批边界](../../src/open_deep_research/workflow/dbos_workflow.py#L492) · [Manager 门禁](../../src/open_deep_research/workflow/manager.py#L95)

## 计量方法

下文列出主路径和改变结果的分支。箭头可以跨 Workflows、线程和 SDK 回调。比较中的 `层 / 模块 / 包装` 统计该节指定的 POR 路径，按调用事实计一次，可选分支单列。包装指转发、协议转换或持久化调用壳。真正负责准入、状态变更或领域决策的函数单独计业务层。第三方内部帧另列，避免把版本优化或 Python 栈深度误写成项目代码复杂度。代码量在文末按同一口径给出。

共同提交入口为 `cli.main → _dispatch → _submit → RunClient.create`，或 `web.runs.create → create_run → RunClient.create`。`create` 在一笔事务内锁定 owner、Session、请求指纹及配置，提交 `requests`、可选图片与三个 native Workflow 入队。Executor 启动和队列注册归 `web.executor.launch`。Manager 验收从拥有同一 Run ID 的 Workflow 内进入。 [CLI](../../src/open_deep_research/cli.py#L124) · [Web 入口](../../src/open_deep_research/web/runs.py#L123) · [事务入队](../../src/open_deep_research/web/durable.py#L332) · [Executor](../../src/open_deep_research/web/executor.py#L55)

### 1. Manager 和专业 Agent 调度

**改造前。** `run_workflow → research_workflow → role_workflow → public_signal_agent/internal_knowledge_agent → run_business_agent → SDKAgentRuntime.run → SDKContextHarness.run → DBOSRunner.run → Runner.run`。`research_workflow` 用 `start_workflow_async → wait_first_async → handle.get_result → read_research_result → assemble_research_results` 汇总并行角色输出。另一条分析链是 `research_workflow → risk_assessment/response_strategy → _generate_analysis → generate_text`，顺序由 Python 设定。 [旧调度](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/workflow/dbos_workflow.py#L322) · [旧角色入口](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/runtime/business_agent.py#L325) · [旧分析](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/workflow/research.py#L217)

**改造后。** `run_manager → _ManagerResearch.run → SDKContextHarness.run → DBOSRunner.run → Runner.run → SDK 函数批次 → tools.manager._invoke_managed → ToolExecutor.invoke → _step → invoke_step → _perform → agent_tool.specialist_tool.invoke → 原生 as_tool 回调 → SDK Runner`。组装时经 `_ManagerResearch._tools` 读取两个取证角色原 Spec 和风险、策略原 Prompt，给分析角色空业务工具目录并限制为一个模型轮次。`instructions → _accept` 将上一批成功结果投影到 State，`assignment → _blocked` 重新核对取证任务与分析前置条件。 [Manager 调度和装配](../../src/open_deep_research/workflow/manager.py#L229) · [工具回调](../../src/open_deep_research/runtime/agent_tool.py#L60) · [Runner 入口](../../src/open_deep_research/runtime/sdk_context.py#L770)

**比较。** 从入口至首个专业 Runner，POR 为 `7 / 5 / 2 → 9 / 5 / 5`。原本每轮跨 Workflow 传角色快照、等待句柄、对齐结果及预算。现在 Manager 工具返回结构化结果，父级在同一 Workflow 重建已完成状态。SDK 承担运行时扇出，DBOS 负责工具 Step 和外层模型 checkpoint。应用保留授权、Review 和 Run 界限。新增帧主要负责适配与清算，固定调度及角色 Workflow 的状态协调下降。Round 02 可移除旧的 role 入口转发、固定 fan-out/join 和分析阶段转发。 [State 重建](../../src/open_deep_research/workflow/manager.py#L159)

### 2. 工具注册、发现、装配和执行

**改造前。** 声明从 `business_tool → declare → function_tool → register_tool`，MCP 从 `build_mcp_tool` 形成同一 `BusinessTool` 定义。发现链为 `run_business_agent → _business_agent_tools → ToolManager.discover → get_all_tools → get_retrieval_tools/get_search_tool/load_mcp_tools`，然后 `load_plugin_tools → _require_enabled`。`por.role_tools` 记录 `_tool_catalog`，恢复时 `_restore_role_tools` 校验冻结的名称、Schema、域和效果。运行链为 `ToolManager.bind → ToolExecutor.bind → SDK 回调 → ToolExecutor.invoke → _step → invoke_step → _perform → business_tool 的 invoke → ToolExecutor.execute → web_search → _tavily_search → tavily_search_async → Tavily SDK`。 [旧装配](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/tools/manager.py#L60) · [旧工具执行](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/runtime/tool_executor.py#L167)

**改造后。** 生产旧路径与 Manager 共用 `discover_role_tools → _business_agent_tools → ToolManager.discover`，仍冻结目录。`ToolManager.bind → _invoke_managed` 保留原 FunctionTool 的 Schema，通过 `ToolContext.context.tool_executor → ToolExecutor.invoke → _perform` 进入子调用。其后 `_authorize → _admit` 执行领域复检及额度准入，再委托原 SDK 声明和 `ToolExecutor.execute`。Tavily 沿 `web_search → _tavily_search → tavily_search_async`，网页摘要共用 `summarize_webpage`。旧 Runtime 仍走原 `por.agent_tool` Step。 [目录](../../src/open_deep_research/runtime/business_agent.py#L325) · [绑定](../../src/open_deep_research/tools/manager.py#L49) · [执行控制](../../src/open_deep_research/runtime/tool_executor.py#L175) · [Tavily](../../src/open_deep_research/search/tavily.py#L158)

**比较。** 从装配到 Tavily 客户端之前，`11 / 4 / 5 → 9 / 4 / 3`。移除捕获具体 Executor 的 `ToolExecutor.bind`。运行期 Context 能为同一声明提供不同 Executor。父 Agent Tool Step 已拥有结果提交，子工具跳过旧工具的两层 Step 壳。域复检保护执行时权限，参数校验避免无效输入触及外部 Operation，两个边界各自有用。`_business_agent_tools` 当前有旧路径和测试夹具消费者，可在 Round 02 将测试接缝移到 `ToolManager.discover` 后删除转发。 [领域准入与调用](../../src/open_deep_research/runtime/tool_executor.py#L266)

### 3. Agent Tool 包装和 Context 注入

**改造前。** `SDKAgentRuntime.run → SDKContextHarness.run → DBOSRunner.run → Runner.run`，每个角色 Workflow 构造一套资源。SDK 直接接收 Harness，角色间隔离由 Workflows 提供。生产链无嵌套 `Agent.as_tool`。 [旧 Runner](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/runtime/sdk_runtime.py#L240) · [旧 Harness](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/runtime/sdk_context.py#L743)

**改造后。** `_ManagerResearch._tools → specialist_tool → Agent.as_tool → register_tool` 构建声明。进入 `specialist_tool.invoke` 后，`assignment` 返回经批准的 Brief 和任务快照，构造调用级 Harness、Executor，然后用 `dataclasses.replace(parent, ...)` 生成子 `AgentContext`。回调委托 SDK 原句柄的 `_run_agent_impl → resolve_agent_tool_input → Runner.run`，保留 SDK 生成的子 ToolContext 和 Usage。`SDKContextHooks` 与 `filter_model_input` 按 SDK 当前 Context 找到本次 Harness。`invocation` 负责退出清算，包装入口的 `finally` 恢复传入 ToolContext 的父对象。 [子回调](../../src/open_deep_research/runtime/agent_tool.py#L60) · [Hooks](../../src/open_deep_research/runtime/sdk_context.py#L125) · [SDK 0.24.0 Agent.as_tool](https://github.com/openai/openai-agents-python/blob/v0.24.0/src/agents/agent.py#L606-L842)

**比较。** Agent Tool 的调用级 POR 包装 `0 → 2 层 / 2 模块`。新传递的私有状态包括工具记录、任务 ID、轮次、滚动摘要和活动中的 Future。预算对象及 StageContext 领域作用域共享。SDK 假设同一工具对象可服务多次调用，绝不能把子执行状态留在工具对象上。两个包装分别承担注入/恢复和有界清算。Round 02 可以收敛旧的角色装配，但仍需显式调用级 Context。

### 4. 模型调用与上下文压缩

**改造前。** `SDKContextHarness.run → DBOSRunner.run → DBOSModelWrapper.get_response → _model_call_step → MeteredModel.get_response → metered_model_response → MeteredModel._response → provider.get_response`。输入分支是 `durable_filter_model_input → prepare → filter_model_input → _compact_history → summarize_history → generate_text → _generate → execute → metered_model_response → request → provider`。角色退出再 `SDKAgentRuntime._report_messages → _compress_research → generate_text`，保留旧协议转换和角色报告压缩。 [旧模型及报告压缩](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/runtime/sdk_runtime.py#L65) · [旧上下文](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/runtime/sdk_context.py#L183)

**改造后。** Manager 保留相同的 DBOSRunner 模型和 `por.agent_context` checkpoint。子 SDK Runner 直接使用 `MeteredModel` 和 `filter_model_input → _compact_history → summarize_history → generate_text → _generate → execute → metered_model_response → request → provider`。子摘要与子模型响应独立于 Manager；它们在整体管理工具 Step 内发生。`_final_text` 取 SDK 的明确角色终稿，因此新链避开旧的消息转换和额外角色报告压缩。最终报告、Review 与 Brief 继续复用有界生成。 [MeteredModel](../../src/open_deep_research/runtime/sdk_runtime.py#L65) · [上下文过滤](../../src/open_deep_research/runtime/sdk_context.py#L323) · [滚动摘要](../../src/open_deep_research/runtime/sdk_context.py#L567) · [SDK 输出](../../src/open_deep_research/runtime/agent_tool.py#L26)

**比较。** 对比子角色一次滚动压缩 `10 / 3 / 5 → 8 / 3 / 3`。原始协议消息由 SDK 持有，POR 只提交模型窗口与成对工具消息保护。Provider 完成校验、token 容量、摘要失败分级及非抢占模型取消等待仍有必要。新链增加 Manager 决策轮次，断点更粗，角色终稿的引文丰富度和实际净成本留待第 02 轮业务测量。 [有界 SDK 模型生成](../../src/open_deep_research/llm/generation.py#L74) · [模型设置和调用](../../src/open_deep_research/workflow/manager.py#L287)

### 5. 预算准入、统计和结算

**改造前。** `MeteredModel.get_response → metered_model_response → begin_model_call → owned_io → finish_owned → start_model_attempt → require_live_effect`，随后 `provider.get_response → end_model_call → commit_receipt → finish_model_attempt`。`ToolExecutor._admit → admit_tool_call → require_live_effect → can_spend_tool_call` 计逻辑工具调用及搜索，`_settle_call → finish_tool_call` 写终态。SDK Hook `on_llm_end → capture_budget_usage` 从模型响应构建阶段投影。 [预算基线](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/budget.py#L143) · [旧工具准入](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/runtime/tool_executor.py#L343)

**改造后。** 同一路径负责模型和工具准入，子调用共用父 `_RunBudget`。新路径 `run_manager → por.manager_usage → _physical_usage → model_bill/tool_ledger → compose_run_usage` 从物理账本冻结报告前用量。恢复已提交管理工具 Step 时只投影保存的 delta，跳过 provider。重新执行子步骤时每次真实模型请求有独立账单，工具 ledger ID 纳入本次子执行 attempt，保留真实重发计数。管理工具调用以 SDK 轮次和业务门禁约束，外部业务工具和检索仍各自按既有定义计费。 [预算共享](../../src/open_deep_research/runtime/agent_tool.py#L60) · [用量冻结](../../src/open_deep_research/workflow/manager.py#L356) · [物理准入](../../src/open_deep_research/budget.py#L143)

**比较。** 单次模型准入 `7 / 4 / 2 → 7 / 4 / 2`。旧运行的两个角色各有本地投影，新链汇总同一 Run 投影并增加一笔报告前账本读取。数据库请求行锁、token 保守预留、失败账单和最终报告余额都有独立职责。SDK Usage 可表达当前 Runner 的响应，跨重执行的物理统计来自 `model_attempts`、`tool_calls`。受控账本在 SQLite 用例中拒绝超额搜索。真实 PostgreSQL 并发事务的验收安排在 Round 02。

### 6. 并行工具执行和异常清算

**改造前。** SDK 的 `Runner.run → AgentRunner._run_impl → run_single_turn → get_single_step_result_from_response → execute_tools_and_side_effects → _execute_tool_plan → gather_with_cancel → execute_function_tool_calls → _FunctionToolBatchExecutor.execute → _drain_pending_tasks / _run_single_tool` 执行同批工具。POR `ToolExecutor.invoke` 为每个逻辑调用保存 Future。退出时 `SDKContextHarness.run → _settle_owned → settle → ToolExecutor.drain`，清算结束后划分未启动、已终止和超时仍在途的调用。 [旧清算](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/runtime/sdk_context.py#L674) · [SDK 批处理](https://github.com/openai/openai-agents-python/blob/v0.24.0/src/agents/run_internal/tool_execution.py#L1627-L1863)

**改造后。** 父子两级均用 SDK 函数批次。子出口 `specialist_tool.invoke → Harness.invocation → _settle_owned → settle → ToolExecutor.drain`，父出口 `Harness.run → invocation → _settle_owned → settle → ToolExecutor.drain`。父 Executor 的 Future 跟踪整段管理工具调用。`_settle_owned` 以 `shield` 拥有清算任务并恢复取消，`_closing` 拒绝后来到达的工具体，同步或配置为需要排空的工具经 `finish_owned` 等待已经开始的 I/O。普通工具异常成工具消息，业务门禁拒绝也允许 SDK 后续决策。执行控制异常沿 SDK cause 传播，越过 Manager Tool Step 时恢复类型。 [共享清算](../../src/open_deep_research/runtime/sdk_context.py#L701) · [控制分类](../../src/open_deep_research/runtime/tool_executor.py#L266) · [异常链](../../src/open_deep_research/workflow/execution.py#L104)

**比较。** 对单个子调用的清算 `4 / 2 / 2 → 5 / 3 / 3`。新增子包装帧，父级多一层等待所有子包装器退出。SDK 的失败取消与业务清算职责不同，#75 已观测到 SDK 退出之后仍在途的工具。`BatchSettlement` 能保留未决 ID 和超时原因。Round 02 可评估将 `last_settlement` 的旧调用者改用一次返回值，前提是部分报告、观察和取消路径有等价验证。

### 7. Operations 幂等与副作用保护

**改造前。** `ToolExecutor._perform → SDK/MCP 验参 → ToolExecutor.execute → operation_id/ledger_id → owned_io → finish_owned → start_operation → require_live_effect`。Operation 原身份由 Workflow ID、工具名和 SDK call ID 派生。Apify 启动 `_call_mcp_tool → remember → remember_apify_run → commit_receipt → record_apify_run` 保存 Actor Run ID。成功或不确定的结果经 `commit_receipt → finish_operation`。重复效果有 Actor 引用时走 `lookup → _call_mcp_tool(get-actor-run)`。 [旧 Operation](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/workflow/execution.py#L358) · [旧执行入口](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/runtime/tool_executor.py#L466)

**改造后。** 子 Operation 的可重现身份是 `(Workflow ID, 管理工具 Step ID, 可信工具名, 规范化的参数对象)`。本次调用的账本 ID 使用独立 attempt 和 SDK call ID。`specialist_tool.invoke → confirm_operations → owned_io → finish_owned → pending_agent_operations` 在输入和退出处检查该 Step 的未决效果。已有可用 Actor 引用时，仅允许匹配的保护操作使用原回执查询。在收据确认前其它保护操作被拦截。缺引用、未知结果和报告结束时残留的未决效果阻止提交。已确认返回而缺少结果引用的其它保护工具保留收据并停止，明确呈现结果不可重建。受控测试模拟回执和故障。 [效果身份与检查](../../src/open_deep_research/runtime/tool_executor.py#L389) · [查账边界](../../src/open_deep_research/workflow/execution.py#L374) · [MCP 原回执查询](../../src/open_deep_research/mcp/tool_wrapper.py#L145)

**比较。** 从 `execute` 到认领数据库效果 `5 / 2 / 2 → 5 / 2 / 2`，另增子 Step 首尾的 `5 / 3 / 2` 核对路径。SDK call ID 会随子模型重执行改变，故保留跨重放的业务指纹和保护查账。SDK `UserError` 的 cause 经 `persisted_control_error` 取回业务类型，`RunJSON` 序列化保留 `unknown_outcome` 与用量。DBOS 负责 Step 记录。POR 保护外部效果的归属和可查询性。Round 02 应通过受控供应商回执验证真实重执行、事务竞争与旧 Executor fencing。 [控制错误](../../src/open_deep_research/workflow/execution.py#L131) · [RunJSON](../../src/open_deep_research/web/run_data.py#L56)

### 8. 图片、Brief、Plan、澄清和审批

**改造前。** `run_workflow → planning_workflow → uploaded_query_message → read_request_images` 按需取附件。`enrich_query_images → build_query_image_context` 将理解结果转为标记消息。`planning_workflow → plan_research → _brief_response → generate_structured → _generate → execute → metered_model_response → request → provider` 验证 `PlanDecision`，限制澄清、Brief 长度及一次压缩。CLI/Web 的 `approve/clarify → RunClient.approve/clarify → _human_command` 核对 owner、版本、阶段和期限，发送原生命令。`receive_interaction → DBOS.recv_async → clock` 处理等待、失效和过期。`edit → validate_brief → brief_metadata` 更新版本，`revise → planning_workflow → revise_brief → _brief_response` 消耗成功的 AI 修改额度。 [旧根流程](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/workflow/dbos_workflow.py#L493) · [控制面](../../src/open_deep_research/web/durable.py#L1106) · [业务验证](../../src/open_deep_research/workflow/brief.py#L17)

**改造后。** `run_manager → prepare_research(require_approval=True)` 复用图像、Plan、澄清、AI 修改和人工编辑分支。最多三轮澄清、三次成功 AI 修改。锁定 `brief/version/hash/revision` 和原生 `brief_locked` 事件后才进入 `_ManagerResearch.run`。审批和澄清以原生 Workflow 等待为边界。旧入口调用同一 `prepare_research`，仍按已提交 Run 的反馈配置处理。 [计划 Workflow](../../src/open_deep_research/workflow/dbos_workflow.py#L227) · [共享审批路径](../../src/open_deep_research/workflow/dbos_workflow.py#L492) · [Plan 和 AI 修改](../../src/open_deep_research/workflow/intake.py#L314)

**比较。** 固定至 Plan provider 请求前，`9 / 3 / 3 → 10 / 4 / 3`。新增一层共享入口，DBOS 命令与业务验证边界保持。审批期限、版本绑定和修改上限决定能否进入模型研究，直接复用比将控制流程包装成工具更省状态。Round 02 可以收敛唯一生产入口并审查短版计划 Workflow 的保留边界。

### 9. 证据、Review、补研和报告

**改造前。** `research_workflow → role_workflow → run_business_agent → ResearchRoleResult → read_research_result → assemble_research_results`，并调用 `review_round → research_review → generate_structured → _generate → execute → metered_model_response`。`followup_assignments → _effective_followup_tasks → _build_followup_send_payload` 构造下一轮角色包。证据充分或无新任务时，依次 `risk_assessment / response_strategy → _generate_analysis`，最后 `generate_final_report → generate_text → _generate → por.llm → apply_patch`。 [旧证据控制](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/workflow/dbos_workflow.py#L300) · [旧任务生成](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/workflow/research.py#L62)

**改造后。** `specialist_tool.invoke` 把原生终稿、真实成功的非 core 工具与本次分配任务出为 `ResearchRoleResult`。`_ManagerResearch.instructions → _accept → apply_patch` 以相同顺序汇集已提交结果，保留旧报告字段和 Review/任务合同。Manager 决定何时调用 `review_evidence → research_review → generate_structured → _generate → execute → metered_model_response`。`_effective_followup_tasks` 继续处理重复、禁用角色、缺描述和轮次上限；取证未取得有效工具证据时，该任务仍可被下一次 Review 提出。策略需等已启用的风险分析结束。结尾再检查已完成 Review、无待派任务且已启用角色齐备，调用 `generate_final_report → generate_text → _validate_report → publish_stage → apply_patch`。报告校验检查了可用 Markdown 正文，事实覆盖、正确归因和引文真实性仍由证据与 Review 决定。 [补研过滤](../../src/open_deep_research/workflow/research.py#L62) · [投影和完成门禁](../../src/open_deep_research/workflow/manager.py#L146) · [报告校验](../../src/open_deep_research/workflow/reporting.py#L31)

**比较。** 从研究入口到 Review 的计量调用，`7 / 3 / 2 → 14 / 6 / 6`。新增 SDK 调度、管理 Step 和类型投影，从全量角色包传递改为逐调用报告及任务。State 只能在批次之后消费结果，同批越过依赖的调用得到稳定拒绝。报告结构检查是新增自动化保证。Round 02 可删除仅供原循环使用的发送载荷、分支收集和阶段转发，保留可执行任务过滤、真实证据标识和报告门禁。

### 10. MCP、Plugins、Skills 和 RAG

**改造前。** `ToolManager.discover → get_all_tools → load_mcp_tools → _load_server_tools → MCPServerSpec.create → list_tools → build_mcp_tool`。插件从 `load_plugin_tools → load_role_plugins → _load_plugin → _load_servers/_load_skill`，为允许的角色组装 `build_load_skill_tool → load_skill → _skill_payload`。执行走 `_mcp_tool_invoker.invoke → jsonschema.validate → ToolExecutor.execute → _call_mcp_tool → MCP SDK call_tool → _normalise_result`。本地 RAG 走 `ToolExecutor.execute → rag_search_tool → _rag_search → search_rag_context → RAGPipeline.query → HybridChunkRetriever.retrieve`，`search_rag_context` 先取 Pipeline 并按配置改写查询。`RAGPipeline.query` 调 `indexer.ensure_ready → embed_query → retrieve → rerank → _filter_results → build_answer_ready_context`，索引和混合召回归 RAG。 [旧 MCP 包装](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/mcp/tool_wrapper.py#L124) · [插件](../../src/open_deep_research/tools/plugins.py#L298) · [RAG 入口](../../src/open_deep_research/tools/rag_tool.py#L44) · [RAG Pipeline](../../src/open_deep_research/rag/service.py#L235)

**改造后。** `discover_role_tools` 同样生成每个角色可见的 MCP、Skill 和 RAG 目录。子工具实际执行用当前 `AgentContext.tool_executor`。MCP 包装从 `AgentContext.harness.results` 读取本次验参记录，继续走同一个执行器并使用 SDK MCP transport。Skill 装配仍保留角色、依赖和路径校验。RAG 工具入口、查询改写、证据截断和索引算法保留原实现。 [MCP 回调](../../src/open_deep_research/mcp/tool_wrapper.py#L145) · [Skills](../../src/open_deep_research/tools/plugins.py#L346) · [检索工具](../../src/open_deep_research/tools/rag_tool.py#L85)

**比较。** RAG 主链 `6 / 4 / 2 → 6 / 4 / 2`。改变的是调用级 Executor 和角色调度；消息传输、Schema 校验、RAG 来源格式和请求异常边界沿用。工具装配受控用例验证权限、Skill、MCP、RAG 路由。真实检索质量、检索延迟和供应商调用频次没有实测结论。

### 11. DBOS 持久化和恢复

**改造前。** `RunClient.create → enqueue_in_transaction → run_workflow → planning_workflow/research_workflow → role_workflow → run_business_agent → SDKAgentRuntime.run → SDKContextHarness.run → DBOSRunner.run`。每个角色的模型 Step、`por.agent_context`、`por.agent_tool` 分别提交。原生 `get_result` 取结果，应用 `RunClient.retry → _retry_plan → retry_targets/failure_target` 验证代次和效果，`finalize_workflow → apply_retry → retry_execution → DBOSClient.rewind_workflow` 单独执行授权。 [旧持久调度](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/workflow/dbos_workflow.py#L493) · [失败与重试](../../src/open_deep_research/workflow/dbos_workflow.py#L821)

**改造后。** 验收 Workflow → `run_manager → _ManagerResearch.run → SDKContextHarness.run → DBOSRunner.run → _wrap_agent / DBOSModelWrapper.get_response → _model_call_step`。Turnstile 发放确定性开始顺序，`ToolExecutor._step → DBOS.run_step_async → invoke_step` 提交输出、观察和预算。子 Runner 在外层 Step 中运行，`native_step_available` 守住嵌套边界。`_accept` 从 Tool 结果重建 State；完整已提交的结果可重用。移除一个未提交管理工具 Step 的运行现场后，需要从子 Agent 第一轮模型重新执行，预算和 Operation 从已落账事实约束。生产 Finalizer 的目标解析仍对应旧 Workflow 树。 [管理 Step](../../src/open_deep_research/runtime/tool_executor.py#L218) · [原生 Step 条件](../../src/open_deep_research/workflow/execution.py#L53) · [SQLite journal 验收](../../tests/test_manager_agent.py)

**比较。** 从研究入口到顶层 SDK Runner 前 `7 / 5 / 2 → 3 / 2 / 1`。本轮验收链保留 Plan Workflow，专业 Agent 恢复责任收敛到 Manager 的模型、输入窗口和 Agent Tool。整体 Step 扩大重算窗口，必须结合预算、未知操作保护和原生错误编码。SQLite 验证同一 Workflow 原生 rewind 后复用已提交 checkpoint，真实进程退出与跨 Executor 未提交窗口在 Round 02 验收。

### 12. 事件发送和终态处理

**改造前。** 业务状态 `send_event → DBOS.send_async → events_workflow → append → DBOS.write_stream_async / set_event_async`。阶段出入口 `observe_stage / publish_stage → commit_stage → run_transaction → _commit_stage → stage_event → publish_event`。SDK 观察 `Harness._observe → StageContext.observe → publish_event`。读取链 `subscription → event_stream → RunClient.read_events / stream_finished`。`finalize_workflow → wait_for_terminal → completion_facts → terminal_frames → send_event(_terminal)` 依代次发布单一终态批次，`RunClient._outcome` 从原生状态、可交付结果和账本读终态。 [旧事件 Workflow](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/workflow/dbos_workflow.py#L677) · [旧 Finalizer](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/workflow/dbos_workflow.py#L1012) · [SSE](../../src/open_deep_research/web/runs.py#L370)

**改造后。** `run_manager → observe_stage/publish_stage` 接入既有阶段记录与原生报告 Event。`SDKContextHooks.on_tool_end → _observe → StageContext.observe → publish_event` 用子执行 attempt 限定观察 ID，避免相同内层 call ID 的观察互相覆盖。父/子清算仍通过各自观察出口。当前生产终态仍沿原链。正式切换需要将 Manager State、角色产物和新失败 Step 投影给该单写者及 Finalizer。 [新观察路由](../../src/open_deep_research/runtime/sdk_context.py#L125) · [阶段投影](../../src/open_deep_research/workflow/manager.py#L362) · [终态单写入口](../../src/open_deep_research/workflow/dbos_workflow.py#L1023)

**比较。** 主阶段交付段 `7 / 3 / 3 → 7 / 3 / 3`。新角色事件多一个稳定作用域字段的派生，原生 Stream offset、版本事件、完成事实查询和应用终态发布职责一致。Round 02 可删旧角色 Workflow 的观察和结果映射，须同步验证原 Run Stream、SSE 暂停恢复、授权 retry 和单终态批次。

## 复杂度汇总

| 功能 | 趋势 | 原因与第 02 轮边界 |
| --- | --- | --- |
| Manager 与专业 Agent 调度 | 降低 | 专业 Agent 的并行与完成由 SDK 承担，省去角色 Workflow 和固定收集路径。第 02 轮退役旧编排后兑现整体代码收益。 |
| 工具注册、发现、装配、执行 | 降低 | 一个调用时绑定，子工具沿原执行器运行。旧生产角色的独立 Step 在其退役时移除。 |
| Agent Tool 和 Context | 增加 | 调用级隔离、原生回调委托及恢复父 Context 是必要边界。可去掉旧 Runtime 的重复角色组装。 |
| 模型与压缩 | 降低 | 子模型和摘要用既有 SDK 路径，省去独立 checkpoint 及终稿再压缩。实际模型总调用和引文保留率需验证。 |
| 预算 | 增加 | 子重执行的物理计数和报告前真实账单投影有必要。Finalize 接上新结果后可减少展示投影，准入和账本应保留。 |
| 并行与清算 | 增加 | 父级跟踪整个管理工具，子级清算已启动业务工具。可在验证取消和部分产物后减少 `last_settlement` 的可变镜像。 |
| Operations | 增加 | 外层 durable 身份与内层尝试身份解决跨重放计数和副作用去重。旧角色排空后可移除双 ID 规则的旧分支，保留回执而非缓存。 |
| Brief、澄清和审批 | 基本持平 | 抽取共享准备函数，继续用 DBOS 持久等待和相同版本合同。第 02 轮验证根 Workflow 切换期间的待审批历史。 |
| 证据、Review、补研、报告 | 增加 | 本轮需接受模型调度并确定性重建状态，还需阻止跳过证据和报告门禁。可退役旧补研载荷、角色结果归并和阶段转发。 |
| MCP、Plugins、Skills、RAG | 基本持平 | 共享装配、传输与检索；专用角色 Context 在入口传入。RAG 自身无需改动。 |
| DBOS 持久化与恢复 | 降低 | 子阶段由一个整体 Step 承担，父层有明确 checkpoint。粗粒度重放及正式失败切点需按第 02 轮验证。 |
| 事件和终态 | 基本持平 | 沿用提交、Stream 和 Finalizer。第 02 轮完成 Manager 输出与重试代次映射。 |

## 有效代码行

生产 Python 与 pytest 文件分别计。有效行是由 Python `tokenize` 产生实际语法 token 的非空物理行，过滤注释、缩进、换行等布局 token，再排除 AST 识别的模块、类和函数 docstring。跨行有效字符串保留非空行，例如 Prompt、SQL 和测试 fixture。旧值用 `git show 953d3357:<path>`，路径未创建时为零，当前值读本轮 PR 的同路径。输入按 `utf-8-sig` 解码。每行统计列出的完整模块，以便复核。共享模块和验收用例出现在多个功能组，功能行数不可相加。

生产模块路径以前缀 `src/open_deep_research/` 为准。测试列中的名称以前缀 `tests/test_` 和后缀 `.py` 为准。

| 功能 | 生产模块 | 生产 前 → 后 | 测试模块 | 测试 前 → 后 |
| --- | --- | ---: | --- | ---: |
| Manager 与专业 Agent | `workflow/{dbos_workflow,manager,research}`、`runtime/{business_agent,sdk_runtime}` | 1775 → 2163 | manager_agent、python_workflow_sdk、sdk_runtime | 857 → 1504 |
| 工具 | `tools/{__init__,manager,registry}`、`runtime/tool_executor` | 750 → 803 | business_tools、public_opinion_tool_permissions、mcp_sdk_tools | 1629 → 1629 |
| Agent Tool 与 Context | `runtime/{agent_tool,sdk_context}` | 741 → 872 | manager_agent、sdk_context、sdk_compaction | 615 → 1264 |
| 模型与压缩 | `llm/{generation,context}`、`models/sdk`、`runtime/{compaction,sdk_runtime,sdk_context}` | 1644 → 1665 | sdk_runtime、sdk_compaction、model_admission | 874 → 874 |
| 预算 | `budget`、`runtime/{sdk_runtime,tool_executor}` | 1417 → 1453 | manager_agent、model_admission、tool_budget_admission、budget_isolation、durable_accounting | 575 → 1222 |
| 并行与清算 | `runtime/{agent_tool,sdk_context,tool_executor}`、`workflow/execution` | 1627 → 1823 | manager_agent、sdk_context、tool_control_errors | 474 → 1123 |
| Operations | `workflow/execution`、`web/run_data`、`runtime/tool_executor`、`mcp/tool_wrapper` | 1451 → 1519 | manager_agent、business_tools、mcp_sdk_tools、tool_control_errors | 1574 → 2221 |
| Brief 与审批 | `workflow/{brief,intake,dbos_workflow}`、`web/durable` | 2607 → 2615 | manager_agent、research_brief、brief_dbos、vision_budget | 1299 → 1946 |
| 证据与报告 | `workflow/{research,reporting,python_state,manager}`、`state` | 677 → 1071 | manager_agent、research_results、report_budget、python_workflow_sdk | 668 → 1315 |
| MCP / Plugins / RAG | `mcp/{tools,tool_wrapper}`、`tools/{plugins,rag_tool}`、`rag/{service,retriever,query_rewriter}` | 1967 → 1967 | mcp_sdk_tools、plugins、public_opinion_tool_permissions | 2170 → 2170 |
| DBOS 恢复 | `workflow/{dbos_workflow,dbos_config,transactions,manager}`、`web/{durable,run_data}` | 2643 → 3022 | manager_agent、native_agent_replay、dbos_unit、dbosrunner | 891 → 1538 |
| 事件与终态 | `workflow/{dbos_workflow,transactions,manager}`、`web/{observations,runs,durable}` | 2805 → 3181 | dbos_unit、dbos_contracts、telemetry | 2396 → 2397 |

去重后的改动文件有效行如下。`SDKContextHooks` 移动了原有观察代码，物理 diff 会同时计移动的增删。`docs/audits/manager-agent-migration.md` 是审计交付，不计入 Python 源码列。

实现提交 `dc3aecac34ea98a0d4779ca9a66451bc556bbe4d` 的 `git diff --numstat` 为生产 Python 13 个文件 `+916 / −224`，测试 7 个文件 `+742 / −17`。这里的物理增删含注释、空行和移动。

| 改动模块 | 类型 | 前 → 后 |
| --- | --- | ---: |
| `mcp/tool_wrapper.py` | 生产 | 233 → 233 |
| `runtime/agent_tool.py` | 生产 | 0 → 109 |
| `runtime/business_agent.py` | 生产 | 349 → 354 |
| `runtime/sdk_context.py` | 生产 | 741 → 763 |
| `runtime/sdk_runtime.py` | 生产 | 315 → 314 |
| `runtime/tool_executor.py` | 生产 | 453 → 490 |
| `tools/manager.py` | 生产 | 90 → 106 |
| `web/run_data.py` | 生产 | 332 → 335 |
| `workflow/dbos_workflow.py` | 生产 | 865 → 873 |
| `workflow/execution.py` | 生产 | 433 → 461 |
| `workflow/manager.py` | 生产 | 0 → 368 |
| `workflow/reporting.py` | 生产 | 96 → 114 |
| `workflow/research.py` | 生产 | 246 → 254 |
| **生产合计** | | **4153 → 4774（+621）** |
| `tests/test_business_tools.py` | 测试 | 543 → 543 |
| `tests/test_manager_agent.py` | 测试 | 0 → 647 |
| `tests/test_mcp_sdk_tools.py` | 测试 | 895 → 895 |
| `tests/test_sdk_compaction.py` | 测试 | 277 → 277 |
| `tests/test_sdk_context.py` | 测试 | 338 → 340 |
| `tests/test_sdk_runtime.py` | 测试 | 440 → 440 |
| `tests/test_telemetry.py` | 测试 | 593 → 594 |
| **测试合计** | | **3086 → 3736（+650）** |
| 新建的临时兼容模块或运行时选择器 | 兼容 | **0 → 0** |

生产旧路径暂时保留。单计独有的 `role_workflow`、`review_round`、`research_workflow`、`SDKAgentRuntime` 与 `_compress_research` 定义体，有效行 `445 → 444`（不含其上方装饰器）。这部分已包含在生产表。第 02 轮确认消费者和历史边界后再评估删除。`prepare_research`、角色 Schema、预算、Operation 和发布能力为共用实现。

## 验证记录

从 PR Worktree 根目录运行。`$python` 是按根锁文件安装的开发环境。已核对运行包与锁文件的 `openai-agents==0.24.0`、`dbos==3.3.0`、`dbos-openai-agents==0.3.0`。SQLite 用例安装实际 DBOS 与 SDK，替换推理、PostgreSQL 业务账本和事件 relay，保留 journal、版本审批等待、FunctionTool、Step、序列化与 rewind。

~~~powershell
$env:PYTHON_DOTENV_DISABLED = '1'
$env:OPENAI_AGENTS_DISABLE_TRACING = '1'
$env:PYTHONPATH = (Join-Path $PWD 'src')
$python = 'C:/codex_workspace/Public Opinion Research/.venv/Scripts/python.exe'
$pytestArgs = @('-q', '--disable-warnings', '--disable-socket',
  '--allow-unix-socket', '--allow-hosts=127.0.0.1,::1', '--tb=short')
$tests = @(
  'test_manager_agent', 'test_business_tools', 'test_mcp_sdk_tools',
  'test_plugins', 'test_public_opinion_tool_permissions', 'test_sdk_context',
  'test_sdk_compaction', 'test_sdk_runtime', 'test_model_admission',
  'test_tool_budget_admission', 'test_tool_control_errors',
  'test_python_workflow_sdk', 'test_report_budget', 'test_research_brief',
  'test_vision_budget', 'test_telemetry'
) | ForEach-Object { "tests/$_.py" }
& $python -m pytest @pytestArgs @tests
$changed = git diff --name-only 953d3357 HEAD -- '*.py'
& $python -m ruff check --select E,F,I --ignore E501 @changed
& $python -m ruff format --check src/open_deep_research/runtime/agent_tool.py src/open_deep_research/workflow/manager.py tests/test_manager_agent.py
& $python -m compileall -q src/open_deep_research @changed
git diff --check 953d3357 HEAD
~~~

| 检查 | 证据 |
| --- | --- |
| 定向 pytest | 264 条既有用例通过，8 条 integration 未选中。首次合跑时新用例中有 3 条通过，1 条因夹具沿用默认关闭预算而失败。夹具显式开启预算后，仅重跑 Manager 文件，4 条全部通过。 |
| Ruff、格式、编译、补丁空白 | E/F/I、三个新 Python 文件的格式、生产源码与改动测试编译、`git diff --check` 通过。 |
| 受控全业务 | 旧版本和异 owner 审批不得启动研究。验证一次澄清、一次 AI 修改和一次人工编辑后锁定。相同公开 Agent 并行两次，共享预算、独立 Executor/Context/摘要。两个取证角色完成后 Review，补研查证、再次 Review、风险、策略、完整报告。 |
| 取消及错误 | 子调用收到二次取消仍排空并恢复父 Context。已有断言覆盖 Hook 未启动记录、在途超时、普通失败和控制错误。SQLite 读取管理工具错误和 Workflow 错误，保留 `ExecutionControlError.unknown_outcome`。 |
| 保护效果 | 同一个管理 Step 与业务参数在换子 Call ID 后得到相同 Operation ID，并获得不同物理 ledger ID。模拟原 Actor 回执只执行 lookup。缺少引用时阻断。现有 MCP、工具权限、Skills 与账本测试覆盖其他构件。 |
| SQLite 原生持久化 | 核对 `_model_call_step`、`por.manager_tool` 以及子级无 `por.agent_tool`。同一 Workflow 的已提交前缀 rewind 保留报告与 receipts，跳过 provider / 工具体。 |
| 基线环境 | 用户收窄范围之前的一次离线基线为 1003 通过、2 跳过、212 未选中。仅 `test_abrupt_process_kill_loses_only_unexported_memory` 失败，Windows 沙箱 `taskkill` 返回账户凭据错误。该进程杀死试验移交第 02 轮。 |

第 02 轮的验证范围包含 PostgreSQL 账本事务与真实并发准入、执行器进程中断、未提交管理 Step 整段重执行、受控供应商回执和跨 Executor fencing。已提交恢复只在本机 SQLite、同一进程中验证。生产 Event Stream、SSE 终态与 Finalizer 切换、待审批旧日志排空和真实舆情研究留到该轮。RAG 验证范围为 Agent 调度和工具绑定，`dataset-v1` 的检索质量和时延评测不属于本轮改动。模型、Tavily 与 Apify 使用受控响应。

## 与方案 B 的实现差异及第 02 轮边界

- 官方 DBOSRunner 0.3.0 的模型封装与工具顺序器保持原样。`por.manager_tool` 由现有 ToolExecutor 的 Step 路径承载，Review 使用相同边界。无需另建 Agent Tool 执行器。
- Manager 过程先持久化锁定 Brief，再启动可自主调度的研究 SDK 会话。现有 `por.plan` 消化澄清后的再规划和 AI 修改；角色和 Review 工具始终在审批之后运行。管理会话终止后，应用用结构化 State 合成并检查报告。
- analysis 的风险和策略沿用原 Prompt，业务工具列表为空，通过单轮 Agent Tool 调用。研究角色的 SDK 终稿承担原证据报告合同。异常或模型未完成时拒绝产出伪报告。实际长证据保留质量留待第 02 轮验收。
- 第 02 轮将 `run_manager` 接到实际 `por.run`，对齐业务 Queue 的全局/owner 并发策略、状态/历史检索、重试切点与终态。排空与新版本不兼容的 journal 后，删除 `por.research`、`por.role`、过时的 `por.plan` 路径、旧 Transcript/压缩/角色收集和过渡测试。Round 01 的结果为单一 Draft PR，供验收后决定切换。
