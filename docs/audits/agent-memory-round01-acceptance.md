# 第 01 轮 POR Agent 记忆与上下文压缩验收

2026-11-30，北京时间。合并建议为**修复后建议合并**。本轮发现的持久化和记忆正确性问题已修复并通过回归。真实模型已连续压缩、继承纠错经验、按原文回查并完成交付。场景 C 的年份外推属于已记录的单题内容质量差异。抖音真实取证和私有内部语料仍待验收，PR 保持 Draft，交由人工确认。

## Git 与运行环境

| 项目 | 实际核对 |
| --- | --- |
| 仓库与 PR | `kkaaakk/public_opinion_research`，PR #78 保持 open / Draft，未合并。 |
| main 基线 | `662d0d8934ca8ee64ae9f892194694b0a3fb188c`，本地和 GitHub main 一致。 |
| 验收起点 | `5a79768e40252a9994b04c391ef61b0a8f1aa669`，与验收开始时 GitHub 开发分支及 PR head 一致。 |
| 修复提交 | `1787652c477d7e88a92842efaa018150017ea94d`。最终测试夹具和验收报告在后续提交。最终 SHA 由 PR head 和验收更新给出。 |
| Worktree | 沿用原 `agent-memory-system/Public Opinion Research`，分支为 `codex/agent-memory-system`。验收起点无暂存、未暂存和未跟踪文件。实验数据存在主工作区的忽略目录。 |
| 原 PR 范围 | 起点较 main 为 5 个提交、40 个文件。改动集中于记忆、上下文、预算/审阅、版本及对应测试和文档。未见无关文件。 |
| 锁定依赖 | Python 3.11，OpenAI Agents SDK 0.24.0，DBOS 3.3.0，DBOSRunner 0.3.0，psycopg 3.3.6。按现有锁文件同步。 |
| 执行版本 | `por-manager-v3` / `sdk-manager-v3`。本次修复保留原 Journal Step 名、顺序及工具参数 Schema。 |
| 测试隔离 | 恢复原 `por-memory-round01-postgres-1`，PostgreSQL 17.6，端口仅绑定 `127.0.0.1:15434`。新测试各自创建数据库。既有 smoke 库只读导出。 |

[PR #78](https://github.com/kkaaakk/public_opinion_research/pull/78) · [第 01 轮实现记录](agent-memory-system.md) · [部署与迁移](../architecture/dbos-deployment.md)

## 验收矩阵

| 验收项 | 结果 | 验证方式 | 证据 | 剩余风险 |
| --- | --- | --- | --- | --- |
| 完整离线回归 | 通过 | 关闭 dotenv 与 tracing，使用套接字守卫重跑全量非 integration 测试 | 919 通过，2 项 POSIX 信号测试在 Windows 跳过，178 项 integration 未选。`offline-verified.xml` | Linux CI 仍需运行两个信号用例。 |
| Ruff、编译和 Git 差异 | 通过 | 全量 E/F/I 检查、compileall、累计及暂存差异检查 | 本地命令和发布树一致 | 无新增静态检查失败。 |
| 配置、初始化及 v2 到 v3 升级 | 通过 | 加载正式和 smoke 配置，在一库使用 main 安装 v2，再安装 v3 两次 | `verify-configs.json`、`verify-schema.json`，JSONB 和旧外部账本行已核对 | 旧版未完成 Journal 仍需匹配的旧 Executor。 |
| Session 与角色隔离 | 通过 | SDK Session 契约、同角色继承、同批重复派工、跨角色并行、未提交批次拒绝 | `test_agent_memory.py` 和真实 Journal 受控端到端 | 残留物理行可保留用于诊断，影响空间用量。 |
| Research Progress | 通过 | 角色字段白名单，增、改、删、版本错误、同逻辑调用重放、模型输入注入 | 单元、断点和受控端到端测试 | 多轮模型仍会偶尔传错嵌套参数。 |
| L1 结果引用化 | 通过 | 写入故障注入，逐轮输入原始/引用对比，跨角色与 Run 负例 | `test_level_one_recovers_exact_pg_output_and_preserves_errors_and_recent_turn` 和真实模型实验 | 长结果在不同子调用可重复发出幂等 INSERT，物理行唯一。 |
| L2 自由摘要与窗口 | 通过 | 源码、失败/扩展重试/前缀验证、真实模型多轮累计 | `test_sdk_compaction.py`、真实压缩数据 | 保留最近轮次和系统指令的成本受主题与阈值影响。 |
| L3 原文与权限 | 通过 | 真实 ToolExecutor、已保留 SDK 历史、孤儿行负例及关键词回链 | `reference-negative.log`、`reference-retest.xml`、受控端到端 | 超大还原请求仍受分页、32 次上限与窗口检查约束。 |
| 报告产物、分页与批准 | 通过 | 受控和真实报告落库、对同一版本的候选读取，核对旧候选隔离和批准门禁 | 真实旧 smoke、E 与报告失败恢复测试 | 真实模型可能花额外轮次修正参数或修订正文。 |
| PostgreSQL 和真实 DBOS 恢复 | 通过 | 持久化前后故障、进程重启、复用已提交模型/专业 Step、终态重放 | 45 通过，1 项非 integration 未选。`journal-delivered.xml` | PostgreSQL 与 provider 的 ack 边界仍有可计费重试。 |
| 受控端到端 | 通过 | 原生 SDK、真实 PostgreSQL / DBOS、受控模型与工具 | `test_research_progress_compaction_followup_report_and_native_replay` 的 XML 属性和重放快照 | 受控结果只证明链路合同。 |
| A 真实模型长历史压缩与交付 | 通过 | DeepSeek、火山方舟、真实 DBOS、生产 Harness、受控取证和验收调度 | 见场景 A 与逐轮数据 | 自由取证和 Manager 决策共同运行时的稳定性待后续评测。 |
| B 真实模型纠错后复用 | 通过 | 对照实际工具入参、物理调用序列与摘要输入 | 见场景 B | 单题、单工具参数形式。 |
| C 早期反证与报告 | 部分通过 | 从已压缩区恢复原文，核对事实、未经确认的传言和已交付报告 | 见场景 C | 报告把原文未给出的年份写成了已核实。 |
| D Apify 与真实抖音 | 部分通过 | MCP 工具发现、真实调用和保护账本，随后通过只读 API 核对 | Run `4a31179a89714830bc310e81dd86cdff` | Actor 无回执，真实数据集、引用化、补研和交付未验证。 |
| E Internal Knowledge | 部分通过 | 公开演示内规的真实生产工具、检索、进度、产物与报告，真实模型 | Run `8f4f36a718834b4d9bad0868822c70b3` | 本机已有索引和私有语料未验证，查询改写降级。 |
| 账本、额度与受保护操作 | 通过 | 并发准入、收据 ACK 丢失、报告预留、重放与不可确认外部效果 | 真实 Journal 测试，A 预算终止，D 保护中断 | 实际产品费用还取决于任务和模型行为。 |
| 冻结 RAG 数据和检索策略 | 通过 | 比较正式 test/tool 与 test/pipeline 指纹并核对文件差异 | `verify-fingerprints.json` | 本轮未开展正式 120 题效果重评。 |

原 918 个离线通过项全部保留。新增一个摘要失败后历史扩大才能重试的测试，离线通过项增至 919。Session、悬空工具原文、精确回链等断言添加在已有 integration 用例。原 16 项 PostgreSQL 套件扩大到 45 项，复跑了进程、回执、报告和迁移合同。

受控端到端使用真实 SDK 与原生 Journal，记录 28 次脚本模型调用，其中摘要 8 次，外部工具 4 次，内部工具 10 次。累计脚本计量 253 Input / 103 Output Token。得到 5 个 Session 批次。Manager 峰值本地估算 3,424 Token。完成后重放未增加模型调用，记忆和外部工具调用快照一致。 [受控端到端与断点测试](../../tests/test_agent_memory.py)

## 问题与修复

| 等级 | 根因与可复现证据 | 模块与实际修复 | 回归与剩余风险 |
| --- | --- | --- | --- |
| P0 | 隔离库存在已写原文时，同 Run 同角色的新尝试以已知引用调用原文工具，能读到从未被该尝试继承的结果。`l3-negative.log` 实际返回正文。 | `tools/memory.py` 校验当前 Runner 的原始历史存在匹配工具名、参数、调用 ID 和完整结果的配对，再返回分页。 | ToolExecutor 负例拒绝物理孤儿行，正例按相同引用返回指定区间。行本身继续保留。 |
| P1 | `JournalSession.pop_item()`、`clear_session()` 只处理待提交尾部，继承视图违反 SDK 契约。`regressions-negative.xml` 记录失败。 | `runtime/agent_memory.py` 对调用级 Session 视图执行弹出或清空。原 PostgreSQL 批次和其他调用继续从 Journal 已接受引用加载。 | 已提交原文不被变更，SDK 本地视图和跨角色/Run 负例通过。 |
| P1 | 一次摘要失败只记当前覆盖起点，后续有更多闭合轮次也不再尝试。负向测试在历史扩大时仍只有一次调用。 | `runtime/sdk_context.py` 按本次尝试的覆盖终点抑制重复调用。相同历史继续使用原窗口，覆盖范围扩大后可尝试。 | 一次失败、相同窗口零附加请求、再增加一轮后复用新摘要的回归通过。 |
| P1 | 真实摘要保留了早期反证内容，丢弃了完整 `TOOL_` 引用。早期实验随后出现大量历史查找和错页。 | `tools/memory.py` 从原始工具调用配对推导引用，仅查询已存引用的存在性。关键词预览显示邻近原文和原文偏移。`runtime/sdk_context.py` 在摘要中附原始覆盖位置。 | `reference-negative.log` 复现缺少链接。新的 PostgreSQL 回归从正文尾部恢复精确引用。模型摘要仍可省略具体 ID，原文可用稳定索引恢复。 |
| P2 | L1 汇总缺少完整窗口前后估算，L2 一轮多次压缩时曾重复使用同一个原始起值。部分短结果的预览可能不降低本地估算。 | `runtime/sdk_context.py` 按实际估算收益决定 L1 持久化，并逐次记录 L1/L2 前后值。未改变生产阈值。 | 历史记录的 L1/L2 计数需按运行版本解释。 |
| P2 | 旧 smoke 的报告派工连续因参数与首稿 feedback 错误失败两轮。较长报告和角色循环使后续输入反复涨大。 | 保持审阅能力及原有准入。记录真实重复请求、页成本、过紧阈值和实验指令归因。 | 第 02 轮再比较阈值、报告策略和成本。 |
| P2 | C 的原始签署通知只给月日。受控 Brief 提供了当前研究时间 2026-11-30，摘要与交付文本在处理时间线时补成了 2026 年。 | 保留原文、报告和逐轮数据。原文仍可依引用核对，报告仍区分 716 台签署记录和 1,460 台未核实声明。 | 已交付的年份归因不够严谨。单题观测无法证明是摘要专有回归。 |
| P2 | 干净锁定环境未安装 Milvus Lite，E 首次查询得到 `ConnectionConfigException`。 | 使用前次已保存的 Milvus Lite 3.2.2 和 PyArrow 21.0.0，只在 E 进程加载。语料取自 3 个公开 Git 对象，索引单独建立。 | 运行环境仍需安装可用后端。生产依赖、配置和索引未动。 |
| P3 | 故障回归夹具的报告轮次、等待席位、规划 Journal、审批、历史账本 SQL 或 schema 清单与当前架构不一致。部分进程失败在未修改的 main 上已复现。 | 改用真实根 Workflow journal、审批后重开、明确账本列、严格模型/工具回执计数及当前候选全页验证。 | 保留原行为断言，另验证旧工具行、同角色禁止并发和 PostgreSQL JSONB。 |

## 持久化、预算与报告审计

- **物理存储、原生提交和可见窗口。** `agent_memory` 保存按 Run、角色和引用隔离的 JSONB。专业角色 Session 仅由已提交的 `por.manager_tool` 在 Manager 汇合时接受。Manager 自己的批次由 `por.agent_session` 提交。模型输入钩子从 SDK 原始输入生成副本，原始 Session 和 SDK 历史供后续校验。L3 只依据当前或已继承 SDK 原历史读取，错误原文和原始工具参数持续可查。
- **更新和重放边界。** Patch 用任务标识、模型轮次、前一版本引用和结构化增量组成稳定标识，保留版本检查和 JSON 字段/条目/总量上限。Manager 恢复 `por.agent_context` 的已提交输入窗口与摘要用量，原生 `_model_call_step` 已提交会重放。专业 Agent 的父 Step 未提交时重新进入原生 Runner，有效物理请求照实记账。RunState 仍以 Brief、证据、Review、报告和批准为业务权威。
- **完整模型窗口。** Instructions 和工具/输出 Schema 参与估算。用户任务、Research Progress、History Summary 和最近闭合的原始轮次按 SDK 输入组合。摘要的覆盖终点及前缀哈希均必须匹配。自由摘要基于上一版与新增完整片段，失败或收益不足时保留可容纳的原历史。仍超限时在请求发出前终止。副本中的摘要和引用不会写入 Session 原文。
- **故障剪切。** 本轮验证 Session 写入前后、Progress 写入前后、TOOL 原文写入前后、摘要调用前和供应商已返回后的写入前后、已提交模型和工具或专业结算、独立 Executor 被终止后重启，以及已完成 Run 的重放。数据库写入摘要后但 Journal 未提交时，同一前缀摘要可复用。供应商已返回、结果尚未可靠保存时允许再次请求，记两次实际尝试。受保护工具无可靠收据时中断，已有 Actor ID 时只读查回。该语义保留不确定状态。
- **额度。** 内部记忆工具经 ToolManager、ToolExecutor 和物理账本，每个调用最多 32 个内存工具请求，免占外部搜索额度。摘要准入时多保留一次业务模型调用，调用退出后释放。Report 具备带工具轮次和正文的独立预留，准入不足时可以在已有材料上直接起草。Manager 分页阅读与批准保留两次调用。测试确认并行准入不能超卖，收据失败/重送不重复执行 provider 或外部工具。
- **交付门禁。** SDK `custom_output_extractor` 提供短回执与产物 ID。专业角色的完整结构化产物和 Markdown 沿用原 Step 结算。报告只有当前证据版本、Review、候选 ID 和 Markdown 页覆盖同时有效才允许批准，修订后重新计当前候选的页。旧 smoke 的三页在同一批读取，偏移 0、12,000、24,000，各一次。没有移除人工可审的报告正文。

相关源码 [Session](../../src/open_deep_research/runtime/agent_memory.py) · [Context Harness](../../src/open_deep_research/runtime/sdk_context.py) · [Agent Tool](../../src/open_deep_research/runtime/agent_tool.py) · [SDK 预算](../../src/open_deep_research/runtime/sdk_runtime.py) · [Manager](../../src/open_deep_research/workflow/manager.py)

## 真实模型与业务场景

### A　长历史压缩与交付

Run `5e38f78a7c9749908ce7dd994cf01091` 使用真实 DeepSeek 执行 Plan、Public Signal 和 Report，真实火山方舟生成摘要。Manager 的派工和批准由受控模型安排，完整经过原生 SDK、`por.run`、生产 Context Harness、PostgreSQL、DBOS Journal 和交付门禁。取证服务为受控替身，报告内容由真实模型生成。全真实 Manager 链路另在 E 和原 smoke 验证。A 的自由 Manager 尝试出现结构化输出错误及受控预算停止，其日志保留。

这个实验的独立配置为 40,000 Token 安全窗口、L1 0.10、L2 0.15、保留一个完整近期模型轮次，物理模型调用上限为 60。终态 `completed / settled / events_complete=true`，448.50 秒。候选正文 12,183 字符，Manager 分页读取偏移 0 和 12,000 各一次。最终报告 12,441 字符。Report 四次派工，三次因模型输出校验或轮次到顶未产生候选。报告工具反复读取研究产物明显推高成本。

| 指标 | 实测 |
| --- | --- |
| 真实模型 Usage | 51 次真实请求，319,301 Input / 66,546 Output，共 385,847 Token。Run 账本另含 8 个受控 Manager 回执，每个 1 Input / 1 Output。 |
| L1 | 3 个输入窗口执行引用化，3 个唯一原文引用。 |
| L2 | 21 个真实摘要请求，20 次采用。另有一个候选摘要因收益不足拒绝。摘要实际 Input 130,104，Output 13,505，缓存命中 10,720，公开单价估算约 ¥0.0513。 |
| 进度大小 | Public Signal 3 个物理版本，最大 1,764 字符 / 445 本地估算 Token。Report 6 个物理版本，最大 2,655 字符 / 668 本地估算 Token。 |
| 摘要大小 | Public Signal 最大 1,464 字符 / 370 本地估算 Token，已继承摘要版本到 v8，覆盖前 31 个 SDK 原始条目。Report 最大 1,491 字符 / 377 本地估算 Token，跨尝试最大覆盖 28 条。Manager 最大 904 字符 / 230 本地估算 Token，覆盖 13 条。 |
| 实际模型输入 | 29 次真实 SDK 角色请求，18 次同时注入 Progress 和 Summary。每个块同一输入最多一次，峰值本地估算 9,227 Token。受控端到端逐条核对最近闭合轮次。 |
| L3 | 5 次历史读取成功，1 次原文读取成功、1 次拒绝，15 次产物/正文读取成功。5 次受控取证调用包含 1 次预期参数错误。 |

每次采用的压缩如下。压缩前后为本地**完整输入窗口**估算。覆盖数量为从原始历史开头起的 SDK 条目数量，L1 只替换合格结果。

| 角色和调用 | 模型轮 | 级别 | 输入估算前 → 后 | 摘要版本 | 覆盖条目 |
| --- | ---: | --- | ---: | ---: | ---: |
| Public 取证 | 4 | L1 | 7,983 → 5,109 | — | — |
| Public 取证 | 4 | L2 | 5,109 → 4,773 | 1 | 7 |
| Public 取证 | 5 | L2 | 6,842 → 6,397 | 2 | 10 |
| Public 取证 | 6 | L1 | 8,462 → 6,717 | — | — |
| Public 取证 | 6 | L2 | 6,717 → 6,439 | 3 | 13 |
| Public 取证 | 7 | L1 | 8,288 → 6,562 | — | — |
| Public 取证 | 7 | L2 | 6,562 → 6,240 | 4 | 16 |
| Public 补研 | 1 | L2 | 6,949 → 5,217 | 5 | 19 |
| Public 补研 | 2 | L2 | 6,827 → 6,373 | 6 | 20 |
| Public 补研 | 3 | L2 | 7,440 → 5,794 | 7 | 26 |
| Public 补研 | 4 | L2 | 7,248 → 6,242 | 8 | 31 |
| Report 第 1 次 | 3 | L2 | 9,851 → 9,227 | 1 | 6 |
| Report 第 2 次 | 3 | L2 | 7,540 → 5,016 | 1 | 11 |
| Report 第 2 次 | 4 | L2 | 5,869 → 4,544 | 2 | 16 |
| Report 第 2 次 | 5 | L2 | 5,440 → 4,646 | 3 | 19 |
| Report 第 2 次 | 6 | L2 | 5,404 → 4,433 | 4 | 22 |
| Report 第 2 次 | 7 | L2 | 5,309 → 4,661 | 5 | 25 |
| Report 第 2 次 | 8 | L2 | 5,416 → 4,566 | 6 | 28 |
| Manager | 5 | L2 | 4,842 → 3,786 | 1 | 7 |
| Report 第 3 次 | 3 | L2 | 8,528 → 7,917 | 1 | 7 |
| Report 第 3 次 | 4 | L2 | 9,237 → 5,367 | 2 | 10 |
| Report 第 4 次 | 3 | L2 | 8,745 → 6,946 | 1 | 6 |
| Manager | 8 | L2 | 8,207 → 7,351 | 2 | 13 |

原始逐轮证据为 `abc-real-specialists-release.json` 和 `abc-success-db.json`。其他实验记录包括约束较松的 Run `f6b3d650ed184210bc28bd398980bf52`，真实 50 次模型、20 次采用摘要，耗尽研究额度后安全退出。另一个全真实模型 Run `d941a56c96ab45db91a9fac261c26bf8` 有 49 个物理模型请求、6 次 L1、17 次采用摘要，因最终结构化输出失败停在 Manager。两次均未交付。

### B　纠错后的实际工具调用

实际调用依次为 `recall_register(region=AA, page=notice)` 失败、`recall_register(region=E17-CN-SH-6H, page=notice)` 成功、两次独立索引、同角色补研第一次请求 `recall_register(region=E17-CN-SH-6H, page=followup)` 成功。模型发起补研时，规范值出现在 v5 摘要，当前输入其余部分未包含该值。真实模型没有再次尝试 AA。后续以 `get_history(message_ref=…)` 取回 `REGION_ALIAS_REJECTED` 与错误说明。

### C　早期反证与原文

首轮的签署记录在 12,202 字符工具返回的尾部，前 480 字符预览不含该反证。真实补研从 v5 摘要识别 `RX-0318-716`，用 `get_history(keyword=…)` 找到完整 `TOOL_` 引用，再以 offset 11,894 / limit 480 取回 308 字符原文。最终报告区分 3 月 18 日、716 台的签署记录与未核实的 5 月首次交接、1,460 台及全量规模。报告将签署日期表述为已核实的 2026-03-18。原始通知只记月日，2026 是 Brief 的当前研究时间，年份归因未通过。

### D　真实抖音与 Apify MCP

真实凭据连接到已配置的 hosted MCP，Manager 调用的 Public Signal 看到了抖音专用 Actor 工具。唯一一次受保护的启动调用进入账本，运行结论为 `interrupted`，操作为 `unknown` 且无 Actor Run ID。按原设计停止执行。同一 Actor 在对应时间窗的只读 REST 查询返回 HTTP 200，未找到可绑定的记录，无法证实是否执行或收费。实际 Run 还进行了一次 Tavily 搜索。只核对了插件/资源发现和真实启动尝试，运行记录没有 `load_skill` 成功调用，也没有真实数据集、数据集引用化、原文恢复或报告交付。没有再次打 Actor。

证据为 `d-evidence-db.json`、`d-douyin.log` 和 `d-apify-reconciliation.json)。[Actor 运行列表 API](https://docs.apify.com/api/v2/actors-runs-get)

### E　真实内部知识工具与公开语料

使用 GitHub main 的三个公开凌舟 V09 文本，创建独立 Milvus 索引。真实混合检索返回现行 v3 和车主沟通材料。报告把未召回的归档 v2 正文和版本差异列为缺口。Internal Knowledge 维护进度并产生可用证据。Manager 和 Report 分别读取完整的同一内部产物。Manager 读取报告后交付。终态 `completed / settled / events_complete=true`，120.33 秒，13 次真实模型请求，Input 63,903 / Output 16,665，2 次检索，报告 8,741 字符。两次真实查询改写因供应商输出截断退回原查询。未改变任何检索策略。

自动审批拦截了本机已有索引试验，原因是索引的检索片段可能包含私有数据并被发送给外部模型。这部分仍待对实际语料及发送目的地授权。公开语料实验验证了真实工具、索引、模型和持久链路。跨角色原始内容权限使用负向 PostgreSQL 合同测试确认。证据为 `e-public-verified.json`、`e-verified-db.json` 和对应 Markdown。

## 成本初查

第 01 轮真实 smoke 总耗时 290.06 秒，输出 26,279 字符，31 个物理模型调用，1 次外部检索。打开留存数据库的只读账本与事件，按 SDK 成功响应和物理计费差额归因。

| 角色或类型 | 调用 | 实际 Input Token | 实际 Output Token |
| --- | ---: | ---: | ---: |
| Manager | 8 | 107,215 | 10,268 |
| Public Signal | 10 | 140,273 | 11,463 |
| Internal Knowledge | 0 | 0 | 0 |
| Report | 4 | 62,179 | 18,769 |
| Plan / Brief | 1 | 664 | 719 |
| History Summary | 0 | 0 | 0 |
| Tavily 内部页面整理 | 8 | 22,319 | 3,288 |
| 合计 | 31 | 332,650 | 44,507 |

Public Signal 的第二次调用用 3 次模型请求读取 67,867 Input Token。那次 smoke 没达到压缩阈值。Manager 读取一次 5,553 字符的研究正文。报告 25,943 字符的三页无重复页，读取后 Manager 输入估算由 11,834 升至 19,200。Report 占全部输出约 42%。两次无效报告派工和尝试补研时的搜索预算拒绝额外消耗轮次。记忆注入的逐轮观测与受控重放确认每种块在单个模型输入最多各一次。低测试阈值使摘要容易被短期历史触发。它适合机制验收，生产设置仍为 L1 0.60、L2 0.80、保留 3 个近期轮次。

| A 的角色或类型 | 请求 | 实际 Input Token | 实际 Output Token |
| --- | ---: | ---: | ---: |
| Plan / Brief | 1 | 862 | 921 |
| Public Signal | 11 | 67,246 | 4,577 |
| Internal Knowledge | 0 | 0 | 0 |
| Report | 18 | 121,089 | 47,543 |
| History Summary | 21 | 130,104 | 13,505 |
| 其他辅助模型 | 0 | 0 | 0 |
| 供应商合计 | 51 | 319,301 | 66,546 |
| Manager 受控回执 | 8 | 8（测试） | 8（测试） |

真实实验区分供应商 Usage 和本地窗口估算。摘要费用按火山方舟当日非音频在线公开单价计算，A 的单次摘要输入在 32K 档时采用 ¥0.20 / 百万非缓存输入、¥0.04 / 百万缓存命中、¥2.00 / 百万输出。实际账单、折扣、缓存储存和不可确认请求的供应商用量未取。 [火山方舟模型价格](https://docs.volcengine.com/docs/ark/model-pricing?lang=zh)

## 工程复杂度和 RAG 边界

使用第 01 轮原有 tokenize/AST 脚本，同一模块集合与分支口径。

| 统计 | main | 第 01 轮提交 | 验收修复后 | 本次变化 |
| --- | ---: | ---: | ---: | ---: |
| 生产 Python 有效行 | 18,854 | 19,574 | 19,635 | +61 |
| 生产模块 | 89 | 91 | 91 | 0 |
| 生产分支点 | 3,153 | 3,357 | 3,386 | +29 |
| Manager 主链有效行 | 5,198 | 5,895 | 5,956 | +61 |
| Manager 主链分支点 | 868 | 1,067 | 1,096 | +29 |
| Context Harness 有效行 | 785 | 1,073 | 1,098 | +25 |
| Context Harness 分支点 | 144 | 249 | 253 | +4 |

修复集中在现有三份生产模块，无新框架、角色、工具、依赖或 schema。复用同一个压缩入口并在无替换时避免第二次渲染和估算。精准引用搜索只对本页候选做一次仅含引用的查询。仍需扫 SDK 原历史以找到闭合轮次和校验哈希。跨子调用可能再次尝试幂等写入。未见第二条活动压缩路径。未引入角色独立调度或额外专业 Agent Journal Step。

本轮冻结 dataset-v1 的 SHA-256 为 `b0017ecb387d3ba9ef918e1f05096e9211fde3d7352211467aeeab86b910f82d`。main 与修复版 test/tool 指纹均为 `fd0a67ec93a15f18f34d865429105778dab16eaba93d56a3997a51f526097ec5`，test/pipeline 均为 `c5313cad2288550eb598b68f2873e1c0493e92436c34d14b9ac2df35d60cc79e`。真实内部实验的公开演示语料属于单独的业务验证。 [冻结评测记录](../evaluation/rag-retrieval-test-records.md)

## 部署与复现

先暂停 v2 新请求，再由匹配的 v2 Executor 处理排队、交互、重试与取消。盘点后备份同一时点的 `por_dbos` 和 `por_domain`，使用 v3 `--initialize-only` 升级。确认 `agent_memory.value` 为 JSONB、既有工具回执 `internal=false`，再开放 v3 API 与 Executor。回滚时先停止新准入，由各自版本执行已经接纳的 Journal。两代历史均保留可读。 [迁移命令与版本说明](../architecture/dbos-deployment.md)

离线和 PostgreSQL 测试在原 Worktree 的根 `.venv` 下运行。PostgreSQL 夹具为每个用例建立新的回环数据库。Windows 下 Ruff 文件清单按 PowerShell 展开。

~~~powershell
uv sync --extra dev --locked --python 3.11
$env:PYTHON_DOTENV_DISABLED='1'
$env:OPENAI_AGENTS_DISABLE_TRACING='1'
.venv/Scripts/python.exe -m pytest --disable-socket --allow-unix-socket --allow-hosts=127.0.0.1,::1
.venv/Scripts/python.exe -m pytest -m integration --disable-socket --allow-unix-socket --allow-hosts=127.0.0.1,::1 tests/test_agent_memory.py tests/test_domain_schema_upgrade.py tests/test_dbosrunner.py tests/test_dbos_process.py tests/test_dbosrunner_receipts.py tests/test_dbosrunner_report.py tests/test_dbosrunner_migration.py
.venv/Scripts/python.exe -m ruff check --select E,F,I --ignore E501 src/open_deep_research tests/conftest.py (Get-ChildItem tests/test_*.py | ForEach-Object { $_.FullName })
.venv/Scripts/python.exe -m compileall -q src/open_deep_research tests
git diff --check 662d0d8934ca8ee64ae9f892194694b0a3fb188c...HEAD
~~~

旧证据 `.tmp/agent-memory-round01-metrics.json`、`.tmp/agent-memory-live-smoke.log`、`.tmp/agent-memory-acceptance.xml` 原样保留。本次逐轮实验 JSON、模型 Usage、报告、测试 XML、验收脚本、配置快照和失败日志保存在主工作区的 `.tmp/agent-memory-acceptance-rerun/`，汇总可从 `round02-index.json` 开始复用。生产数据库未参与。PR 保持 Draft，等待人工确认。
