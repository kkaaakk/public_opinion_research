# POR 架构简化第 02 轮 · 统一预算管理

## 基线与改造范围

本轮从本地和 GitHub 一致的 main 提交 `f99947de3ed375316bbcfee6db8400e9ca4c5e5c` 开始，在当前仓库的 `codex/unified-budget-manager` 开发。PR #80 的合并在该基线上，第 01 轮开发分支在本地与远端均已删除。保留工作区中既有的未跟踪本地记录。两轮累计对照从 `d18a869456282d643f0af3d5b6dc758b65f96ec3` 起算。 [本轮基线](https://github.com/kkaaakk/public_opinion_research/tree/f99947de3ed375316bbcfee6db8400e9ca4c5e5c) · [第 01 轮审计](harness-simplification-round01.md)

基线的模型路径读取整套物理调用明细，预测 Token 用量，并等待在途账单。Agent 和 Workflow 同时捕获、传递与重放局部汇总，Manager 据此提示报告余量。工具耗尽转为可继续的工具错误，L2、图片和 RAG 改写也有各自的预算失败回退。当前版将这些执行保障交给一个 BudgetManager，预算拒绝统一终止 Run。 [预算入口](../../src/open_deep_research/budget.py)

## 准入、用量与状态

`por_domain.run_budget` 的主键 `run_id` 引用 `requests.id`。模型、业务工具和搜索次数分别用 `model_calls`、`tool_calls`、`search_calls` 计数。实际用量字段为 `input_tokens`、`output_tokens`、`total_tokens`、`cache_read_tokens`、`cache_creation_tokens`、`reasoning_tokens`。这些计数使用默认为 0 的 `bigint`。`models_with_usage` 记录提供完整 Usage 的已结算尝试数，`usage_complete` 由它与 `model_calls` 是否相等推导。`updated_at` 为 `timestamptz`。模型和工具的独立明细继续用于执行检查、历史查询和结算幂等。 [数据库安装器](../../src/open_deep_research/workflow/domain_schema.py)

| 入口 | 事务与职责 |
| --- | --- |
| `BudgetManager.initialize` | `RunClient.create` 在请求插入与三个 DBOS 入队记录之间初始化零值行。请求幂等命中复用原 Run。同一 Run 的自动接手和人工重试沿用原行。 |
| `BudgetManager.admit_model` | 校验 `require_live_execution`，依次锁定请求与预算行。检查冻结配置、已准入模型次数和已结算 Input/Output Token。与新 `model_attempts` 明细一起提交一次硬次数扣减。事务提交后才调用供应商。 |
| `BudgetManager.settle_model` | 锁预算行，按物理 ID 将 `admitted` 改为 `returned`、`failed` 或 `cancelled` 并写 Usage。同事务累加实际 Token 和完整用量计数。相同状态与收据的重试只确认原提交，冲突收据报执行控制错误。已知用量仅计一次，模型次数在准入时即已计入。 |
| `BudgetManager.admit_tool` | ToolExecutor 先校验目录权限。准入事务按相同顺序锁请求和预算行，搜索分类取自可信工具名与目录元数据。搜索原子扣一次业务工具和一次搜索额度。内部查询保留执行权检查与明细，受原调用上限约束。 |
| `BudgetManager.settle_tool` | 按物理 ID 更新工具明细，首次终态生效。工具结算故障沿用有界退出和诊断路径，已提交额度仍计入。Manager 的专业协调 Tool 由 DBOS Step 记录，内部实际模型与业务工具据实计费。 |
| `BudgetManager.get_usage` | 当前 Run 的 Web 状态、CLI、报告附录和 Finalizer 读取同一预算行。执行明细读取独立收据。重试申请核对已知耗尽资源或确定会重跑的模型 Step，授权写入与原有原生 rewind 边界保留。 |

Token 达到软上限后拒绝新模型调用。已经准入的一批请求各自结算，因并行完成可能超过上限。进程崩溃可以留下 `admitted` 明细，这部分次数保留且用量标记不完整。失败、取消及在准入提交后尚未送出请求的情况都保留次数。关闭预算上限检查仍记录真实调用和 Usage，报告附录显示实际用量。请求行校验保留原生归属、取消意图、Executor 与重试代次。工具结算只触及明细，模型结算只锁预算行及对应明细，控制操作沿用请求行锁。

SDK call ID 配对单次 Agent 调用的工具请求与结果，ToolExecutor 按该 ID 复用同一调用中的重复回调。每次新的物理准入生成独立 UUID。DBOS Step 决定结果是否重用。Manager 原生模型 Step 与 `por.manager_tool` 提交后重放业务结果，跳过新的准入。未提交的 Manager 模型请求和整个专业 SDK Run 在重跑时重新准入。摘要缓存依然按原覆盖范围复用，只有新发出的摘要请求计入用量。 [恢复边界](../architecture/agent-loop.md#持久化和恢复)

## 核心调用链

深度按每格列出的函数节点计数，计入显示的 SDK 或 DBOS 入口，省略内部框架帧、线程调度、SQL 驱动和观察 Hooks。括号内分支各自独立计层。

| 场景 | f99947de | 本轮 |
| --- | --- | --- |
| Manager 模型准入 | `DBOSModelWrapper.get_response → _model_call_step → MeteredModel.get_response → metered_model_response → begin_model_call → start_model_attempt → model_bill`，7 层。 | `DBOSModelWrapper.get_response → _model_call_step → MeteredModel.get_response → metered_model_response → BudgetManager.admit_model → _admission → _row`，7 层。共享行检查取代明细汇总和等待。供应商仍由 `MeteredModel._response → Model.get_response` 调用。 |
| 专业 Agent 模型准入 | `Runner.run → MeteredModel.get_response → metered_model_response → begin_model_call → start_model_attempt → model_bill`，6 层。 | `Runner.run → MeteredModel.get_response → metered_model_response → BudgetManager.admit_model → _admission → _row`，6 层。子 Agent 的独立 Harness 和 native `as_tool` 保留，局部额度删除。 |
| 非 Agent 模型准入 | `generate_structured / generate_text_sync → _generate → execute → metered_model_response → begin_model_call → start_model_attempt → model_bill`，7 层。带 `por.llm` 的根调用额外经过 DBOS Step。 | `generate_structured / generate_text_sync → _generate → execute → metered_model_response → BudgetManager.admit_model → _admission → _row`，7 层。统一覆盖图片、Plan、Clarification 后的 Plan、Brief、AI 改写、L2、Tavily 和 RAG 改写。 |
| 业务工具准入 | `tools.manager._invoke_managed → ToolExecutor.invoke → _perform → _admit → workflow.execution.admit_tool_call → tool_ledger`，6 层。 | `tools.manager._invoke_managed → ToolExecutor.invoke → _perform → BudgetManager.admit_tool → _admission → _row`，6 层。调用次数检查和明细插入共用事务。 |
| 模型 Usage 结算 | `metered_model_response → end_model_call → commit → finish_model_attempt`，4 层。结算回执附带供上层汇算的增量。 | `metered_model_response → BudgetManager.settle_model → commit → _settle_model → _row`，5 层。第一次结算原子更新明细与 Run 的 Token，SDK 响应保留原生 Usage。 |
| 工具状态结算 | `ToolExecutor._perform → _settle_call → workflow.execution.finish_tool_call`，3 层。 | `ToolExecutor._perform → _settle_call → BudgetManager.settle_tool`，3 层。按一次物理调用 ID 写状态。 |
| 并行 Agent 共用额度 | `_ManagerResearch.run → specialist_tool.invoke → ToolExecutor.__init__`，3 个装配节点传递 `RunBudget`。数据库再走各自角色准入。 | `specialist_tool.invoke → ToolExecutor._perform → BudgetManager.admit_tool → _admission → _row`，5 层展示共享工具准入。并行角色各有 Harness，已发调用只共享数据库 `run_id`。 |
| DBOS 恢复 | `ToolExecutor._step → SDKContextHarness.restore_tool` 和 `ToolExecutor._step → RunBudget.add`，各 2 层。模型回放后通过 Hook 再参与本地预算汇总。 | `ToolExecutor._step → SDKContextHarness.restore_tool`，2 层。模型回放由 `_model_call_step` 返回响应，压缩回放由 `durable_filter_model_input → por.agent_context` 返回业务窗口，均无需预算重放。 |
| Workflow 最终汇总 | `run_workflow → DBOS.run_step_async → manager.physical_usage → model_bill / tool_ledger`，4 层，再合并阶段和历史初值。 | `run_workflow → DBOS.run_step_async → render_report → BudgetManager.get_usage → _row`，5 层，Journal 保存渲染后的 Markdown。Finalizer 读取 `completion_facts → RunClient._outcome → BudgetManager.get_usage → _row`，4 层。 |
| 预算不足传播 | `ToolExecutor._admit → _skip → _perform`，3 个可见节点，额度拒绝作为普通工具失败返回。模型路径另外处理报告预留、L2、图片或 RAG 回退。 | `BudgetManager.require_available → ToolExecutor._perform → ToolExecutor._step → _ManagerResearch.run → observe_stage`，5 个可见节点，SDK 可以包装异常但保留可识别的 `BudgetExceeded`。阶段记录 `budget_exhausted` 及资源名，Finalizer 发布失败终态。模型路径从同一异常进入阶段失败。 |

非 Agent 调用保留结构化重试、审批到期、请求超时和供应商错误合同。非 Run 的评测和供应商诊断直接获取生成结果和单次 Usage 观察，允许独立运行。RAG 的本地嵌入和重排仍在本地检索流程执行。模型上下文容量、SDK `max_turns`、单次输出上限、证据引用、报告完整性及 Manager 审核继续生效。

## 残留核对

| 旧机制 | 核对结果 |
| --- | --- |
| 内存预算与嵌套捕获 | 删除 `RunBudget`、局部预算 ContextVar、`model_budget_admission` 及 Agent/Workflow 预算参数。 |
| 报告与阶段预算 | 删除三种预留常量、`reserve_report`、`DeliveryReserveReached` 和基于余额的报告长度调整。`model_reserve` 只在旧公开错误的投影中移除。 |
| Token 预测、并发预留与等待 | 准入读取已结算量，`reservation` 仅在升级检测及删除 SQL 出现。保留上下文估算、L2 压缩和模型原生输出参数。 |
| 预算重放 | `por.manager_tool`、`por.agent_context` 和 L2 摘要存储只保留业务结果。异常序列化保存安全类别和耗尽资源。模型响应自带 Usage，Hooks 继续发观察事件。 |
| 报告降级与预算决策 | 删除报告无工具降级分支、Manager 余额提示、预算预警阈值及预算失败的上层回退。普通工具和供应商错误继续走已有业务错误路径。 |
| 明细汇总与增量函数 | `historical_call_usage`、`initial_budget`、`stage_budget`、`merge_budget_usage` 和 `diff_budget_usage` 只在旧 Run 展示或独立诊断使用。旧警告与降级展示字段为历史兼容。v5 当前预算准入和查询只读 `run_budget`。 |

## 数据库升级与发布

应用版本为 `por-manager-v5`，SDK Runtime 为 `sdk-manager-v5`。v4 及更早的未完成 Journal 由匹配发行版处理。先停止旧版准入，排空旧 Journal，用 `--migration-check` 检查，再停止旧服务并成对备份 `por_domain` 和 `por_dbos`。由新版本执行 `--initialize-only`。安装器事务性创建 `run_budget`、添加可兼容历史行的模型状态列，并移除 `model_attempts.reservation`。旧 Run 继续读取明细或旧归档，无需历史回填。v4 回滚使用切换前成对备份和匹配发行版。 [部署步骤](../architecture/dbos-deployment.md#应用版本切换)

## 代码规模

使用第 01 轮口径。Python 有效行统计非空物理行上的实际语法 token，排除注释、布局 token 和 AST 识别的 docstring，字符串内非空 SQL、提示词及夹具仍计入。前端统计 `frontend/src` 的 TS、TSX、CSS 非空物理行。项目生产代码为上述两项之和。测试统计 `tests/` 的 Python，文档统计 `docs/`、README、AGENTS 及插件 Markdown。物理增删使用 `git diff --numstat --no-renames`，与有效行分列。

| 范围 | 第 01 轮前 | 本轮前 | 本轮后 | 本轮净变 | 两轮净变 | 本轮物理 + / − | 两轮物理 + / − |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 项目生产代码 | 26,977 | 26,333 | 25,621 | -712 | -1,356 | 909 / 1,891 | 1,043 / 2,809 |
| 生产 Python | 19,652 | 19,008 | 18,296 | -712 | -1,356 | 909 / 1,891 | 1,043 / 2,809 |
| 前端源码 | 7,325 | 7,325 | 7,325 | +0 | +0 | 0 / 0 | 0 / 0 |
| 本轮变更的生产 Python 模块 | 10,643 | 10,183 | 9,471 | -712 | -1,172 | 909 / 1,891 | 1,003 / 2,512 |
| 测试 Python | 25,298 | 24,900 | 24,723 | -177 | -575 | 1,476 / 1,767 | 2,055 / 2,801 |
| 文档与插件 Skill | 10,354 | 10,428 | 10,529 | +101 | +175 | 179 / 44 | 335 / 98 |
| MCP manifest JSON | 44 | 41 | 41 | +0 | -3 | 0 / 0 | 0 / 3 |

### 本轮改动的生产 Python 模块

| 生产 Python 模块 | 第 01 轮前 | 本轮前 | 本轮后 | 本轮净变 | 两轮净变 | 本轮物理 + / − |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [budget.py](../../src/open_deep_research/budget.py) | 689 | 711 | 353 | -358 | -336 | 317 / 907 |
| [configuration.py](../../src/open_deep_research/configuration.py) | 1,282 | 1,282 | 1,268 | -14 | -14 | 5 / 19 |
| [llm/context.py](../../src/open_deep_research/llm/context.py) | 62 | 62 | 100 | +38 | +38 | 68 / 4 |
| [llm/errors.py](../../src/open_deep_research/llm/errors.py) | 70 | 70 | 69 | -1 | -1 | 1 / 2 |
| [llm/generation.py](../../src/open_deep_research/llm/generation.py) | 352 | 352 | 341 | -11 | -11 | 95 / 106 |
| [models/sdk.py](../../src/open_deep_research/models/sdk.py) | 143 | 143 | 147 | +4 | +4 | 4 / 0 |
| [rag/loaders/knowledge.py](../../src/open_deep_research/rag/loaders/knowledge.py) | 823 | 823 | 822 | -1 | -1 | 4 / 5 |
| [rag/loaders/query_images.py](../../src/open_deep_research/rag/loaders/query_images.py) | 166 | 166 | 165 | -1 | -1 | 1 / 2 |
| [rag/query_rewriter.py](../../src/open_deep_research/rag/query_rewriter.py) | 132 | 132 | 131 | -1 | -1 | 2 / 3 |
| [runtime/agent_tool.py](../../src/open_deep_research/runtime/agent_tool.py) | 240 | 237 | 208 | -29 | -32 | 31 / 60 |
| [runtime/business_agent.py](../../src/open_deep_research/runtime/business_agent.py) | 111 | 109 | 109 | +0 | -2 | 1 / 1 |
| [runtime/compaction.py](../../src/open_deep_research/runtime/compaction.py) | 47 | 47 | 47 | +0 | +0 | 3 / 3 |
| [runtime/sdk_context.py](../../src/open_deep_research/runtime/sdk_context.py) | 937 | 925 | 897 | -28 | -40 | 34 / 64 |
| [runtime/sdk_runtime.py](../../src/open_deep_research/runtime/sdk_runtime.py) | 188 | 188 | 109 | -79 | -79 | 12 / 103 |
| [runtime/tool_executor.py](../../src/open_deep_research/runtime/tool_executor.py) | 552 | 379 | 291 | -88 | -261 | 38 / 144 |
| [search/tavily.py](../../src/open_deep_research/search/tavily.py) | 302 | 301 | 301 | +0 | -1 | 1 / 3 |
| [tools/memory.py](../../src/open_deep_research/tools/memory.py) | 315 | 310 | 310 | +0 | -5 | 1 / 1 |
| [web/durable.py](../../src/open_deep_research/web/durable.py) | 1,276 | 1,193 | 1,188 | -5 | -88 | 43 / 49 |
| [web/observations.py](../../src/open_deep_research/web/observations.py) | 234 | 237 | 242 | +5 | +8 | 11 / 6 |
| [web/run_data.py](../../src/open_deep_research/web/run_data.py) | 337 | 332 | 324 | -8 | -13 | 56 / 58 |
| [workflow/brief.py](../../src/open_deep_research/workflow/brief.py) | 100 | 100 | 100 | +0 | +0 | 1 / 1 |
| [workflow/dbos_config.py](../../src/open_deep_research/workflow/dbos_config.py) | 88 | 89 | 89 | +0 | +1 | 2 / 2 |
| [workflow/dbos_workflow.py](../../src/open_deep_research/workflow/dbos_workflow.py) | 693 | 690 | 675 | -15 | -18 | 45 / 58 |
| [workflow/domain_schema.py](../../src/open_deep_research/workflow/domain_schema.py) | 238 | 184 | 211 | +27 | -27 | 33 / 6 |
| [workflow/execution.py](../../src/open_deep_research/workflow/execution.py) | 415 | 270 | 220 | -50 | -195 | 19 / 98 |
| [workflow/intake.py](../../src/open_deep_research/workflow/intake.py) | 230 | 230 | 182 | -48 | -48 | 39 / 90 |
| [workflow/manager.py](../../src/open_deep_research/workflow/manager.py) | 419 | 419 | 386 | -33 | -33 | 31 / 66 |
| [workflow/reporting.py](../../src/open_deep_research/workflow/reporting.py) | 113 | 113 | 100 | -13 | -13 | 4 / 18 |
| [workflow/transactions.py](../../src/open_deep_research/workflow/transactions.py) | 89 | 89 | 86 | -3 | -3 | 7 / 12 |

## 验证

### Ruff

根 `.venv` 的 Python 3.11.9 执行 `ruff check --select E,F,I --ignore E501`，覆盖生产包、`tests/conftest.py`、`tests/test_*.py` 及修改的测试支持和诊断脚本。

### Python 编译

`compileall -q` 覆盖生产包、测试及调整的独立诊断脚本。

### Git 差异

`git diff --check` 检查差异空白。回看源码调用链、SQL 事务与版本边界，扫描旧预算符号及批量明细查询。

### 定向离线 pytest

43 项通过，84 条警告。使用 `PYTHON_DOTENV_DISABLED=1`、`OPENAI_AGENTS_DISABLE_TRACING=1` 及关闭 LangSmith/LangChain 追踪，启用 pytest socket guard 并仅开放 Windows asyncio 所需的回环地址与本地 socket。覆盖硬限制、并行 Token 超额、未结算和取消、同收据丢失确认、内部工具豁免、SDK 终止、模型与专业 Step 重放、L2 窗口重放、Run 创建与重试、终态及历史读取、迁移保护和共享图片/摘要/RAG 改写准入。测试中的预算事务使用受控 SQLite SQL 替身，Journal 使用替身。 [模型准入](../../tests/test_model_admission.py) · [工具准入](../../tests/test_tool_budget.py) · [Run 状态与重试](../../tests/test_durable_accounting.py) · [升级保护](../../tests/test_domain_schema_upgrade.py)

### 待第 05 轮验证

全量 pytest、真实 PostgreSQL 迁移和并发、DBOS 集成及进程崩溃恢复、真实模型与 MCP、RAG 评测、性能压测均未执行。迁移和锁顺序由 SQL、事务边界与离线替身检查。本轮提交使用 `[skip ci]`。

## 第 03 轮衔接

JournalSession、跨 Run 历史继承、L1 原文、L2 摘要、Research Progress、内部记忆查询和专业 Agent 成果引用沿用现有边界。改造这些持久数据时应保留已提交窗口的查回路径。若需要重新调用摘要模型，继续经过统一模型准入。与 SDK call ID 相关的观察和记忆键保持独立，物理尝试 ID 仍只用于计费与结算。 `SpecialistSettlement` 的结构收敛留到第 04 轮。
