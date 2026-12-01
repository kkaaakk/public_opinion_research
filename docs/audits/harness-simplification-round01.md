# POR 架构简化第 01 轮 · 执行恢复与工具调用

## 基线与决策

基线是 GitHub 和本地同步后的 `main`，提交为 `d18a869456282d643f0af3d5b6dc758b65f96ec3`。开发分支为 `codex/simplify-execution-recovery`。在当前仓库开发。清理了 31 个本地旧分支和 32 个远程旧分支。删除前核对分支端点已进入 `main`，远程删除绑定所核对的 SHA。占用中的工作树、含独有提交的分支和备份引用保留。 [改造基线](https://github.com/kkaaakk/public_opinion_research/tree/d18a869456282d643f0af3d5b6dc758b65f96ec3)

DBOS 负责根 Workflow、Manager 模型和 Manager Tool 的恢复。OpenAI Agents SDK 继续负责 Agent Loop、结构化参数与成果。专业 Agent 以整个 SDK Run 为执行恢复单元。未提交的专业 Step 会重新运行，允许重复查询、采集和产生外部费用。此前已准入的消耗继续参与预算判断。POR 的请求、重试授权、调用账本和记忆写入仍使用现有幂等键、原子事务或 Journal 引用。 [执行边界](../architecture/agent-loop.md)

## 代码规模

Python 有效行按 `tokenize` 的实际语法 token 覆盖的非空物理行统计，排除注释、布局 token 和 AST 识别的 docstring，保留 SQL、Prompt 及 fixture 字符串的非空行。前端沿用历史审计的口径，统计 `frontend/src` 中 TS、TSX、CSS 的非空物理行，包含生成的类型。项目行数为生产 Python 和前端两项之和。测试统计 `tests/` 内 Python，文档统计 `docs/`、README、AGENTS 和插件 Skill 的非空 Markdown 行。MCP manifest 的非空 JSON 行单列。物理增删使用 `git diff --numstat --no-renames`，单独报告。

| 范围 | 改造前 | 改造后 | 变化 | 物理新增 | 物理删除 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 项目生产代码 | 26,977 | 26,333 | -644 | 213 | 997 |
| 生产 Python | 19,652 | 19,008 | -644 | 213 | 997 |
| 前端源码 | 7,325 | 7,325 | 0 | 0 | 0 |
| 本轮变更的生产 Python 模块 | 9,532 | 8,888 | -644 | 213 | 997 |
| 测试 Python | 25,298 | 24,900 | -398 | 700 | 1,155 |
| 文档与插件 Skill | 10,354 | 10,428 | +74 | 175 | 73 |
| MCP manifest JSON | 44 | 41 | -3 | 0 | 3 |

### 涉及模块

| 生产 Python 模块 | 改造前 | 改造后 | 物理新增 | 物理删除 |
| --- | ---: | ---: | ---: | ---: |
| [budget.py](../../src/open_deep_research/budget.py) | 689 | 711 | 33 | 8 |
| [cli.py](../../src/open_deep_research/cli.py) | 461 | 461 | 1 | 2 |
| [mcp/tool_wrapper.py](../../src/open_deep_research/mcp/tool_wrapper.py) | 232 | 145 | 17 | 137 |
| [mcp/tools.py](../../src/open_deep_research/mcp/tools.py) | 366 | 321 | 3 | 66 |
| [observability/telemetry.py](../../src/open_deep_research/observability/telemetry.py) | 596 | 594 | 0 | 2 |
| [runtime/agent_tool.py](../../src/open_deep_research/runtime/agent_tool.py) | 240 | 237 | 2 | 5 |
| [runtime/business_agent.py](../../src/open_deep_research/runtime/business_agent.py) | 111 | 109 | 0 | 2 |
| [runtime/sdk_context.py](../../src/open_deep_research/runtime/sdk_context.py) | 937 | 925 | 3 | 17 |
| [runtime/sdk_runtime.py](../../src/open_deep_research/runtime/sdk_runtime.py) | 188 | 188 | 1 | 1 |
| [runtime/tool_executor.py](../../src/open_deep_research/runtime/tool_executor.py) | 552 | 379 | 51 | 255 |
| [search/tavily.py](../../src/open_deep_research/search/tavily.py) | 302 | 301 | 1 | 3 |
| [tools/__init__.py](../../src/open_deep_research/tools/__init__.py) | 83 | 68 | 10 | 41 |
| [tools/manager.py](../../src/open_deep_research/tools/manager.py) | 118 | 118 | 1 | 1 |
| [tools/memory.py](../../src/open_deep_research/tools/memory.py) | 315 | 310 | 0 | 5 |
| [tools/plugins.py](../../src/open_deep_research/tools/plugins.py) | 531 | 523 | 4 | 12 |
| [tools/rag_tool.py](../../src/open_deep_research/tools/rag_tool.py) | 63 | 62 | 1 | 3 |
| [tools/registry.py](../../src/open_deep_research/tools/registry.py) | 127 | 118 | 0 | 12 |
| [web/cli.py](../../src/open_deep_research/web/cli.py) | 106 | 106 | 1 | 1 |
| [web/durable.py](../../src/open_deep_research/web/durable.py) | 1,276 | 1,193 | 37 | 127 |
| [web/executor.py](../../src/open_deep_research/web/executor.py) | 145 | 128 | 2 | 20 |
| [web/observations.py](../../src/open_deep_research/web/observations.py) | 234 | 237 | 5 | 2 |
| [web/run_data.py](../../src/open_deep_research/web/run_data.py) | 337 | 332 | 4 | 9 |
| [workflow/dbos_config.py](../../src/open_deep_research/workflow/dbos_config.py) | 88 | 89 | 3 | 2 |
| [workflow/dbos_workflow.py](../../src/open_deep_research/workflow/dbos_workflow.py) | 693 | 690 | 2 | 5 |
| [workflow/domain_schema.py](../../src/open_deep_research/workflow/domain_schema.py) | 238 | 184 | 16 | 74 |
| [workflow/execution.py](../../src/open_deep_research/workflow/execution.py) | 415 | 270 | 13 | 183 |
| [workflow/transactions.py](../../src/open_deep_research/workflow/transactions.py) | 89 | 89 | 2 | 2 |
| [workflow/manager.py](../../src/open_deep_research/workflow/manager.py)（源码审计） | 419 | 419 | 0 | 0 |

## 调用链

深度按每段列出的调用节点计算。计入显示的 SDK、DBOS 入口，省略第三方内部调用、观测 Hooks 和线程调度。并列的分支在各自阶段发生。

| 场景 | 改造前 | 改造后 |
| --- | --- | --- |
| 普通本地工具 | `_invoke_managed → ToolExecutor.invoke → _perform → SDK FunctionTool.on_invoke_tool → business_tool.invoke → ToolExecutor.execute → 原函数`，7 层。 | `_invoke_managed → ToolExecutor.invoke → _perform → SDK FunctionTool.on_invoke_tool → 原函数`，5 层。`_perform` 处理权限、准入、结果格式和账本终态。 |
| MCP 执行 | `_invoke_managed → ToolExecutor.invoke → _perform → _mcp_tool_invoker.invoke → ToolExecutor.execute → _call_mcp_tool → MCPServer.call_tool`，7 层。Actor 启动或恢复查询经过额外的 `launch` 或 `lookup` 闭包，8 层。 | `_invoke_managed → ToolExecutor.invoke → _perform → build_mcp_tool.invoke → _call_mcp_tool → MCPServer.call_tool`，6 层。服务端 Schema 校验、每次调用独立 SDK 连接和结构化结果映射保留。 |
| Manager 派工 | `run_workflow → run_manager → _ManagerResearch.run → SDKContextHarness.run → DBOSRunner.run → _invoke_managed → ToolExecutor.invoke → _step → DBOS.run_step_async → invoke_step → _perform → specialist_tool.invoke → SDK as_tool 回调 → Runner.run`，14 层。子 Runner 启动前查询待处理 Operations。 | 14 层主链保留。`specialist_tool.invoke` 设立独立 Harness、ToolExecutor 和任务输入，加载已提交的 Session 后启动子 Runner。 |
| 专业 Agent 正常结束 | `specialist_tool.invoke → SDK as_tool 回调 → extract → _final_output / _artifact_receipt`，4 层。随后 `SDKContextHarness.invocation → _settle_owned → settle → ToolExecutor.drain`，4 层，并确认 Operations。 | 成果提取和有界清理各保留 4 层。`specialist_tool.invoke` 同步进度和保存 Session，返回 `SpecialistSettlement`。`_perform` 保存完整成果和模型摘要，`invoke_step` 将记录与预算增量交给 Journal。 |
| Agent Tool 恢复 | 已提交结果由 `_step` 从 Journal 恢复。未提交时 `invoke_step → _perform → specialist_tool.invoke → SDK as_tool 回调 → Runner.run`，5 层。另有 `specialist_tool.invoke → confirm_operations → owned_io → pending_agent_operations`，4 层，后续 Actor 调用可以按回执查旧运行。 | 已提交时 `_step → SDKContextHarness.restore_tool` 与 `_step → RunBudget.add` 分别恢复观察和预算视图。未提交的 5 层子 Runner 路径重新执行。每次专业尝试分配新工具账本命名空间，重复的 SDK call ID 也据实入账。 |
| Finalizer、失败重试 | `RunClient.retry → _retry_plan → check_retry_target → db.scalar`，4 层，查询外部操作后检查模型预算。`finalize_workflow → completion_facts → read → RunClient._outcome → external_effects`，5 层。 | `RunClient.retry → _retry_plan → check_retry_budget → require_physical_model_budget`，4 层。`finalize_workflow → apply_retry → retry_execution → rewind → DBOSClient.rewind_workflow`，5 层，保留原失败时间和 owner 分区校验。终态投影读取原生状态、Executor 退出及模型用量账本。 |

`por.run`、`por.events`、`por.finalize`、DBOSRunner 的 `_model_call_step`、`por.manager_tool`、`por.manager_catalog`、`por.agent_context` 和 `por.agent_session` 保留。审批、Clarification、重试幂等键和 SSE 由原入口处理。Tavily、RAG 和记忆工具使用相同的业务函数及结果契约。Apify 的运行状态和数据集查询仍可作为业务工具显式调用。 [工具绑定与执行](../architecture/tools.md)

## 删除项与残留核对

- 删除 `ToolExecutor.execute`、`tool_config`、`operation_id`、`confirm_operations` 和 `remember_apify_run`，以及 `agent_step`、`_occurrences`、`_effect_keys`、`_pending_operations`。工具结果观察删除 `operation_id` 与 `effect_status`。普通业务错误返回 SDK，执行权、预算、取消和数据库控制异常继续传播。
- 删除 `start_operation`、`finish_operation`、`pending_agent_operations`、`record_apify_run`、`unconfirmed`、旧 `ExecutionControlError.unknown_outcome` 及未用的 `execution_effect`。通用 `commit_receipt` 退役。模型账本在 `end_model_call` 内继续对同一写入做有界重试。`require_live_execution` 在请求行锁下校验 Run、取消意图、代次和原生 Executor，供模型和工具准入共用。
- 删除 `ToolEffect`、`ToolNotExecuted`、`tool_effect`，以及 `BusinessTool`、`MCPServerSpec`、插件 manifest 和 `por.manager_catalog` 的 `effect` 字段。删除 Apify 恢复分类、启动回执和查回闭包。MCP 参数校验合并到 `build_mcp_tool` 的原有调用回调。
- 删除 `external_effects`、`_unconfirmed_stage`、`RunClient.reconcile` 和 `--reconcile-run` 及其对账参数。重试检查保留模型预算和原生授权。取消继续等待既有在途清理信号，`interrupted` 仍可表示 Executor 退出未确认或模型用量结算未完成。
- `por_domain.operations` 和 `requests.reconciliation` 的剩余引用用于升级检查和删除。`por_archive_native_recovery.operations` 只为已归档 RunFacts 计算未结算阶段的历史用量下限。历史 `unknown_outcome` 仅从对外错误投影去除，历史终态读取已交付的 SSE。`por_dbos.operation_outputs` 属于 DBOS。前端的可选 `operation_id` 类型对应旧事件记录。
- 请求指纹、插件目录指纹、SDK call ID、物理账本 ID 以及模型用量收据仍有独立职责。分别用于请求幂等、目录版本校验、结果匹配和模型计费。

## 数据库升级

应用和 SDK Runtime 分别升级为 `por-manager-v4` 和 `sdk-manager-v4`。使用匹配旧发行版处理未完成 Journal，随后停止旧服务并备份同一时点的 `por_dbos` 和 `por_domain`。用 `--migration-check` 盘点原生 Workflow 后，通过新版本 `--initialize-only` 事务性删除 `por_domain.operations` 及其主键索引、约束与到 `tool_calls` 的外键，同时删除 `por_domain.requests.reconciliation`。已归档的 RunFacts 表继续只读。尚使用 RunFacts 活跃 schema 的部署先用旧发行版的 `--migrate-domain` 完成归档。回滚 v3 使用切换前备份及匹配发行版。 [完整部署顺序](../architecture/dbos-deployment.md#应用版本切换)

## 验证

### Ruff

锁定的 Python 3.11 根 `.venv` 下通过。执行 `ruff check --select E,F,I --ignore E501`，覆盖生产包、`tests/conftest.py`、全部 `tests/test_*.py` 和此次变更的测试支持文件。

### Python 编译

`.venv/Scripts/python.exe -m compileall -q src/open_deep_research tests` 通过。

### Git 差异

`git diff --check` 通过。对照 `main` 核对了生产调用链、最终差异及旧标记的剩余读取用途。

### 定向离线 pytest

50 项通过，85 条警告。使用 `PYTHON_DOTENV_DISABLED=1`、`OPENAI_AGENTS_DISABLE_TRACING=1`、关闭 LangSmith tracing，并开启 pytest socket guard。覆盖 SDK 验参、业务工具错误、MCP 响应及取消、企查查重入、Apify 启动及显式查询、内部工具预算、模型预算、代次与执行权、专业 Step 提交和重入、Finalizer 有界清理、历史查询及升级保护。其中 Journal 恢复和 schema 切换使用受控替身。 [专业 Step 契约](../../tests/test_manager_agent.py) · [升级契约](../../tests/test_domain_schema_upgrade.py)

### 待第 05 轮验证

全量 pytest、真实 PostgreSQL 迁移和合同、真实 DBOS 崩溃恢复、真实模型和 MCP、性能压测及 RAG 评测均未执行。Draft PR 的提交使用 `[skip ci]`，以遵守本轮测试范围。 [GitHub 工作流跳过规则](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/skip-workflow-runs)

## 后续轮次

第 02 轮处理预算管理、预算重放及报告预留。第 03 轮处理 Session、L1 原文、历史压缩与研究进度。第 04 轮收敛 `SpecialistSettlement`。本轮的验收重点是接受专业 Agent 整体重跑和额外费用，以及在 v4 切换前排空旧版 Journal。
