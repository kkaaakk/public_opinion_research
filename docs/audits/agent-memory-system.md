# 第 01 轮 Agent 记忆与上下文压缩

2026-11-30。正式仓库为 [public_opinion_research](https://github.com/kkaaakk/public_opinion_research)。基线 `662d0d8934ca8ee64ae9f892194694b0a3fb188c` 同时是本地 main、当时 GitHub main 和 PR #77 的合并提交。新版执行与 SDK Runtime 分别标记为 `por-manager-v3` 和 `sdk-manager-v3`。 [PR #77](https://github.com/kkaaakk/public_opinion_research/pull/77) · [执行架构](../architecture/agent-loop.md) · [迁移与部署](../architecture/dbos-deployment.md)

## 架构与 SDK 验证

PR #77 已有 Manager 的 DBOSRunner、三个专业角色的原生 Agent Tool、SDK 调用内历史、原子用量账本和完整产物的 Step 结算。本轮在原生 `Agent.as_tool()` 装配调用级 Session，通过 `custom_output_extractor` 返回简洁摘要，并在 `RunConfig.call_model_input_filter` 处理 Session 和当前 Runner 的同一份模型输入。DBOSRunner 把 Session 参数传给 Runner，并继续给 Manager 每轮响应分配原生 `_model_call_step`。 [Agents SDK Session](https://openai.github.io/openai-agents-python/sessions/) · [锁定版 Agent.as_tool](https://github.com/openai/openai-agents-python/blob/v0.24.0/src/agents/agent.py) · [锁定版 Session 写入逻辑](https://github.com/openai/openai-agents-python/blob/v0.24.0/src/agents/run_internal/session_persistence.py)

在 PostgreSQL 上使用原生 SQLAlchemySession 和 DBOSRunner 验证时，首轮模型调用前已写入用户任务，首轮结束后已保存工具调用及其结果。第二轮开始前中断，Session 有 3 条消息。重放时首个模型窗口从 1 条变成 4 条，原输入与上一轮结果被再次作为历史送入。恢复到完成后 Session 有 7 条消息，其中原任务出现 2 次，物理模型请求总计 2 次。该实验固定了 SDK 0.24.0、DBOS 3.3.0、DBOSRunner 0.3.0。在 Windows 上，原生 SQLAlchemySession 使用 psycopg 异步连接的探针采用 Selector loop。

实现使用 SDK 的 `SessionABC`。SDK 每次追加写入调用级缓冲区，专业 Agent 通过校验后先向既有 PostgreSQL 保存不可变批次。`por.manager_tool` 提交批次引用，Manager 在并行汇合点接受引用。重放可以复用已结算批次，未提交的子 Agent 从同一个已知历史前沿重新进入 Runner。Manager 的 Session 在最终建议通过业务门禁后由 `por.agent_session` 提交。当前根只有一次逻辑 Manager 调用。同一 Manager 工具批次只接受每种专业角色的一次派工，独立的角色照常并行。

| 组件 | 当前职责 |
| --- | --- |
| DBOS Journal | 决定执行位置、最后可见的角色记忆和完整产物。Manager 的 `por.agent_context` 按模型轮次重放输入窗口、摘要状态和摘要用量。 |
| Agent Session | `run_id:role` 内的 SDK 任务、原始消息和工具结果。已引用化的工具结果、完整产物与 Session 批次均有稳定引用。 |
| Research Progress | 各角色的 PostgreSQL JSONB 进度。Patch 以版本、逻辑调用和前一版本引用为依据。只在 SDK 汇合后应用成功的 Patch。 |
| History Summary | 逐段汇总已关闭的模型轮次。检查点含文本、版本、覆盖位置和原始前缀哈希。摘要及原始片段一起写入。 |
| Artifact Memory | 完整产物沿用专业 Step 及现有发布渠道。较早的长工具输出在引用化前写入同一个 JSONB 表。 |
| RunState | 获批 Brief、已接受证据、证据版本、Review、当前报告和批准结果。 |
| Budget Ledger | 实际请求与 Token，以及经过准入的工具、搜索和保护操作。内部记录使用 `tool_calls.internal` 标记。 |

Research Progress 使用一个共享合并机制。公开与内部取证角色记录发现、引用、矛盾、不确定性、失败尝试和下一步。Manager 加入决策、覆盖缺口、Review 和候选引用。Report 使用章节、引文检查、风险、应对动作和修订备注，因为它需要依据已接受证据完成报告。角色以 SDK Context 为准。Patch 可替换、追加和删除字段，并校验字段类型、长度、总大小和版本。

## 上下文与交付

1. Harness 按 SDK 模型轮次识别历史，读取当前任务、可见进度、已提交摘要和最近完整轮次。模型上下文估算纳入 Instructions、工具和输出 Schema，并预留输出与协议开销。
2. 达到 60% 时，较早的大型成功工具输出先保存原文，再替换为可查的 ID、工具名、状态、预览与来源。工具参数、调用与返回配对仍在，错误和最近轮次保留原文。
3. 引用化后达到 80% 时，摘要使用上一版文本和新增的完整历史片段。摘要保存后才推进覆盖位置。预算不足或摘要失败时使用仍可容纳的原始窗口。无法容纳时在发送前受控终止。
4. `get_history` 读取本角色当前及已提交的历史，可按位置、关键词或消息 ID 查回。`get_tool_result` 分页恢复本角色原始工具结果。`get_research_result` 分页读取当前 Run 已接收的产物。Manager 和 Report 可读取全部已接收产物，Internal Knowledge 可读取公开及内部证据，Public Signal 读取自己的产物。
5. Manager 先看到短收据和引用。报告正文仍由原 Step 保存。Manager 读取当前候选的所有 Markdown 页，通过现有证据版本、Review 和最终结构检查后才交付。读取正文与最终批准各预留一次 Manager 调用。报告角色的带工具推理还保留正文生成一次，准入未通过时以已有证据直接生成正文。

五个内部工具沿用 `@business_tool`、ToolManager 和 ToolExecutor。工具读取和进度更新记录实际调用，免占外部工具及搜索额度。同一 Agent 调用最多执行 32 个内部记忆工具调用。摘要通过现有模型账本准入，保护下一轮研究和交付。已接纳但没有提交的物理模型调用按实际用量记录。历史裁剪对 SDK 原始历史和 DBOS Journal 均为只读。

## 工程复杂度

统计生产 Python 的有效代码行，排除空行、注释、布局 token 和 AST 确认的 docstring。分支点统计条件、循环、异常分支、match 分支、逻辑短路和推导式。Manager 主链范围含配置、State、预算、根 Workflow、计划、交付、Agent Tool、Harness、工具执行及新增记忆代码。

| 范围 | 基线 | 本轮 |
| --- | ---: | ---: |
| 后端生产 Python 有效行 / 模块 | 18,854 / 89 | 19,574 / 91 |
| 后端生产 Python 分支点 | 3,153 | 3,357 |
| Manager 主链有效行 / 分支点 | 5,198 / 868 | 5,895 / 1,067 |
| Context Harness 有效行 / 分支点 | 785 / 144 | 1,073 / 249 |
| 新增文件 / 删除文件 | 0 / 0 | 4 / 0 |
| 新增数据库表 / 业务工具 | 0 / 0 | 1 / 5 |

两个新增生产模块分别承载角色记忆持久化与 SDK Session，以及五个业务工具。另有一个回归测试文件和本记录。既有 `runtime/compaction.py` 继续生成滚动摘要，原来只在单次调用内工作的裁剪及重复配置已替换。依赖和锁定版本沿用 PR #77。

## 验证与记录

~~~powershell
uv sync --extra dev --locked --python 3.11
$env:PYTHON_DOTENV_DISABLED='1'
$env:OPENAI_AGENTS_DISABLE_TRACING='1'
.venv/Scripts/python.exe -m pytest --disable-socket --allow-unix-socket --allow-hosts=127.0.0.1,::1 -q --tb=short --disable-warnings -r fs
.venv/Scripts/python.exe -m pytest -m integration --disable-socket --allow-unix-socket --allow-hosts=127.0.0.1,::1 -q tests/test_agent_memory.py tests/test_domain_schema_upgrade.py tests/test_dbosrunner.py
.venv/Scripts/python.exe -m ruff check --select E,F,I --ignore E501 src/open_deep_research tests/conftest.py (Get-ChildItem tests/test_*.py | ForEach-Object { $_.FullName })
.venv/Scripts/python.exe -m compileall -q src/open_deep_research tests
git diff --check
~~~

**离线回归。** 基线 915 通过、1 失败、2 跳过、166 未选。失败项是 Windows 沙箱阻止终止测试子进程，解除该限制后定向复跑通过。最终全量为 918 通过、0 失败、2 跳过、178 未选。两个跳过项需要 POSIX 信号。锁定依赖安装、Ruff、Python 编译及 Git 差异检查通过。基线阶段现有 Plan 和 Report 受控采样各两次，每次为 7 输入、3 输出 Token。

**PostgreSQL 与真实 Journal。** 16 通过、0 失败、1 未选。覆盖同一逻辑 Session 去重、Run 与角色隔离、L1 原文及错误、L2 新增范围、L3 读取、SQL schema 升级和 SDK 进程重启。在真实 PostgreSQL 的 Journal 中注入 Session、Patch、原始工具结果和摘要写入切点故障。在独立 Executor 进程终止并重启的用例中验证已提交模型、工具及摘要预算恢复。

**受控端到端。** 真实 SDK、PostgreSQL 与生产 `por.run` 从入队、Brief 审批运行到报告交付。公开和内部 Agent 并行，补研继续使用已验证的参数，并从旧工具输出查回反面证据。共 28 次模型响应，其中 8 次为摘要，记录 5 个 Session 批次、4 次外部工具和 10 次内部工具。Manager 输入估算峰值为 3,400 Token。脚本模型回执写入 253 输入和 103 输出 Token。完成后重放，模型调用、工具调用及记忆行保持一致。

**真实模型 smoke。** 使用 DeepSeek、火山引擎、Tavily、PostgreSQL 与 DBOS 核验 NHTSA 25V-002。Run `40e40eb09c7b43fc829fbef67d4af596` 完成 Brief 审批、公开补研、Manager 分页审核和最终交付，终态为 `completed / settled / events_complete=true`。耗时 290.06 秒，31 次模型、1 次外部搜索，332,650 输入和 44,507 输出 Token。共有 4 个 Session 批次，6 个真实进度版本，交付 26,279 字符。该窄题的上下文未触发滚动摘要。早期运行分别发现 smoke 输出预留不足、宽题研究耗尽轮次、模型把预期版本放在 Patch 外、以及报告工具轮次占用正文额度。对应检查、参数纠错和原子预留已加入最终回归。 [NHTSA 官方来源](https://static.nhtsa.gov/odi/rcl/2025/RCLRPT-25V002-6930.PDF)

冻结 dataset-v1 的摘要为 `b0017ecb387d3ba9ef918e1f05096e9211fde3d7352211467aeeab86b910f82d`。RAG test/tool 前后指纹均为 `fd0a67ec93a15f18f34d865429105778dab16eaba93d56a3997a51f526097ec5`。全量正式 RAG 没有运行对应题集，Agent 补研、进度与上下文覆盖由独立的业务链路验收。[RAG 记录](../evaluation/rag-retrieval-test-records.md)

保存工作树外的本地日志、模型和 Token 统计、真实 Journal 探针、受控摘要计数、smoke 结果及失败阶段。真实工具与模型只覆盖窄公开主题，真实内部知识、Apify、社媒和多任务摘要质量留待后续验收。上下文是基于现有近似计数的安全工作窗口，跨模型的实际 tokenizer 差异和多轮摘要质量属于后续效果评测。DBOS 恢复切点恰落在摘要 provider 返回后、PostgreSQL 写入前时，尚未保存的摘要会据实重新生成一次。写入成功后的相同覆盖范围复用原摘要。
