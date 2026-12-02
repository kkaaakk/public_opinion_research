# POR 架构简化改造 · 第 03 轮上下文与记忆审计

2026-12-02。GitHub `main` 和本地开发基线均为 `1b307353857e38aec951251d3338263115332677`。PR #80、#81 在该基线可达，第 02 轮提交 `7427c3e2` 已合入，本地与远端均已无第 02 轮分支。第 03 轮在原工作区的 `codex/simplify-agent-context-memory` 开发，保留 `.workbuddy/`。累计统计从第 01 轮之前的 `d18a869456282d643f0af3d5b6dc758b65f96ec3` 开始。 [Git 基线](https://github.com/kkaaakk/public_opinion_research/tree/1b307353857e38aec951251d3338263115332677) · [第 02 轮审计](harness-simplification-round02.md)

## 记忆与恢复

| 部分 | 数据与生命周期 |
| --- | --- |
| SDK 原生历史 | Manager 与每次专业调用各自运行 SDK Loop。专业调用的用户输入是当前任务、获批 Brief 和适用成果引用，职责由 Agent 指令提供。补研从新的 Runner 开始。 |
| L1 工具结果 | ToolExecutor 在 SDK 接收结果前执行 L1。`agent_memory` 写入一份完整结果及调用身份。 |
| L2 模型输入 | `call_model_input_filter` 保留任务、指令、近期完整轮次、未完成调用和当前候选回执。较早的闭合轮次按游标压缩，摘要与进度只在本次调用内维护。 |
| 业务成果 | `agent_memory` 使用现有 Run、角色、ref 复合主键和 JSONB。`RESEARCH_` 行包含任务、完整正文、发现、缺口、取证状态及可信工具引用。`REPORT_` 行包含完整候选和绑定证据版本的 Review。 |
| DBOS 检查点 | 根 Workflow 与 Finalizer 继续负责编排、取消和授权恢复。Manager 复用 `por.agent_context`、`_model_call_step` 和 `por.manager_tool` 的已提交结果。子 Runner 的恢复单位是整个专业 Step。 |

专业调用完成并清算后，将成果一次性写入业务表，再向 Manager Step 返回 `SpecialistSettlement`。Manager 只接收已提交或重放的成果，接收索引只含成果 ID、角色和获准公开的工具引用。具有独立任务的同角色取证可以并行。报告继续按 Review 绑定的证据版本校验，每个模型轮次只接受一份候选。 [当前执行架构](../architecture/agent-loop.md) · [SDK Agent 与 Tool](https://developers.openai.com/api/docs/guides/agents/sdk)

### L1 保存与查询

有证据价值的成功结果或长度超过 `memory.tool_result_max_chars` 的成功结果满足保存条件，默认阈值为 2,400 字符。小型证据返回完整结果和 `result_ref`。大结果返回默认 480 字符预览、有限的来源链接和 `result_ref`。小型执行信息原样返回。工具状态和取证标记由 L1 之前的完整结果得出，Apify 启动及状态、发现工具、Skill、空数据和失败输出均不构成取证。 [工具执行说明](../architecture/tools.md#l1-工具原文与成果查询)

`TOOL_` 引用按 Run、角色、当前 Agent 调用身份、SDK 工具调用 ID、工具名及原文生成。预算物理调用用独立的计费 ID。重复的 SDK 回调复用同次结果，写入冲突时核对不可变内容。重跑未提交的专业 Step 可以产生新的实际调用和引用。

`get_tool_result` 从 `agent_memory` 分页读取当前调用成功保存的原文，或从已接受成果公开的有效证据引用查回原文。`get_research_result` 用 Manager 接受的 ID 读取业务表，支持 `full`、`markdown`、`offset`、`next_offset`、`total_chars`。两项查询使用同一角色规则。Manager 可查本 Run 的已接受专业成果，Report 可查两类研究成果及自己被接受的候选，Internal Knowledge 可查自身和 Public Signal，Public Signal 可查自身。遗留或失配的记录无法单凭 ref 获取，查询工具免占业务工具和搜索额度，也免于 L1 写入。

### L2 摘要和进度

Harness 按实际 SDK 响应边界识别轮次，保留工具请求和结果的配对。到达软阈值时用当前任务、旧摘要、旧进度和新覆盖轮次调用 `summarize_history`，经统一预算准入，一次得到自由文本 `rolling_summary` 和 `research_progress`。摘要保留事实、反证、来源、工具经验及失效方向，进度记录已完成事项、剩余问题和下一步。遗漏的可信证据 ID 补回当前摘要。只有输出通过校验并缩小模型输入时，才一并推进两段文本和游标。压缩失败沿用已验证窗口，安全空间不足时抛出 `SDKContextLimitExceeded`。`BudgetExceeded` 沿执行链传播。

Manager 的 `por.agent_context` 存储变换后的输入和压缩状态，原始窗口由同版 SDK 执行历史重建。已提交窗口直接重放，摘要请求只在需要实际生成时计费。`por.manager_tool` 重放后由 `_accept` 重建成果权限。报告审核以当前候选 Markdown 的完整字符区间和实际页面内容为准。

## 核心调用链

层数按表内列出的应用函数计。方括号标出 SDK 或 DBOS 的执行边界。工具绑定、预算和清算按对应行展示。

| 功能 | v5 | v6 | 变化 |
| --- | --- | --- | --- |
| 专业 Agent 首次调用 | 8 层 · `tools.manager._invoke_managed → ToolExecutor.invoke → _step → _perform → specialist_tool.invoke → SDKContextHarness.load_session → JournalSession.load → agent_memory.load_memory → [as_tool / Runner]` | 5 层 · `_invoke_managed → ToolExecutor.invoke → _step → _perform → specialist_tool.invoke → [as_tool / Runner]` | 删除角色 Session 的读取和注入。子 Harness、Executor 和回调仍各自独立。 |
| 同角色补研 | 5 层 · `_ManagerResearch._research_assignment → business_agent.research_assignment → SDKContextHarness.load_session → JournalSession.load → load_memory` | 2 层 · `_research_assignment → business_agent.research_assignment → [as_tool.input_builder / Runner]` | 任务经 SDK 用户输入一次传入。已接受引用作补研入口，删除历史、进度和摘要继承。 |
| 业务工具与 L1 | 7 层 · `ToolExecutor._perform → _result_text → [SDK] → filter_model_input → _compact_history → _offload_results → save_memory → _save` | 6 层 · `ToolExecutor._perform → _result_text → _has_evidence → _externalize → save_memory → _save → [SDK]` | 领域复查及 `BudgetManager.admit_tool` 在工具体之前。L1 处理完整结果后才记录状态和输出，删除旧窗口扫描。 |
| 工具原文读取 | 4 层 · `tools.memory.get_tool_result → load_memory → _load → page`，读取后匹配 `raw_history` | 5 层 · `get_tool_result → load_memory → _load → tool_result_reference → page`，读取前按成功调用或已接受成果授权 | 删除原始历史扫描，校验已授权记录与引用匹配。跨角色时还经 `_can_read`。 |
| 完整成果写入 | 5 层 · `specialist_tool.invoke → extract → _final_output → _artifact_receipt → ToolExecutor._step` | 7 层 · `specialist_tool.invoke → extract → _final_output → _artifact_receipt → save_memory → _save → ToolExecutor._step` | 退出清算后完成一次业务写入，回执进入原有父 Step。 |
| 完整成果读取 | 2 层 · `tools.memory.get_research_result → page`，读取 Harness 所存全文 | 5 层 · `get_research_result → _can_read → load_memory → _load → page` | 接收索引只保留授权所需字段，JSONB 提供全文。 |
| 模型输入压缩 | 7 层 · `filter_model_input → _compact_history → _history_spans → _summary_batch → _roll_summary → summarize_history → generate_structured` | 6 层 · `filter_model_input → _compact_history → history_units → _summary_batch → summarize_history → generate_structured` | 删除 Session 跨批次分段、摘要存储查回及 `raw_slice`。 |
| 研究进度更新 | 5 层 · `update_research_progress → patch_progress → save_memory → _save → SDKContextHarness.sync_progress` | 3 层 · `summarize_history → _compact_history → _render_input` | L2 的同一响应携带进度，删除 Patch 工具和独立文档。 |
| Manager 窗口恢复 | 2 层 · `durable_filter_model_input → sync_progress → [por.agent_context]`。成果经 `ToolExecutor._step → restore_tool → _accept` | 1 层 · `durable_filter_model_input → [por.agent_context]`。成果经 `ToolExecutor._step → restore_tool → _accept` | 直接恢复窗口与摘要和进度的游标。原生 `_model_call_step` 继续重放模型回复。 |
| Report 返回与审核 | 8 层 · `report_input → specialist_tool.invoke → _artifact_receipt → ToolExecutor._step → _ManagerResearch._accept → get_research_result → require_approved_report → _read_candidate` | 9 层 · `report_input → specialist_tool.invoke → _artifact_receipt → save_memory → ToolExecutor._step → _ManagerResearch._accept → get_research_result → require_approved_report → _read_candidate` | Report 收到完整成果引用和按窗口装入的证据。Manager 通过查询的真实 Markdown 页校验覆盖范围。 |

## 历史预算与版本切换

`web.durable.RunClient._outcome` 和 `web.observations.stage_results` 以 `RUN_BUDGET_VERSIONS` 选择业务汇总结构。v5 与 v6 均读取 `BudgetManager.get_usage`，阶段名称直接按新格式投影。旧 `initial_budget` 和阶段统计合并仅用于采用旧结构的版本。v5 继续参与 Manager Journal 与 Report Agent 历史识别。

当前执行版本为 `por-manager-v6`，Runtime 为 `sdk-manager-v6`。升级前用匹配的发行版排空 v5 及更早 Journal。初始化部署沿用现有表、键和历史记录。 [版本切换与回滚](../architecture/dbos-deployment.md#应用版本切换)

## 代码规模

按前两轮口径统计。Python 统计覆盖非空物理行的语法 token，排除注释、布局 token 和 AST 识别的 docstring，计入 SQL、提示词和夹具字符串。前端统计 `frontend/src` 下 TS、TSX、CSS 的非空行。物理增删另用 `git diff --numstat --no-renames` 核对。

| 范围 | 第 01 轮前 | 本轮前 | 本轮后 | 本轮净变 | 三轮净变 | 本轮物理 + / − | 三轮物理 + / − |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 项目生产代码 | 26,977 | 25,621 | 25,222 | −399 | −1,755 | 366 / 805 | 1,371 / 3,576 |
| 生产 Python | 19,652 | 18,296 | 17,897 | −399 | −1,755 | 366 / 805 | 1,371 / 3,576 |
| 前端源码 | 7,325 | 7,325 | 7,325 | +0 | +0 | 0 / 0 | 0 / 0 |
| 测试 Python | 25,298 | 24,723 | 24,311 | −412 | −987 | 410 / 845 | 2,436 / 3,617 |
| MCP manifest JSON | 44 | 41 | 41 | +0 | −3 | 0 / 0 | 0 / 3 |

| 生产模块 | 第 01 轮前 | 本轮前 | 本轮后 | 本轮净变 | 三轮净变 |
| --- | ---: | ---: | ---: | ---: | ---: |
| [budget.py](../../src/open_deep_research/budget.py) | 689 | 353 | 353 | +0 | −336 |
| [configuration.py](../../src/open_deep_research/configuration.py) | 1,282 | 1,268 | 1,267 | −1 | −15 |
| [runtime/agent_memory.py](../../src/open_deep_research/runtime/agent_memory.py) | 114 | 114 | 50 | −64 | −64 |
| [runtime/agent_tool.py](../../src/open_deep_research/runtime/agent_tool.py) | 240 | 208 | 179 | −29 | −61 |
| [runtime/business_agent.py](../../src/open_deep_research/runtime/business_agent.py) | 111 | 109 | 106 | −3 | −5 |
| [runtime/compaction.py](../../src/open_deep_research/runtime/compaction.py) | 47 | 47 | 50 | +3 | +3 |
| [runtime/sdk_context.py](../../src/open_deep_research/runtime/sdk_context.py) | 937 | 897 | 745 | −152 | −192 |
| [runtime/sdk_runtime.py](../../src/open_deep_research/runtime/sdk_runtime.py) | 188 | 109 | 109 | +0 | −79 |
| [runtime/tool_executor.py](../../src/open_deep_research/runtime/tool_executor.py) | 552 | 291 | 364 | +73 | −188 |
| [state.py](../../src/open_deep_research/state.py) | 67 | 67 | 68 | +1 | +1 |
| [tools/manager.py](../../src/open_deep_research/tools/manager.py) | 118 | 118 | 112 | −6 | −6 |
| [tools/memory.py](../../src/open_deep_research/tools/memory.py) | 315 | 310 | 100 | −210 | −215 |
| [web/durable.py](../../src/open_deep_research/web/durable.py) | 1,276 | 1,188 | 1,189 | +1 | −87 |
| [web/observations.py](../../src/open_deep_research/web/observations.py) | 234 | 242 | 242 | +0 | +8 |
| [workflow/dbos_config.py](../../src/open_deep_research/workflow/dbos_config.py) | 88 | 89 | 90 | +1 | +2 |
| [workflow/domain_schema.py](../../src/open_deep_research/workflow/domain_schema.py) | 238 | 211 | 211 | +0 | −27 |
| [workflow/manager.py](../../src/open_deep_research/workflow/manager.py) | 419 | 386 | 371 | −15 | −48 |
| [workflow/reporting.py](../../src/open_deep_research/workflow/reporting.py) | 113 | 100 | 102 | +2 | −11 |

## 残留检查

生产 Python 中已删除 `JournalSession`、`load_session`、`save_session`、`sync_progress`、`role_sessions`、`role_progress`、`role_summaries`、`raw_history`、`por.agent_session`、`get_history`、`get_research_progress`、`update_research_progress`、`ProgressPatch` 以及 `SESSION_`、`HISTORY_`、`SUMMARY_`、`PROGRESS_` 记忆类型的写入。旧 L1 历史扫描、L2 的 `raw_slice` 和单独的进度持久化已删除。子调用只有工具原文和完整成果两种业务写入路径。

名称上的 `_MCP_SESSION_TIMEOUT_SECONDS` 属于 MCP 传输超时，`DEGRADED_SUMMARY_PREFIX` 属于 Tavily 网页摘要。`por.agent_context` 是当前 Manager 的输入恢复边界。旧记忆行保留给对应发行版及历史审计。

## 实际验证

### Ruff

`ruff check --select E,F,I --ignore E501` 通过，范围为生产包、`tests/conftest.py` 和 `tests/test_*.py`。

### Python 编译

`compileall -q` 通过，范围为生产包及本轮修改的 Python 测试。

### Git 差异

`git diff --check` 通过。复核了业务内存写入入口、生产残留、版本集合及 v5 历史读取路径。

### 定向离线测试

50 项通过。根 `.venv` 禁用 dotenv 和追踪，并启用 pytest socket guard，只允许 Windows asyncio 所需的本地 socket 与回环。测试使用受控模型、存储和 Journal 替身，覆盖 L1 保存和免重复、角色与 Run 隔离、原文与完整成果分页、同 SDK ID 的重新尝试、L2 双字段更新、失败保护、预算传播、窗口重放、报告候选全页审核和 v5/v6 预算兼容。pytest 退出码为 0，报告 85 条警告。Windows `pyreadline3` 清理时另输出一条控制台句柄异常。 [L1 和查询](../../tests/test_agent_memory.py) · [L2 与窗口](../../tests/test_sdk_compaction.py) · [专业 Step](../../tests/test_manager_agent.py) · [历史预算](../../tests/test_durable_accounting.py)

### 第 05 轮验收范围

真实 PostgreSQL 迁移及并发、DBOS 集成和进程崩溃恢复、供应商模型压缩、MCP、RAG 评测及全量回归待第 05 轮。RAG 的检索实现和工具生成的原始证据内容沿用既有路径，本轮改变的是进入 SDK 的可见结果。本轮只验证离线原文回查及证据标记，检索效果与 Agent 实际使用证据的表现留待验收。

## 第 04 轮衔接

`SpecialistSettlement` 保留完整成果和模型回执。BatchSettlement、Hooks 及 Harness 的生命周期继续由第 04 轮收敛。继续维持专业 Step 的恢复粒度、Manager 接收后才开放跨角色查询、已提交窗口免重算、预算控制异常传播和候选全文阅读校验。
