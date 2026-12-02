# POR 架构简化改造 · 第 04 轮 Agent 结算与架构收敛

2026-12-02。以 GitHub `main` 的 `d514e91ace7bcb0f0f55eb41da0d494e895a4d57` 为基线。PR #80、#81 和 #82 的合并提交均可达。第 03 轮提交 `49c8e145` 已并入，第 03 轮分支在本地及远端已清理。第 04 轮在原工作区的 `codex/converge-agent-harness` 开发，保留 `.workbuddy/`。四轮累计基线为 `d18a869456282d643f0af3d5b6dc758b65f96ec3`。 [本轮基线](https://github.com/kkaaakk/public_opinion_research/tree/d514e91ace7bcb0f0f55eb41da0d494e895a4d57) · [第 03 轮审计](harness-simplification-round03.md)

## 职责核对

| 模块 | 本轮结论 |
| --- | --- |
| DBOS 和 SDK | DBOS 管原生 Workflow、队列、检查点和恢复。SDK 管 Agent loop、模型轮次、工具调用及原生结构化最终输出。Manager 使用 DBOSRunner 0.3.0，三个专业角色使用独立的 SDK Runner。 |
| `ToolManager` | 发现、领域准入、目录核对及 SDK 绑定。`_invoke_managed` 在每次回调读取当前执行器，因此同一份声明能服务独立的专业上下文。 |
| `ToolExecutor` | Manager Step、同次回调合并、权限复查、预算准入、SDK 原回调、L1 及调用状态。移除 `_Invocation`，用本次调用的闭包给执行和 Step 共用。Future 标记仍在途的实际执行及结算，内部查询计数改为单个计数器，对每个新 SDK 调用保留原有的 32 次上限。 |
| `ObservedToolResult` | 当前调用 ID、工具名和原始参数用于匹配，只有重复 ID 的不同 JSON 表示才解析比较。移除解析后的 `args`、重复 SDK Run ID 和 `observation`。普通调用记录供模型使用的输出和可选原文引用。专业调用额外保存完整 `artifact`。待进入、运行中和终态由同一记录表达，移除 `_executing`、`mark_executing` 及重新查找和复制记录的 `record_tool`。 |
| `SDKContextHarness` | 单次 Agent 的身份、轮次、调用观察、已接受成果的可见信息、L2 状态和退出。业务配置供窗口与 L1 使用，运行配置供摘要模型使用。保留一次性调用标记、当前报告保护边界、失败游标及退出诊断。删除只有检查点自身读写的 `estimated_input_tokens` 字段。 |
| `SDKContextHooks` | Agent 和模型起止、单次 Usage 展示、原生响应首项哈希、工具调用 ID 及结束观察。`on_llm_start` 维护 Manager 接收顺序，`on_llm_end` 为 L2 标定完整轮次。工具开始仅观察，结束读取 Executor 的状态。无受管回调的结束标记为 `unobserved`，原始结果由 SDK 自行处理。保留 SSE 事件名、耗时和已有链路字段。响应 span 的模型名回退由遥测读取。 |
| `SpecialistSettlement` | 保留 `artifact` 和 `model_output`。SDK 已解析的 `ResearchResult` 直接构造 `ResearchArtifact`。报告正文仍执行内容校验。回执的稳定 ID、页长、取证状态及缺口具有独立用途。退出确认后才写完整成果。 |
| `AgentContext` 和 `StageContext` | SDK 原生 wrapper 承载指向当前 Harness 的 `AgentContext`，通过它定位 Executor。子回调安装独立上下文和已接受成果快照，`finally` 恢复父级。Stage 持有 Run、阶段、代次、配置、审批期限、取消任务、模型输出限制、事件关联及未确认退出。现有 Run 所有权、Executor、取消和代次检查继续生效。 |
| Manager 和 `RunState` | 同 SDK call ID 的成果只处理一次。处理集合也记住已拒绝的报告，避免随新证据重复考虑。排序使用模型轮次、取证优先、call ID。每轮接收一个符合当前证据版本的报告。新取证清除旧 Review、候选、最终审批及其保护边界。保留逐页匹配当前报告原文和完整字符区间。 |
| `MeteredModel` 和 `BudgetManager` | 继续统一准入及结算物理调用。退出门禁同时作用于工具和模型，包括线程及子调用中随后尝试的调用。已准入记录继续结算，保留按 Run 的账本、限额和实际用量。 |
| `agent_memory` 和 Finalizer | 业务存储持有不可变原文和完整成果。Finalizer 持有终态投递、取消和单代次授权 rewind。未确认退出继续沿子阶段传给根，根据此决定退出通知。 |

## 退出清理

`SDKContextHarness.invocation → settle → finish_owned → _drain_tools → ToolExecutor.drain` 统一处理正常退出、异常和取消。Harness 开始退出时关闭准入。子调用继承父级关闭判断，既有任务和同步线程读取的是实时状态。由同一个 `finish_owned` 保护等待、同步工具收尾及已提交中的账本事务。

`ToolExecutor.drain` 返回超过宽限仍在途的 SDK 调用 ID，包括工具体结束后仍在提交账本或 Step 的调用。SDK 宣布后尚未进入执行的调用结为取消。进入工具线程的调用继续等待实际结束。在途超时会记录 `BatchSettlement` 的原因、未完成调用和故障类型。保留该对象用于诊断及验证，`StageContext.unsettled` 是面向根和 Finalizer 的未确认退出信号。任务稍后完成可以更新自身账本，阶段继续保留曾经未确认退出的事实。

发生业务异常后，失败事件和退出清理保留原异常。正常返回遇到未确认退出会转为执行控制错误。取消在受保护的等待完成后向上传播。专业成果在未确认退出时不会进入保存和父 Step 提交。 [执行与结算](../../src/open_deep_research/runtime/sdk_context.py) · [工具执行](../../src/open_deep_research/runtime/tool_executor.py)

## L2 引用保留

第 03 轮遗留的 P1 已修复。Harness 为查询工具和 L2 提供同一套可见规则。引用来源包括当前调用成功保存的 TOOL 原文、角色可见的已接受研究和报告，以及这些成果公开的 TOOL 原文。大型 Skill 指令属于可读原文。查询仍校验 Run、角色、存储对象和本次调用标识。

压缩从本次覆盖的历史片段、旧摘要、旧进度中取完整引用，与可读集合求交后，按确定顺序补回摘要模型遗漏的项。未出现、无访问权、失败调用产生或只有模型自行生成的引用不会获得保护。补回后重新校验摘要与进度的总输出上限及渲染窗口。多批压缩允许构建局部候选，只有实际减小并可容纳的窗口才更新有效状态。空间仍不足时保留有效状态并抛出 `SDKContextLimitExceeded`。Manager 重放已提交窗口时复用该批次的摘要、进度和游标。 [L2 实现](../../src/open_deep_research/runtime/sdk_context.py) · [查询工具](../../src/open_deep_research/tools/memory.py)

## 核心调用链

下表中的 v6 对比来自本轮基线。标注保留的路径已核对现行入口和检查点。

| 路径 | 第 04 轮调用链与变更 |
| --- | --- |
| 1. Run 创建及入队 | 保留 `create_run` / CLI `_submit → RunClient.create → enqueue_in_transaction`。请求、零值账本及三条 Workflow 入队共用事务与幂等边界。 |
| 2. Plan、Brief 及审批 | 保留 `run_workflow → prepare_research → enrich_images / plan_research / receive_interaction / revise_brief → ApprovedBrief`。原生 Event、消息等待、人工编辑及截止时间继续由根处理。 |
| 3. Manager 模型 | 保留 `run_manager → _ManagerResearch.run → Harness.run → DBOSRunner._model_call_step → MeteredModel.get_response → metered_model_response`。模型准入补充 Agent 退出门禁，原生响应恢复保持原边界。 |
| 4. Manager 并行派工 | v6 的 `ToolManager._invoke_managed → invoke → _Invocation → _step → _perform` 收敛为 `_invoke_managed → invoke → _step → execute → _perform`。`execute` 在重复调用时等待原 Future，Manager 每个 SDK 回调保留对应 Step 槽。并行批次由 SDK 调度。 |
| 5. 专业 Agent | v6 的 `specialist_tool.invoke → Agent.as_tool / Runner → extract → _final_output → _artifact_receipt` 改为由 `extract → _artifact_receipt` 直接处理 SDK 最终值，移除研究结果的 JSON 编码后再解析。 |
| 6. 普通工具 | v6 的 `invoke → _Invocation → _perform → record_tool` 改为 `invoke → execute → _perform`。执行器复查领域、准入、调用原 SDK 回调，并直接写本次结果和状态。专业内部工具仍在同一个子 Runner 中。 |
| 7. MCP 工具 | `ToolManager.bind → invoke → _perform → build_mcp_tool` 生成的 SDK 回调，再执行 Schema 校验、`_call_mcp_tool` 和正常结果解析。执行器路径同步收敛，MCP 参数、权限与传输契约沿用原实现。 |
| 8. 模型及工具账本 | 保留 `metered_model_response → BudgetManager.admit_model / settle_model` 和 `_perform → admit_tool / _settle_call`。v6 使用清理任务中的布尔值，v7 在调用范围内共享实时关闭判断。账本事务、限额、计费和收据语义继续沿用第 02 轮。 |
| 9. L1 外部化 | 保留 `_perform → _result_text → _has_evidence → _externalize → save_memory`。原文存储后把模型可见输出与引用写入本次调用记录。 |
| 10. L2 压缩 | `filter_model_input → _compact_history → history_units / _summary_batch → summarize_history → references_in / visible_memory → _render_input`。v6 仅保护记录的证据引用和成果 ID，v7 使用调用者可读取且在原片段出现过的引用，并复核最终窗口。 |
| 11. 成果写入、接收和查询 | `extract → _artifact_receipt → invocation 退出 → save_memory → SpecialistSettlement → por.manager_tool → _accept`。v6 完整成果从通用观察载荷取，v7 从 `artifact` 读取并验证。两个查询工具从各自的权限匹配收敛到 `memory_source → load_memory → page`。 |
| 12. 退出清理 | v6 的 `invocation → _settle_owned → settle → drain` 改为 `invocation → settle → finish_owned → _drain_tools → drain`。共享取消安全等待，保留独立的未确认退出诊断。 |
| 13. DBOS 恢复 | `_step → restore_tool → _accept` 和 `durable_filter_model_input → por.agent_context` 保留恢复点。本轮更新两处 payload，v7 Executor 只恢复同版 Journal。 |
| 14. 报告审核及交付 | `_accept → require_approved_report → _read_candidate → run_workflow → por.render_report → publish_stage`。Manager 直接用 SDK 的 `ManagerResult`。全文检查读取实际返回的 Markdown 页，逐段对照正文并覆盖当前候选的全部字符。根仍校验证据版本、审核和报告，附实际账本用量。 |
| 15. Finalizer 与失败重试 | 保留 `finalize_workflow → completion_facts → terminal_frames → events_workflow` 和 `apply_retry → retry_execution`。根继续按退出信号确认本地清理，单代次授权使用原生 rewind。 |

## DBOS 恢复及部署

`por.run`、`por.events`、`por.finalize` 继续注册原生 Workflow。根请求、时钟、审批消息和阶段事实保留。非 Agent 模型使用 `por.llm`。研究工具目录使用 `por.manager_catalog`。Manager 原生模型 Step 保存 SDK 响应。业务工具执行无新增恢复点。

| 场景 | 恢复 |
| --- | --- |
| 已提交 Manager 输入窗口 | 重放输入视图与压缩状态。 |
| 已提交 Manager 原生模型 Step | 重放 SDK 响应和结构化最终批准所需信息。 |
| 已提交 Manager Agent Tool | 直接重放完整成果及模型回执。Manager 重建业务状态和可见引用。 |
| 未提交 Manager Agent Tool | 重新执行整个专业 SDK Run。实际再发起的模型和工具独立准入。 |
| 专业 Agent 内部工具 | 与所在专业 Run 一起重执行。 |
| 预算与业务记忆 | 账本由 PostgreSQL 管当前用量。完整成果和原文仍由 `agent_memory` 提供业务读取。 |

`por.manager_tool` 的观察记录持久化字段以及 `por.agent_context` 的字段已变动，因此升级为 `por-manager-v7` / `sdk-manager-v7`。保留 v5、v6、v7 的 `RUN_BUDGET_VERSIONS`。v5、v6 也继续识别为 Manager 和 Report Agent 历史。v4 及更早版本沿用历史投影。切换前用匹配发行版排空旧 Journal，再核对版本和 Schema 后开放新 Run。v7 沿用现有表、键和数据库初始化逻辑。 [部署与回滚](../architecture/dbos-deployment.md#应用版本切换)

## 前三轮残留

| 范围 | 生产源码、配置及文档检查 |
| --- | --- |
| Operations | `web/run_data.py` 中的 `operations` 属于只读历史归档。从旧 Schema 升级时，`domain_schema.py` 探测并移除已退役的 Operations 表和 reconciliation 列。当前社媒路径保留 Apify SDK 状态与数据集读取，以及正常的工具输入校验。 |
| 预算 | `initial_budget`、`budget_delta` 属于历史版本投影。旧 `reservation` 列只见于现有 Schema 升级。当前运行使用 `run_budget` 和物理明细。已审查预测式 Token 准入、报告预留与降级、预算增量序列化和重放。 |
| Session 和上下文 | 当前无应用 Session 检查点、跨调用角色历史、独立 Working Memory、进度工具及 `SUMMARY_`、`HISTORY_`、`SESSION_` 或 `PROGRESS_` 的新写入。MCP 的 Session 对应 SDK 传输，Run API 的 session 标识用于历史归组。网页的 `DEGRADED_SUMMARY_PREFIX` 是 Tavily 单页摘要降级。 |
| 兼容接口与文档 | 运行选择别名和退役引擎拒绝入口继续负责校验。现行 README、AGENTS、执行、工具与部署文档已同步版本和路径。历史迁移文本与前几轮审计保留其记录。 |

## 代码规模

沿用第 03 轮口径。Python 按 `tokenize` 覆盖的非空物理行，排除注释、布局 token 和 AST 识别的 docstring，计入提示词、SQL 和夹具字符串。生产 Python 取 `src/open_deep_research/`，前端取 `frontend/src/` 下 TS、TSX、CSS 非空行。测试包括 `tests/` 的 Python 支持文件。核心 Harness 范围为 `runtime/sdk_context.py`、`tool_executor.py`、`agent_tool.py`、`sdk_runtime.py`、`agent_memory.py`、`tools/memory.py` 和 `tools/manager.py`。物理行通过 `git diff --numstat --no-renames` 统计。

| 范围 | 第 01 轮前 | 第 03 轮后 | 第 04 轮后 | 本轮净变 | 累计净变 | 本轮物理 + / − | 累计物理 + / − |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 项目生产代码 | 26,977 | 25,222 | 25,187 | −35 | −1,790 | 393 / 457 | 1,662 / 3,931 |
| 生产 Python | 19,652 | 17,897 | 17,862 | −35 | −1,790 | 393 / 457 | 1,662 / 3,931 |
| 前端源码 | 7,325 | 7,325 | 7,325 | 0 | 0 | 0 / 0 | 0 / 0 |
| 测试 Python | 25,298 | 24,311 | 24,565 | +254 | −733 | 370 / 82 | 2,789 / 3,682 |
| 核心 Harness | 2,464 | 1,659 | 1,607 | −52 | −857 | 344 / 429 | 676 / 1,672 |
| MCP manifest JSON | 44 | 41 | 41 | 0 | −3 | 0 / 0 | 0 / 3 |

| 生产模块 | 第 01 轮前 | 第 03 轮后 | 第 04 轮后 | 本轮净变 | 累计净变 |
| --- | ---: | ---: | ---: | ---: | ---: |
| `budget.py` | 689 | 353 | 353 | 0 | −336 |
| `llm/generation.py` | 352 | 341 | 344 | +3 | −8 |
| `runtime/sdk_context.py` | 937 | 745 | 718 | −27 | −219 |
| `runtime/tool_executor.py` | 552 | 364 | 346 | −18 | −206 |
| `runtime/agent_tool.py` | 240 | 179 | 179 | 0 | −61 |
| `runtime/sdk_runtime.py` | 188 | 109 | 109 | 0 | −79 |
| `runtime/agent_memory.py` | 114 | 50 | 53 | +3 | −61 |
| `tools/memory.py` | 315 | 100 | 90 | −10 | −225 |
| `tools/manager.py` | 118 | 112 | 112 | 0 | −6 |
| `workflow/execution.py` | 415 | 220 | 232 | +12 | −183 |
| `workflow/manager.py` | 419 | 371 | 371 | 0 | −48 |
| `workflow/dbos_workflow.py` | 693 | 675 | 675 | 0 | −18 |
| `workflow/domain_schema.py` | 238 | 211 | 211 | 0 | −27 |
| `workflow/dbos_config.py` | 88 | 90 | 92 | +2 | +4 |
| `state.py` | 67 | 68 | 68 | 0 | +1 |

## 实际验证

### Ruff 静态检查

`ruff check --select E,F,I --ignore E501` 通过，覆盖生产包、`tests/conftest.py` 和 `tests/test_*.py`。

### Python 编译检查

`compileall -q` 通过，覆盖生产包和修改的 Python 测试。

### Git 差异检查

`git diff --check` 通过。源码核对了三个 Workflow、Manager 模型和工具检查点、请求和阶段事务、审批、Relay、Finalizer 以及旧版本查询入口。

### 定向离线测试

78 项通过，19 个同一竞争用例的重复参数实例未纳入本轮，84 条警告，退出码 0。使用根 `.venv`，禁用 dotenv 和 SDK tracing，启用 pytest socket guard，仅放行本机 asyncio 所需的本地 socket。使用 SDK 脚本模型、账本替身和检查点序列化替身。Windows 的 `pyreadline3` 在解释器退出时输出控制台句柄告警。

覆盖并行专业 Context、SDK 重复回调、未进入调用、同步线程排空、超时与未确认退出、收尾期间拒绝新模型、原异常保留、专业成果先保存后提交、未提交调用重跑、已提交结果重放、L2 可见引用及容量、窗口重放、预算终止、候选全文审核和 v5/v6/v7 版本账本。早期定向执行发现原有普通工具失败测试缺少账本夹具，接入夹具后保留了计费断言并通过。 [SDK Context](../../tests/test_sdk_context.py) · [Manager](../../tests/test_manager_agent.py) · [压缩](../../tests/test_sdk_compaction.py) · [原文与全文审核](../../tests/test_agent_memory.py) · [历史账本](../../tests/test_durable_accounting.py)

## 第 05 轮验收清单

本轮已做源码核查和定向离线验证。下列项目保留给完整验收。

| 类型 | 验收事项 |
| --- | --- |
| 完整离线 | 全量 pytest。覆盖 API、CLI、SSE、审批、澄清、AI 修订、幂等与 Finalizer 契约。 |
| PostgreSQL | 新库初始化、v5/v6 Schema 升级、v5/v6 历史用量与 v7 账本。实测并行硬上限、已结算 Token 软上限、模型与工具计费幂等。 |
| DBOS 和进程恢复 | 实际 Executor 崩溃恢复、提交后的成果复用、未提交的专业调用整体重跑、Manager 窗口恢复、v7 Executor 的旧 Journal 拦截。验证取消、清理超时及同代次授权 rewind。 |
| 模型、MCP、记忆 | 真实模型和 MCP 调用，L1 原文分页访问，L2 摘要和进度质量，角色与成果隔离。核对运行时间、调用成本和并行执行表现。 |
| RAG 和报告 | RAG 回归评测、报告质量、风险和响应方案、完整候选审核及最终交付。 |
| 对照 | 结合真实验收结果比较四轮前后的代码复杂度、调用成本与执行表现。 |

真实 PostgreSQL、DBOS 集成、进程崩溃恢复、真实模型、MCP、RAG 评测、压测和全量 pytest 尚未执行。
