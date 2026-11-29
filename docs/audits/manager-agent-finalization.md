# 第 02 轮 Manager Agent 最终架构与复杂度审计

2026-11-29。第 00 轮基线为 `953d33579961340b6c9aca08db2b020244d8eb36`，第 01 轮为 GitHub 合并提交 `a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9`。第 02 轮在同一主工作区的 `codex/manager-agent-finalization` 上实施。第 01 轮的生产入口仍执行第 00 轮拓扑，以下第 01 轮调用链列的是该版本实际可运行的 Manager 验收路径，同时注明仍由旧入口处理的分支。 [第 00 轮方案 B](manager-agent-settlement.md) · [第 01 轮对照](manager-agent-migration.md)

## 决策与边界

方案 B 在 `por-manager-v1` 成为生产执行路径。根 Workflow 独立拥有图片、Plan、澄清、审批、Manager 和报告。Manager 使用 DBOSRunner 0.3.0，专业 Agent Tool 使用 OpenAI Agents SDK 0.24.0 原生 `as_tool()` 和 Runner。DBOS 3.3.0 保留请求、队列、Step、Event 及 Stream 的执行合同。 [架构图](../architecture/agent-loop.md#执行架构) · [应用版本配置](../../src/open_deep_research/workflow/dbos_config.py#L13)

| Workflow | 职责和边界 |
| --- | --- |
| `por.run` | Business Queue 按 owner 准入。确定性代码锁定获批 Brief，Manager 调度研究并通过业务门禁，根合成报告。 |
| `por.events` | 单写者消费既有原生邮箱，保证有序读 offset、角色报告定位、等待和终态交付水位。 |
| `por.finalize` | 处理持久取消意图、单次授权 rewind、实际物理账本和退出清算。向 relay 提交一批终态。 |

DBOS 3.3.0 的 `recv_async` 等待期间保留 Business 席位。全局和 owner 准入沿用原生队列，长时间等待会减少可执行余量。切换时按实际人工交互负载校核容量。事件和 Finalizer 使用各自队列。 [锁定版 DBOS recv](https://github.com/dbos-inc/dbos-transact-py/blob/3.3.0/dbos/_dbos.py#L1789) · [容量说明](../architecture/dbos-deployment.md#executor队列和并发)

## 调用链统计口径

用第 01 轮的 `层 / 模块 / 包装` 口径。每行统计该功能的指定主段，第三方帧与旁路另述。包装层包括协议委托、持久 Step 壳与单纯转发。业务授权、状态变更和结算独立计层。各模块完整有效行跨功能可重复，汇总时按路径去重。表中路径相对于 `src/open_deep_research/`，省略 `.py`。

| 功能 | 自研层 / 模块 / 包装，第 00 → 01 → 02 轮 | 模块有效行，第 00 → 01 → 02 轮 | 统计模块 |
| --- | --- | ---: | --- |
| 1 Manager 与专业 Agent | 7 / 5 / 2 → 9 / 5 / 5 → 9 / 5 / 4 | 1775 → 2163 → 1441 | `workflow/dbos_workflow`、`workflow/manager`、`workflow/research`、`runtime/business_agent`、`runtime/sdk_runtime` |
| 2 工具注册、发现、装配与执行 | 11 / 4 / 5 → 9 / 4 / 3 → 8 / 4 / 2 | 750 → 803 → 828 | `tools/__init__`、`tools/manager`、`tools/registry`、`runtime/tool_executor` |
| 3 Agent Tool 与 Context | 0 / 0 / 0 → 2 / 2 / 2 → 3 / 3 / 2 | 741 → 872 → 859 | `runtime/agent_tool`、`runtime/sdk_context` |
| 4 模型与上下文压缩 | 10 / 3 / 5 → 8 / 3 / 3 → 8 / 3 / 3 | 1644 → 1665 → 1418 | `llm/generation`、`llm/context`、`models/sdk`、`runtime/compaction`、`runtime/sdk_runtime`、`runtime/sdk_context` |
| 5 预算准入、统计与结算 | 7 / 4 / 2 → 7 / 4 / 2 → 7 / 4 / 2 | 1417 → 1453 → 1250 | `budget`、`runtime/sdk_runtime`、`runtime/tool_executor` |
| 6 并行和异常清算 | 4 / 2 / 2 → 5 / 3 / 3 → 5 / 3 / 3 | 1627 → 1823 → 1799 | `runtime/agent_tool`、`runtime/sdk_context`、`runtime/tool_executor`、`workflow/execution` |
| 7 Operations 幂等与副作用 | 5 / 2 / 2 → 5 / 2 / 2 → 5 / 2 / 2 | 1451 → 1519 → 1499 | `workflow/execution`、`web/run_data`、`runtime/tool_executor`、`mcp/tool_wrapper` |
| 8 Brief、澄清与审批 | 9 / 3 / 3 → 10 / 4 / 3 → 9 / 3 / 2 | 2607 → 2615 → 2443 | `workflow/brief`、`workflow/intake`、`workflow/dbos_workflow`、`web/durable` |
| 9 证据、Review、补研和报告 | 7 / 3 / 2 → 14 / 6 / 6 → 13 / 6 / 5 | 677 → 1071 → 917 | `workflow/research`、`workflow/reporting`、`workflow/python_state`、`workflow/manager`、`state` |
| 10 MCP、Plugins、Skills 与 RAG | 6 / 4 / 2 → 6 / 4 / 2 → 6 / 4 / 2 | 1967 → 1967 → 1965 | `mcp/tools`、`mcp/tool_wrapper`、`tools/plugins`、`tools/rag_tool`、`rag/service`、`rag/retriever`、`rag/query_rewriter` |
| 11 DBOS 持久化与恢复 | 7 / 5 / 2 → 3 / 2 / 1 → 3 / 2 / 1 | 2643 → 3022 → 2914 | `workflow/dbos_workflow`、`workflow/dbos_config`、`workflow/transactions`、`workflow/manager`、`web/durable`、`web/run_data` |
| 12 事件发送与终态 | 7 / 3 / 3 → 7 / 3 / 3 → 6 / 3 / 2 | 2805 → 3181 → 3124 | `workflow/dbos_workflow`、`workflow/transactions`、`workflow/manager`、`web/observations`、`web/runs`、`web/durable` |

### 1. Manager 与专业 Agent 调度

- **第 00 轮** `run_workflow → research_workflow → role_workflow → public_signal_agent/internal_knowledge_agent → run_business_agent → SDKAgentRuntime.run → SDKContextHarness.run → DBOSRunner.run → Runner.run`。`start_workflow_async / wait_first_async / handle.get_result` 分派和汇合，Risk 与 Strategy 走顺序模型调用。 [workflow/dbos_workflow.research_workflow](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/workflow/dbos_workflow.py#L322) · [runtime/business_agent.run_business_agent](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/runtime/business_agent.py#L325) · [runtime/sdk_runtime.SDKAgentRuntime](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/runtime/sdk_runtime.py#L145)
- **第 01 轮** `run_manager → _ManagerResearch.run → SDKContextHarness.run → DBOSRunner → SDK 工具批次 → _invoke_managed → ToolExecutor.invoke → _step → _perform → specialist_tool.invoke → as_tool 原生回调 → Runner.run`。生产仍由旧子 Workflow 汇合。 [workflow/manager.run_manager](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/workflow/manager.py#L362) · [runtime/agent_tool.specialist_tool](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/runtime/agent_tool.py#L33) · [runtime/tool_executor._step](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/runtime/tool_executor.py#L218)
- **第 02 轮** `run_workflow → prepare_research → run_manager → _ManagerResearch.run`，后续经同一 SDK 回调链，`ToolManager.bind` 统一绑定，执行器实例决定 Manager Step。Manager 下一轮只消费已提交结果，根处理失败和终稿。 [workflow/dbos_workflow.run_workflow](../../src/open_deep_research/workflow/dbos_workflow.py#L440) · [workflow/manager.run_manager](../../src/open_deep_research/workflow/manager.py#L411) · [runtime/tool_executor.invoke](../../src/open_deep_research/runtime/tool_executor.py#L153)

计量从研究调度入口到首个专业 Runner，业务根承接旧审批后只保留一条链。SDK 接手并行、顺序迭代和结束判断。保留 Manager Tool 的 DBOS 壳、调用时许可和 Context 注入。可继续评估 `_ManagerResearch._tools` 中生产者与分析角色的静态描述整理。

### 2. 工具注册、发现、装配与执行

- **第 00 轮** `business_tool → declare → function_tool → register_tool` 声明。`run_business_agent → _business_agent_tools → ToolManager.discover → get_all_tools/load_plugin_tools → por.role_tools` 保存目录。`ToolManager.bind → ToolExecutor.bind → invoke → _step → _perform → execute` 持久化单工具。 [runtime/business_agent._business_agent_tools](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/runtime/business_agent.py#L153) · [tools/manager.discover](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/tools/manager.py#L59) · [runtime/tool_executor.invoke](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/runtime/tool_executor.py#L180)
- **第 01 轮** `discover_role_tools → _business_agent_tools → ToolManager.discover`。`bind → _invoke_managed → ToolExecutor.invoke → _perform → execute` 走子 Runner 路径，遗留独立子 Step 服务旧入口。 [runtime/business_agent.discover_role_tools](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/runtime/business_agent.py#L325) · [tools/manager._invoke_managed](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/tools/manager.py#L49) · [runtime/tool_executor._perform](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/runtime/tool_executor.py#L266)
- **第 02 轮** `_ManagerResearch._tools → discover_role_tools → ToolManager.discover`，`por.manager_catalog` 保存可比声明，`validate_catalog` 在恢复时核对。`ToolManager.bind → _invoke_managed → ToolExecutor.invoke → _perform → _authorize/_admit → SDK 验参 → execute`。 [runtime/business_agent.discover_role_tools](../../src/open_deep_research/runtime/business_agent.py#L130) · [tools/manager.bind](../../src/open_deep_research/tools/manager.py#L117) · [runtime/tool_executor._authorize](../../src/open_deep_research/runtime/tool_executor.py#L318)

计量覆盖对发现到实际业务调用的自研主段。发现时筛选模型可见域，执行时重新核对实际权限。SDK 承担 Schema 与默认值。应用仍需调用时绑定和 effect，旧重复绑定及 Apify 历史分类兼容已经删除。

### 3. Agent Tool 包装与 Context

- **第 00 轮** `role_workflow → run_business_agent → SDKAgentRuntime.run → SDKContextHarness.run → DBOSRunner`。每个角色由独立 Workflow 隔离。 [workflow/dbos_workflow.role_workflow](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/workflow/dbos_workflow.py#L202) · [runtime/sdk_runtime.SDKAgentRuntime](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/runtime/sdk_runtime.py#L145)
- **第 01 轮** `_ManagerResearch._tools → specialist_tool → Agent.as_tool`。调用时 `specialist_tool.invoke → assignment → dataclasses.replace(ToolContext.context) → Harness.invocation → 原生 as_tool 回调`，退出恢复父对象。 [workflow/manager._tools](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/workflow/manager.py#L243) · [runtime/agent_tool.specialist_tool](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/runtime/agent_tool.py#L33) · [runtime/sdk_context.invocation](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/runtime/sdk_context.py#L820)
- **第 02 轮** 延续同一回调，子 stage 经 `StageContext.for_tool` 关联原生尝试和事件。`AgentContext.tool_executor` 通过该调用的 Harness 取得，减少重复引用。每次子调用拥有自己的观察结果、摘要、Future 和作用域，账本共享。 [runtime/agent_tool.specialist_tool](../../src/open_deep_research/runtime/agent_tool.py#L46) · [workflow/execution.StageContext](../../src/open_deep_research/workflow/execution.py#L217) · [runtime/sdk_context.SDKContextHarness](../../src/open_deep_research/runtime/sdk_context.py#L240)

计量只数嵌套工具的应用包装段。调用级注入和 `finally` 恢复仍有必要，同一角色可被并行调用。SDK Usage 随原生 wrapper 共享，跨重执行用量读业务账本。这里的额外一层用于准确关联角色和尝试，未引入独立执行作用域系统。

### 4. 模型调用与上下文压缩

- **第 00 轮** `SDKAgentRuntime.run → SDKContextHarness.run → DBOSRunner._model_call_step → MeteredModel.get_response → metered_model_response → SDK provider`。输入 `durable_filter_model_input → filter_model_input → _compact_history → summarize_history → generate_text → _generate`，退出还压缩角色报告。 [runtime/sdk_runtime.get_response](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/runtime/sdk_runtime.py#L72) · [runtime/sdk_context.durable_filter_model_input](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/runtime/sdk_context.py#L183) · [llm/generation._generate](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/llm/generation.py#L160)
- **第 01 轮** Manager 保留模型和上下文 checkpoint。专业调用走 `Runner → MeteredModel → metered_model_response` 和普通过滤器，直接取 SDK 终稿。旧报告压缩仍被生产调用。 [runtime/agent_tool.specialist_tool](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/runtime/agent_tool.py#L33) · [runtime/sdk_context.filter_model_input](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/runtime/sdk_context.py#L363) · [runtime/sdk_runtime.get_response](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/runtime/sdk_runtime.py#L72)
- **第 02 轮** 只保留第 01 轮 Manager 路径。原始模型输入输出 由 SDK 持有，Harness 按成对原生输出压缩。Plan、Review 和报告共用 `generate_structured/generate_text → _generate → metered_model_response`，在已有 durable 边界内发生。 [runtime/sdk_context._compact_history](../../src/open_deep_research/runtime/sdk_context.py#L565) · [runtime/sdk_runtime.get_response](../../src/open_deep_research/runtime/sdk_runtime.py#L34) · [llm/generation.metered_model_response](../../src/open_deep_research/llm/generation.py#L75)

计量对比一次子角色滚动压缩。删除报告消息转录、再次压缩模型及其配置。上下文溢出、模型截断和预算拒绝都有显式失败路径。SDK 模型超时观察和业务回执封装保留，因为 DBOSRunner 的外层模型 Step 默认不抢占。

### 5. 预算准入、统计与结算

- **第 00 轮** `MeteredModel.get_response → metered_model_response → begin_model_call → owned_io → finish_owned → start_model_attempt → require_live_effect`，供应商响应后经 `end_model_call → commit_receipt → finish_model_attempt` 结算。`ToolExecutor._admit → admit_tool_call → finish_tool_call` 统计工具。 [budget.start_model_attempt](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/budget.py#L159) · [runtime/tool_executor._admit](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/runtime/tool_executor.py#L343)
- **第 01 轮** 相同物理准入，子调用共享 `_RunBudget`。Manager 报告前经 `por.manager_usage → _physical_usage → model_bill/tool_ledger → compose_run_usage` 冻结真实用量。 [runtime/sdk_runtime._RunBudget](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/runtime/sdk_runtime.py#L123) · [workflow/manager._physical_usage](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/workflow/manager.py#L356)
- **第 02 轮** 共享 `RunBudget` 只承担准入投影与已提交增量重建。工具 `ledger_id` 用实际子尝试标识，物理预算结算仍从同一 Run 账本。报告保留额度和事务内请求行锁继续生效。 [runtime/sdk_runtime.RunBudget](../../src/open_deep_research/runtime/sdk_runtime.py#L88) · [workflow/manager._physical_usage](../../src/open_deep_research/workflow/manager.py#L405) · [budget.compose_run_usage](../../src/open_deep_research/budget.py#L143)

计量对比一次模型准入，深度持平。Manager 局部统计增加是为了补齐 SDK Usage 在 Step 重放时缺失的子调用。物理账单保护重复扣费与重新执行，两份不同职责的数据均有消费者。已删除旧角色预算输出和汇合。模型软配额拒绝会终止本次研究并交付 `budget_exhausted`，工具配额拒绝仍允许模型按门禁调整。

### 6. 并行执行与异常清算

- **第 00 轮** SDK FunctionTool 批次并行，`SDKContextHarness.run → _settle_owned → settle → ToolExecutor.drain` 排空一个角色，研究 Workflow 另收集或取消兄弟角色。 [runtime/sdk_context._settle_owned](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/runtime/sdk_context.py#L726) · [workflow/dbos_workflow.research_workflow](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/workflow/dbos_workflow.py#L322)
- **第 01 轮** 子 `specialist_tool.invoke → Harness.invocation → _settle_owned → settle → ToolExecutor.drain`，父等整个管理工具的 Future。 [runtime/agent_tool.specialist_tool](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/runtime/agent_tool.py#L33) · [runtime/sdk_context.invocation](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/runtime/sdk_context.py#L820)
- **第 02 轮** 同一父子清算链，移除旧 Workflow fan-out/join 及 `gather_owned`。`settle` 标记实际仍在途，避免重复排空。根退出后通知 Finalizer，由其确认所属 Executor 和账本。 [runtime/sdk_context._settle_owned](../../src/open_deep_research/runtime/sdk_context.py#L749) · [runtime/sdk_context.settle](../../src/open_deep_research/runtime/sdk_context.py#L695) · [workflow/dbos_workflow.finalize_workflow](../../src/open_deep_research/workflow/dbos_workflow.py#L776)

计量对比单个专业调用的退出清算。普通业务工具错误可反馈模型，执行控制异常需要穿过 SDK cause。`last_settlement` 只保留本地诊断和防重清算。取消时有界等待对外部回执的所有权。使用 SDK 批次默认收尾无法覆盖响应协程和外部工作仍在途的已观测窗口。

### 7. Operations 幂等与副作用保护

- **第 00 轮** `ToolExecutor.execute → operation_id → owned_io → finish_owned → start_operation → require_live_effect`，身份含角色 Workflow 及 SDK call ID。Apify 回执经 `remember_apify_run → commit_receipt → record_apify_run`。 [runtime/tool_executor.operation_id](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/runtime/tool_executor.py#L396) · [workflow/execution.start_operation](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/workflow/execution.py#L358)
- **第 01 轮** 管理工具采用根、Step、工具及参数的身份；`confirm_operations → pending_agent_operations` 检查未决效果，MCP 根据 Actor Run ID 查原调用。工具尝试另有账本 ID。 [runtime/tool_executor.confirm_operations](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/runtime/tool_executor.py#L415) · [workflow/execution.pending_agent_operations](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/workflow/execution.py#L440) · [mcp/tool_wrapper._mcp_tool_invoker](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/mcp/tool_wrapper.py#L124)
- **第 02 轮** 稳定身份增加同工具同参数的出现序号，移除旧角色身份分支。`confirm_operations` 在重入前也核对已返回的旧效果，退出前确认已核对完；未匹配的保护调用拦截。`persisted_control_error` 保存原控制类型及 `unknown_outcome`。 [runtime/tool_executor.operation_id](../../src/open_deep_research/runtime/tool_executor.py#L374) · [runtime/tool_executor.confirm_operations](../../src/open_deep_research/runtime/tool_executor.py#L397) · [workflow/execution.persisted_control_error](../../src/open_deep_research/workflow/execution.py#L130)

计量对比保护准入主段。正常分开的相同参数调用得到不同身份，同一 SDK 回调重入仍复用同一 Future。曾启动而无证明、当前仍未确认或已返回且无法再查询都会停止。重叠的不确定相同保护请求需先核对。顺序语义不明而缺少供应商标识时，保守拒绝比推测结果安全。未增加响应缓存。

### 8. 图片、Brief、澄清及审批

- **第 00 轮** `run_workflow → planning_workflow → uploaded_query_message/enrich_query_images → plan_research → _brief_response → generate_structured → _generate`。审批和澄清在根 `receive_interaction → DBOS.recv_async → clock`，AI 修改通过规划子 Workflow。 [workflow/dbos_workflow.planning_workflow](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/workflow/dbos_workflow.py#L226) · [workflow/dbos_workflow.receive_interaction](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/workflow/dbos_workflow.py#L445) · [workflow/intake.plan_research](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/workflow/intake.py#L314)
- **第 01 轮** `run_manager → prepare_research(require_approval=True)` 复用旧 Plan、版本命令和两段队列，锁定 Event 后开始研究。 [workflow/manager.run_manager](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/workflow/manager.py#L362) · [workflow/dbos_workflow.prepare_research](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/workflow/dbos_workflow.py#L492)
- **第 02 轮** `run_workflow → prepare_research → enrich_query_images/plan_research/revise_brief` 在根执行。版本、owner、截止以及三次成功修改的上限由代码持有，`recv_async` 保留为原生等待。AI 修改的 provider Step 仅在实际请求时应用原审批期限。 [workflow/dbos_workflow.prepare_research](../../src/open_deep_research/workflow/dbos_workflow.py#L279) · [workflow/intake.revise_brief](../../src/open_deep_research/workflow/intake.py#L397) · [workflow/dbos_workflow.receive_interaction](../../src/open_deep_research/workflow/dbos_workflow.py#L256)

计量至 Plan provider 请求前。删除子 Workflow、等待修改子任务的 Step 和可关闭审批的设置。原生消息键仍保留同版本的修改去重。失败与过期可终止研究而不产生角色调用。

### 9. 证据收集、Review、补研与报告

- **第 00 轮** `research_workflow → role_workflow → read_research_result/assemble_research_results → review_round → research_review → followup_assignments → _build_followup_send_payload`。分析走 `_generate_analysis`，报告走 `generate_final_report → generate_text → publish_stage`。 [workflow/dbos_workflow.research_workflow](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/workflow/dbos_workflow.py#L322) · [workflow/research.followup_assignments](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/workflow/research.py#L177) · [workflow/reporting.generate_final_report](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/workflow/reporting.py#L29)
- **第 01 轮** `specialist_tool.invoke → ResearchRoleResult → _ManagerResearch.instructions/_accept → apply_patch`。`review_evidence → research_review → generate_structured`；Manager 动态安排风险、策略与补研。 [workflow/manager._accept](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/workflow/manager.py#L159) · [workflow/manager.review_evidence](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/workflow/manager.py#L146) · [workflow/reporting.generate_final_report](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/workflow/reporting.py#L45)
- **第 02 轮** `instructions/_accept` 从当前批次记录投影，`effective_followup_tasks` 过滤已完成、禁用和超出轮次的任务。未取证的任务在 Review 保留缺口，Analysis 决策读取已接受的报告和 Review。根 `generate_final_report → _validate_report → publish_stage`。 [workflow/manager._accept](../../src/open_deep_research/workflow/manager.py#L172) · [workflow/research.effective_followup_tasks](../../src/open_deep_research/workflow/research.py#L33) · [workflow/reporting._validate_report](../../src/open_deep_research/workflow/reporting.py#L32)

计量从研究段到 Review 模型边界，增加来自自主调度和从粗粒度结果重建 State。固定 packets、角色分支汇合和重复包装已删除。保留跨并行批次的依赖校验、证据完成与轮次门禁。结构校验及附加缺口可验证，报告正文的事实和引文仍需真实样本验收。

### 10. MCP、Plugins、Skills 与 RAG

- **第 00 轮** `ToolManager.discover → get_all_tools → load_mcp_tools → _load_server_tools → MCPServerSpec.create/list_tools → build_mcp_tool`；插件经 `load_plugin_tools → load_role_plugins → build_load_skill_tool`。业务 RAG 经 `ToolExecutor.execute → rag_search_tool → _rag_search → search_rag_context → RAGPipeline.query → HybridChunkRetriever.retrieve`。 [tools/manager.discover](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/tools/manager.py#L59) · [mcp/tool_wrapper.build_mcp_tool](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/mcp/tool_wrapper.py#L76)
- **第 01 轮** 同一受信目录和传输，MCP wrapper 从调用级 `AgentContext` 取 Executor；本地 RAG 和重写复用既有入口。 [runtime/business_agent.discover_role_tools](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/runtime/business_agent.py#L325) · [mcp/tool_wrapper._mcp_tool_invoker](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/mcp/tool_wrapper.py#L124)
- **第 02 轮** `por.manager_catalog → ToolManager.discover → ToolManager.bind` 一套装配。MCP `_mcp_tool_invoker → jsonschema.validate → ToolExecutor.execute → _call_mcp_tool → SDK MCP transport`，Skills 与 RAG 保留上述职责。空检索信号留给 Manager 的完成判断。 [mcp/tool_wrapper._mcp_tool_invoker](../../src/open_deep_research/mcp/tool_wrapper.py#L123) · [tools/manager.discover](../../src/open_deep_research/tools/manager.py#L70) · [本地 RAG 工具](../../src/open_deep_research/tools/rag_tool.py#L44)

计量对比 RAG 入口到检索器。索引、排序、查询改写与输入输出协议未改。此轮受控测试验证绑定、权限、证据门禁和 MCP 行为。Agent 调度的实测查询质量、频率和延迟不在 Pipeline/Tool 数据集的覆盖范围。

### 11. DBOS 持久化与恢复

- **第 00 轮** `RunClient.create → enqueue_in_transaction → run_workflow → planning_workflow/research_workflow → role_workflow → SDKAgentRuntime.run → DBOSRunner`。`RunClient.retry → _retry_plan → retry_targets → failure_target → finalize_workflow → apply_retry → retry_execution` 子到父 rewind。 [web/durable.create](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/web/durable.py#L332) · [workflow/dbos_workflow.retry_targets](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/workflow/dbos_workflow.py#L873) · [workflow/dbos_workflow.retry_execution](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/workflow/dbos_workflow.py#L931)
- **第 01 轮** 验收 `run_manager → _ManagerResearch.run → SDKContextHarness.run → DBOSRunner`。`_model_call_step` 持久化 Manager，`por.manager_tool` 持久化整体；正式 retry 仍读取旧树。 [workflow/manager.run_manager](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/workflow/manager.py#L362) · [runtime/tool_executor._step](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/runtime/tool_executor.py#L218) · [workflow/dbos_workflow.retry_targets](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/workflow/dbos_workflow.py#L884)
- **第 02 轮** `run_workflow → run_manager → _ManagerResearch.run → SDKContextHarness.run → DBOSRunner`。`RunClient.retry → _retry_plan → failure_target → finalize_workflow → apply_retry → retry_execution → DBOSClient.rewind_workflow` 单目标、同 ID，校验版本和原完成时间。 [workflow/dbos_workflow.failure_target](../../src/open_deep_research/workflow/dbos_workflow.py#L617) · [workflow/dbos_workflow.retry_execution](../../src/open_deep_research/workflow/dbos_workflow.py#L709) · [workflow/dbos_workflow.finalize_workflow](../../src/open_deep_research/workflow/dbos_workflow.py#L776)

计量从研究段到原生 Runner 之前。原生自动恢复重放已提交 Step，包括已提交的并行兄弟。用户授权 rewind 删除失败切点起的全部后缀，安全切点前的结果重放，受保护的后缀操作按回执资格限制。失败授权代次、原生 Step、合成结果各自有唯一归属。

### 12. 事件发送与终态处理

- **第 00 轮** `observe_stage/publish_stage → commit_stage → run_transaction → _commit_stage → stage_event → publish_event → events_workflow → write_stream/set_event`。`finalize_workflow → wait_for_terminal → completion_facts` 等根和子 Workflow。SSE `event_stream → RunClient.read_events/stream_finished`。 [workflow/dbos_workflow.events_workflow](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/workflow/dbos_workflow.py#L677) · [workflow/dbos_workflow.completion_facts](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/workflow/dbos_workflow.py#L756) · [web/runs.event_stream](https://github.com/kkaaakk/public_opinion_research/blob/953d33579961340b6c9aca08db2b020244d8eb36/src/open_deep_research/web/runs.py#L370)
- **第 01 轮** Manager 的 SDK Hooks 经 `_observe → StageContext.observe → publish_event`，子尝试区分相同内层 call ID。验收接报告发布，正式终态仍读旧业务树。 [runtime/sdk_context._observe](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/runtime/sdk_context.py#L301) · [workflow/manager.run_manager](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/workflow/manager.py#L362) · [workflow/dbos_workflow.finalize_workflow](https://github.com/kkaaakk/public_opinion_research/blob/a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9/src/open_deep_research/workflow/dbos_workflow.py#L1023)
- **第 02 轮** 同一 SDK Hooks 和 relay。`_accept → publish_manager_result → stage_event` 仅发布已提交的业务结果，重放时以相同身份去重。`RunClient.cancel` 原子写意图和通知，`finalize_workflow → completion_facts / DBOS.cancel_workflow → terminal_frames → events_workflow`。GET 从 native Event 和已交付 Stream 位置查角色报告。 [workflow/transactions.publish_manager_result](../../src/open_deep_research/workflow/transactions.py#L136) · [workflow/dbos_workflow.events_workflow](../../src/open_deep_research/workflow/dbos_workflow.py#L485) · [web/runs.event_stream](../../src/open_deep_research/web/runs.py#L370)

计量比较主阶段发布链。新加退出确认是为了覆盖原生 CANCELLED 早于本地清算的窗口；包内任务在截止仍未确认时交付未决。根角色报告按已提交 artifact 出现在 Stream，SDK 观察可实时到达。最终保留一条消息和 Stream 基础设施。

## 三版本去重总量

Python 有效行按 `tokenize` 的实际语法 token 覆盖的非空物理行统计。排除注释、布局 token 和 AST 确认的 docstring，保留 Prompt、SQL 及 fixture 字符串的非空行。基线按对应 Git 树读文件，最终按本次提交路径。测试含 `tests/` 内 Python 用例及支持代码。Web 的 TS、TSX、CSS 单列非空物理行，包含生成的类型文件。模块数按相应后缀文件去重，Workflow 数按生产源码的 `@DBOS.workflow` 声明。物理增删用 `git diff --numstat --no-renames`，与有效行差额的口径不同。

| 范围 | 第 00 轮 | 第 01 轮 | 第 02 轮 | 本轮净变更 | 相对第 00 轮 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 全部生产 Python 有效行 | 19,685 | 20,306 | 19,498 | −808 | −187 |
| 全部生产 Python 模块 | 90 | 92 | 92 | 0 | +2 |
| 全部测试与支持 Python 有效行 | 27,721 | 28,371 | 23,761 | −4,610 | −3,960 |
| 全部测试与支持 Python 模块 | 95 | 96 | 93 | −3 | −2 |
| pytest 模块有效行 | 23,082 | 23,732 | 19,683 | −4,049 | −3,399 |
| pytest 模块 | 74 | 75 | 73 | −2 | −1 |
| Web TS/TSX/CSS 非空行 | 7,315 | 7,315 | 7,320 | +5 | +5 |
| Web TS/TSX/CSS 文件 | 32 | 32 | 32 | 0 | 0 |
| 生产 Workflow 类型 | 7 | 7 | 3 | −4 | −4 |

本轮生产 Python 物理变更 `+743 / −1,788`，测试与支持 `+1,001 / −6,318`，Web `+7 / −2`。相对第 00 轮分别为 `+1,508 / −1,861`、`+1,706 / −6,298`、`+7 / −2`。

第 01 轮列出的约 444 行旧编排定义均移除，包括 `role_workflow`、`review_round`、`research_workflow`、`SDKAgentRuntime` 和 `_compress_research`。同时删除 `planning_workflow`、`por.cancel`、`wait_for_revision`、`retry_targets`、固定补研包、角色结果汇合、`InspectionTranscript` 和每个子工具的恢复壳。`workflow/dbos_workflow`、`runtime/business_agent`、`runtime/sdk_runtime`、`workflow/research` 保留仍在生产使用的职责。

配置删除 `allow_plan_feedback`、`compression_model`、`compression_model_max_tokens` 及 `RUN_SDK_SESSION_PATH`。部署时从运营自有 YAML 删除退役字段。历史审批标记只用于读取已接纳的旧 Run。测试移除固定编排参考实现、旧 SDK Runtime 端到端脚手架、单子工具 Step 和子 Workflow 进程恢复矩阵。需要验证的预算、协议及历史约束改接现行入口或保持已有用例。CI 定义保留。

### 第 01 轮五项增量复核

| 功能 | 本轮收敛及仍保留的成本 |
| --- | --- |
| Agent Tool 与 Context | 删除旧装配和独立 transcript。新增尝试身份使并行与恢复后的事件可区分。调用级 Context 和回调恢复仍必要。 |
| 预算 | 移除角色汇账，计量主体落到共享预算与物理账单。报告前保留一次实际用量冻结。 |
| 并行与清算 | 删除固定 fan-out/join、旧工具 Step 和重复收尾。父子各有在途粒度，重用同一 Harness 和 Executor。 |
| Operations | 删除并行架构身份分支，保留尝试和效果两种标识。同参数序号与历史回执核对覆盖粗检查点的重入风险。 |
| 证据与报告 | 删除旧 packets 和角色重建路径。State 投影、业务前置条件和缺口保留仍是自主派工的最小应用职责。 |

## 验证及已知限制

- 使用锁定的 Agents SDK 0.24.0、DBOS 3.3.0、DBOSRunner 0.3.0。312 项定向离线 pytest 通过。生产入口、根 Workflow、事件/账本和清算最终复验 44 项通过，两批有重叠。用真实 SQLite journal 跑生产三种 Workflow，业务账本、模型和供应商回执使用受控替身。 [SQLite 用例](../../tests/test_manager_agent.py)
- 覆盖审批前不取证、版本与 owner 拦截、澄清、AI 修改、人工编辑、并行 Context、空证据和轮次门禁。取消时终态等待在途工具清算。已提交 Step 的重放保持模型/工具账本和报告。失败后 Manager Tool 重执行由 Finalizer 在原 Run 上授权，测试从 SQLite 观察到旧 Actor 回执仅查回、实际重入计费、新代次 SSE 继续追加。
- Ruff E/F/I、编译、32 项生产边界导入、全仓 pytest 静态收集、补丁空白检查和 Web TypeScript/ESLint 通过。Python 测试有依赖警告，Windows 终端在退出时曾输出 pyreadline3 析构告警，pytest 成功退出码为 0。
- GitHub 首轮离线 CI 暴露了取消与 DBOS 所有权撤销的竞态，以及迁移后预算夹具的字段边界。根现在在本地排空后通知 Finalizer，最终确认基于原生记录的 Executor。预算用例继续核对已计入的模型次数与输入 tokens。本地定向复验 46 项通过。
- 本地未执行全量 pytest、PostgreSQL 集成、跨 Executor 进程故障注入矩阵、真实模型、Tavily、Apify、社媒或 RAG 全量质量评测。固定旧进程身份、供应商回执、生产队列容量和真实业务质量留待后续验收。 [验收命令](../architecture/dbos-deployment.md#人工验收)
- 旧版本的应用、Executor、Event/Stream 与已完成输出需要按历史窗口保留。切换前排空并核对旧 journal，新版本的历史投影不会触发旧执行。保守切点拒绝一些含后缀保护调用的人工 rewind，账本核对或从新请求开展研究仍依照部署流程。 [切换与故障恢复](../architecture/dbos-deployment.md#应用版本切换)


## 第 03 轮 · Manager 接管报告与审核

本轮基于 Draft PR #77 的 `4a6514f69c0e977d6f92a3ca4419bfcb500d322a`。主分支核对点为 `a51ff58abf5eac6eb8d0cea47cd13b1b732aefd9`。沿用 `codex/manager-agent-finalization`。前文记录第 02 轮用于对照的执行路径。

研究阶段由 Manager 和三个专业 Agent 组成。Manager 的 SDK Tool 参数承载任务、最终 Review 和修改意见。Report Agent 在既有 `por.manager_tool` Step 内读取已接受的研究，并保存候选全文及其版本关联。Manager 的原生模型 Step 保存最终结构化输出所用的响应。SDK 重放时再次解析 `ManagerResult`，并与重新接受的候选、Review 和证据版本核对。根负责发出已审核报告及预算摘要。 [执行链和工具契约](../architecture/agent-loop.md)

`state.py` 改为五字段 `RunState` 和角色专用产物。删除了 `workflow/python_state.py`、`workflow/state_utils.py`、`workflow/research.py`，以及固定补研轮次、独立 Review、风险与策略 Agent 和根层的独立报告推理。旧 journal 使用原版运行。两代 Manager journal 的历史仍由原生根 Event 和 relay 索引读取。 [版本切换](../architecture/dbos-deployment.md#应用版本切换)

协调调用沿用 `coordination=True`。实际预算仍在请求行锁内检查并入账，工具准入即消耗额度。取证留下后续 Manager 派工、报告生成和审核的模型调用及 Token 余量。Report Agent 留出审核额度。SDK 调用的输出上限受账本余额约束，输入准入使用应用的 Token 估算，账本按供应商实际用量结算。子 Harness 的清算和受保护回执查回沿用原路径。

锁定版 SDK 的 `Agent.as_tool(parameters=...)` 直接声明结构化输入。HTTP 替身用生产 Chat 适配器检验 DeepSeek JSON 模式、嵌套 Review 参数、工具回复和 reasoning 回传。兼容在请求层处理，SDK Runner 根据原生 `output_type` 解析业务结构。真实 DeepSeek 服务、实际检索和研究质量由人工验收。 [DeepSeek JSON 模式](https://api-docs.deepseek.com/guides/json_mode/) · [DeepSeek 工具调用](https://api-docs.deepseek.com/guides/tool_calls/)

RAG 的 dataset-v1 冻结摘要为 `b0017ecb387d3ba9ef918e1f05096e9211fde3d7352211467aeeab86b910f82d`。`test/tool` 的评测指纹前后均为 `3ec90d0e158adee4f5a99b890ef8f89dd1f1fd9f33e3cc5d7cf5e70a4da03fef`。本地记录目录没有匹配的正式结果，本轮未启动真实评测。该指纹检查覆盖直接 RAG 工具的内容与配置。Manager 的任务规划和证据判断由独立业务验收覆盖。

### 代码量和分支统计

有效 Python 行沿用前文的 `tokenize` 口径。分支点由 AST 统计条件、循环、异常分支、match 分支、逻辑短路和推导式。Manager 主链包括 State、预算、根 Workflow、交易、规划、Manager、报告及相关 SDK Harness 和工具执行模块。测试统计 `tests/` 下的 Python，Web 统计 `frontend/src/` 的 TS、TSX、CSS。文档统计 `docs/`、README 和 AGENTS 的非空 Markdown 行。

| 范围 | 基线 | 本轮 | 变化 |
| --- | ---: | ---: | ---: |
| 后端生产 Python 有效行 | 19,498 | 18,854 | −644 |
| 后端生产 Python 分支点 | 3,238 | 3,153 | −85 |
| Manager 主链 Python 有效行 | 4,471 | 3,986 | −485 |
| Manager 主链 Python 分支点 | 840 | 748 | −92 |
| Web 源码非空行 | 7,320 | 7,325 | +5 |
| 测试 Python 有效行 | 23,761 | 23,660 | −101 |
| 业务配置 YAML 非空行 | 203 | 194 | −9 |
| 文档 Markdown 非空行 | 9,860 | 9,902 | +42 |

### 离线验证

完整离线套件运行如下。使用 `PYTHON_DOTENV_DISABLED=1`、`OPENAI_AGENTS_DISABLE_TRACING=1` 和 socket guard。SQLite 测试使用真实 DBOS journal、DBOSRunner、Runner 与 SSE relay，PG 账本、模型和供应商通过受控替身。

~~~powershell
uv sync --extra dev --locked --python 3.11
.venv/Scripts/python.exe -m pytest --disable-socket --allow-unix-socket --allow-hosts=127.0.0.1,::1 -q --tb=short --disable-warnings -r fs
.venv/Scripts/python.exe -m ruff check --select E,F,I --ignore E501 src/open_deep_research tests/conftest.py (Get-ChildItem tests/test_*.py | ForEach-Object { $_.FullName })
.venv/Scripts/python.exe -m compileall -q src/open_deep_research tests
.venv/Scripts/python.exe scripts/export_web_openapi.py
npm --prefix frontend run api:types
npm --prefix frontend run typecheck
npm --prefix frontend run lint
npm --prefix frontend run build
git diff --check
~~~

完整离线回归 916 通过、0 失败。Windows 跳过 2 项 POSIX 信号用例，166 项集成用例仅收集。拒绝交付和预算的定向复验 9 项通过，SDK 适配、压缩、历史投影和持久准入的定向复验 27 项通过。两次定向复验均包含在全量结果中。锁定环境、Ruff、编译、OpenAPI 导出、前端类型生成、TypeScript、ESLint、Vite 构建及差异空白检查通过。Plan / Report 合成 fixture 各两次通过。Windows 的进程终止用例在解除本机进程权限限制后通过。

验收参见部署文档。真实 DeepSeek、Tavily、Apify 和本地企业检索的整链验收，以及真实 PostgreSQL 合同和本机 Langfuse 连通性仍需独立执行。 [人工验收](../architecture/dbos-deployment.md#人工验收)
