# POR Spike 01 — Deep Agents 原生 Harness 验证

本目录是 Public Opinion Research（POR）技术 Spike 的独立实验工程。目标是验证 Deep Agents
原生 Harness 的能力边界，为后续架构决策提供实际证据，而不是建设新版生产工程。

- 分支：`codex/spike-01-native-harness`
- Python：3.11.9
- 模型：`deepseek-flash`（OpenAI 兼容接口，`https://api.deepseek.com`）；实验 A 的
  `sentiment-analyst` 使用 `deepseek-chat` 以验证子 Agent 独立模型配置
- 锁定依赖：`deepagents==0.7.48`、`langchain==1.5.3`、`langchain-core==1.9.3`、
  `langgraph==1.3.1`、`langchain-openai==1.8.8`（完整锁定见 `uv.lock`）

本工程不修改 `src/`、生产配置或根依赖，不依赖旧 POR 运行时实现，也不接入 Tavily、Apify、
Milvus 或 PostgreSQL。

## 快速开始

```powershell
cd spikes/deepagents
uv sync --python 3.11
Copy-Item .env.example .env   # 填入 DEEPSEEK_API_KEY，或直接复用仓库根 .env
uv run python 01_native_harness/subagents.py
uv run python 01_native_harness/workspace.py
uv run python 01_native_harness/skills.py
uv run python 01_native_harness/context_management.py
```

`common/config.py` 先加载仓库根 `.env`，再加载本目录 `.env`（不覆盖已有值）。真实 Key 不会
写入结果；`results/` 中只保留脱敏证据，原始流日志按需写入被忽略的 `results/**/raw/`。

## 工程结构

```text
spikes/deepagents/
├── README.md
├── pyproject.toml
├── uv.lock
├── .env.example
├── common/
│   ├── config.py          # DeepSeek 模型构造、版本记录
│   └── recording.py       # astream_events 证据记录、状态摘要、结果落盘
├── fixtures/
│   └── skills/public-opinion-triage/
│       ├── SKILL.md
│       └── references/escalation-matrix.md
├── 01_native_harness/
│   ├── README.md          # 四个实验的设计、运行方式与证据说明
│   ├── subagents.py
│   ├── workspace.py
│   ├── skills.py
│   └── context_management.py
└── results/01_native_harness/
    ├── subagents.json
    ├── workspace.json
    ├── skills.json
    └── context_management.json
```

本轮不创建 `02_durable_execution/` 或 `03_por_integration/`，避免为尚未开展的实验预写实现。

## 原生 Harness 的实际构成

锁定版本中 `create_deep_agent()`（`deepagents/graph.py:296-1091`）最终调用 LangChain
`create_agent()`，返回 LangGraph `CompiledStateGraph`。它不是新的 Agent Runtime，而是
LangChain/LangGraph 之上的 Harness 组合层。

默认装配（`graph.py:966-1049`）：

1. `FilesystemMiddleware` + 默认 `StateBackend`
2. `SubAgentMiddleware`（`task` 工具；自动加入 `general-purpose` 子 Agent）
3. `_ParentNotifierMiddleware`
4. `SummarizationMiddleware`（带 backend 历史落盘）
5. `PatchToolCallsMiddleware`
6. 可选 `AsyncSubAgentMiddleware`
7. 可选 Harness Profile middleware、`SkillsMiddleware`、prompt caching、`MemoryMiddleware`
8. 可选 `HumanInTheLoopMiddleware`
9. `UnsupportedContentMiddleware`、`ModelRefusalMiddleware`、可选工具排除

职责关系：

- **Deep Agents**：Harness 组合、系统提示与 middleware 栈、文件系统/子 Agent/Skills/压缩策略、
  Backend 协议。
- **LangChain**：Agent Loop、模型与消息抽象、工具绑定与执行、middleware 钩子、结构化输出。
- **LangGraph**：State 通道、checkpoint、线程作用域、图运行时、流式事件、中断。
- **DeepSeek**：通过 OpenAI 兼容适配层提供推理与工具调用；本轮实测 Agent Loop、工具调用、
  多轮消息、Usage 和并行工具调用均正常。

注意：官方文档提到 optional task planning，但在锁定的 0.7.48 包中未检索到
`write_todos`/Todo middleware；本轮没有验证 planning 能力，不将其视为已具备。

## 实验结论

### 实验 A：Subagents

实际执行两个独立研究任务，主 Agent 在一条 assistant message 中发出两个 `task` 调用。两个
`task` 执行区间重叠，两个子 Agent 各自调用独立 fixture 工具并返回最终报告；父 Agent 只收到
`task` 的 `ToolMessage` 结果。

- 子 Agent 上下文隔离：子 Agent 的模型输入只有自己的 system prompt + 委派说明；父 Agent 的
  私有标记未出现。
- 可独立配置：instructions、tools、model 均按子 Agent 声明生效；`ls_model_name` 分别为
  `deepseek-flash` 与 `deepseek-chat`。默认 `general-purpose` 子 Agent 由源码自动加入
  （本轮未单独调用）。
- 并行：两个 `task` 的 start/end 区间重叠；子 Agent 内部工具是否重叠受模型时延影响，不作为
  并行委派的唯一判据。
- 动态委派 ≠ 动态创建：运行期可以按名称选择已声明的子 Agent；但新增子 Agent 定义需要重建图，
  不是运行期能力。
- 限制：必须由模型在同一消息中发出多个 `task` 才并行；单轮单调用仍是串行。子 Agent 是
  stateless/isolated 的，父 Agent 只能看到最终文本，看不到中间过程。

### 实验 B：Workspace 与 Backend

默认 `StateBackend` 将文件存进 LangGraph 的 `files` 通道：

- 主 Agent 写 `/workspace/brief.md`。
- 两个子 Agent 读取同一文件，分别写 `/workspace/result-a.md`、`/workspace/result-b.md`。
- 主 Agent 再读两个结果文件；三个文件都出现在父状态的 `files` 中。
- 使用同一 compiled agent、不同 `thread_id` 的第二个线程执行 `ls /workspace`，结果为空，
  状态中也没有文件。

结论：`StateBackend` 的作用域是 **thread**（由 checkpointer 持久化），不是单个 Agent 实例；
同一 thread 内主/子 Agent 共享，不同 thread 隔离。它不是跨进程持久化存储。

| Backend | 存储位置 | 作用域 | 说明 |
|---|---|---|---|
| `StateBackend`（默认） | LangGraph `files` 通道 / checkpoint | 单 thread | 默认；不访问宿主机文件 |
| `StoreBackend` | LangGraph Store | 跨 thread | 需传入 `store=`；适合长期记忆 |
| `FilesystemBackend` | 真实磁盘 `root_dir` | 宿主路径 | 直接读写文件；`virtual_mode=True` 仅做路径限制，不是沙箱 |
| `CompositeBackend` | 按路径路由到不同 backend | 混合 | 可把内部产物与项目目录分开 |
| `LocalShellBackend` / Sandbox | 宿主 shell / 隔离环境 | 环境级 | 提供 `execute`；LocalShell 无隔离，安全风险最高 |

文件系统工具是否访问宿主机取决于 backend。本轮使用 `StateBackend`，未访问宿主机文件；
`FilesystemBackend`/`LocalShellBackend` 的宿主机访问与安全边界只做了源码/文档确认，未实测。

### 实验 C：Skills

fixture Skill 包含 `SKILL.md` 与 `references/escalation-matrix.md`。

- 首次模型输入的系统提示包含 skill 的 name、description 和路径，但不含正文标记与参考文件
  结论码。
- 模型随后用 `read_file` 读取 `SKILL.md`，再读取参考文件，最终答案引用参考文件中的
  `ESCALATION-CODE-OWL-42` 与“等级 3”。
- 主 Agent 配置 `skills=["/skills/"]` 时可见该 Skill；子 Agent 未配置 skills 时不可见；
  子 Agent 自己声明 `skills=["/skills/"]` 时，父 Agent 不可见、子 Agent 可见。
- Skills 通过 backend API 扫描和下载，不直接读宿主机磁盘；多个 source 按顺序加载，同名
  Skill 后者覆盖前者，结果缓存在 `skills_metadata`。使用 `StateBackend` 时必须通过
  `invoke({"files": ...})` + `create_file_data()` 预置文件。初始系统提示包含 name、
  description、SKILL.md 路径及可选的 license/compatibility/allowed-tools 注记。
- 限制：Skill 正文不会自动注入；是否读取取决于模型决策。Skills 每个 thread 只加载一次，
  修改后需将 `skills_metadata` 置为 `None` 才会重新加载。

### 实验 D：上下文管理

**D1 大体积工具结果外部化**

- 触发条件：工具结果文本长度超过 `NUM_CHARS_PER_TOKEN * tool_token_limit_before_evict`；
  默认阈值 20,000 tokens。`ls`、`glob`、`grep`、`read_file`、`edit_file`、`write_file`、
  `delete` 不参与外部化；自定义工具和 `task` 结果可以参与。
- 完整原文写入 backend 的 `/large_tool_results/{tool_call_id}`。
- 模型看到的是截断提示、文件路径和头尾预览（实现为头 5 行 + 尾 5 行，不是文档所说的
  “前 10 行”）。
- Agent 可用 `read_file`（分页）或 `grep` 重新获取原文。本轮将阈值降到 500 tokens，实测
  stub 生成、完整原文保存、Agent 回读并引用证据 ID。

**D2 历史上下文压缩**

- 触发：`SummarizationMiddleware` 在每个模型调用前检查 token/message/fraction 阈值；默认在
  模型 profile 有 `max_input_tokens` 时使用 85% 触发、保留 10%；没有 profile 时回退为
  170,000 tokens 触发、保留 6 条消息。
- 本轮显式配置 `trigger=("messages", 5)`、`keep=("messages", 2)`，避免真实长上下文成本。
- 触发判断使用 `count_tokens_approximately` 统计 system + messages + tool schemas；模型返回的
  `usage_metadata` 用于记录每次调用的实际 token 消耗（见结果 JSON 的 `usage`）。
- 被压缩的旧消息会先追加写入 backend 的 `/conversation_history/{session_id}.md`；历史文件按
  XML 序列化消息，保留 tool call 与 tool result 的 id 关联。摘要消息包含该路径。
  `state["messages"]` 保留原始消息，摘要只改变发送给模型的有效输入。
- 本轮同时观察到：摘要文本保留了早期证据 ID（摘要保留）、历史文件保留完整原文（原文仍存在）、
  模型实际 `read_file` 历史文件并引用（成功回查）。三者是不同事实，不能互相替代。
- 由于对话继续，本轮出现了第二次压缩，历史文件追加了第二个 `## Summarized at` 段；同一
  session 文件会持续增长。
- 限制：摘要不保证保留任意关键事实/证据 ID；`ChatOpenAI(model="deepseek-flash").profile`
  为 `None`，默认走 170k / 6 条消息的回退，而不是 85%。POR 需要显式配置阈值，并评估摘要
  对证据引用的保留质量。

## 原生能力矩阵

| 能力 | 原生实现机制 | 实验结果 | 已知限制 | POR 后续处理建议 |
|---|---|---|---|---|
| Subagent 委派 | `SubAgentMiddleware` + `task` 工具；子 Agent 编译为独立 `create_agent` 图 | 原生支持；两个任务实际委派并返回最终报告 | 父 Agent 只看到最终文本；子 Agent 无跨任务记忆；需模型主动调用 `task` | 用构建期注册的政策/情绪/知识角色子 Agent；结果契约用 `response_format` 或提示约束 |
| 动态 Subagent | 构建期 `subagents=[...]`；运行期按 `subagent_type` 选择；QuickJS `CodeInterpreterMiddleware` 支持代码内派发（官方扩展） | 原生不支持运行时新增定义；动态派发未验证 | 新增 Agent 定义需重建图；QuickJS 需额外依赖与沙箱治理 | 角色注册表构建期声明；批量扇出在 Spike 02 评估 QuickJS 或 `CompiledSubAgent` |
| 并行执行 | LangGraph ToolNode 并发执行同一 AIMessage 的多个 tool calls | 原生支持；两个 `task` 区间重叠 | 依赖模型在一条消息内发多个 `task`；单轮单调用串行；无内置 join/汇总语义 | 通过提示或结构化编排鼓励并行；聚合逻辑放在 POR Harness 外层 |
| 上下文隔离 | `mode="isolated"` 子图只接收委派说明 + 自己的 system prompt；父状态键被排除 | 原生支持；父私有标记未出现在子输入 | fork 模式为实验性；子 Agent 不继承父自定义 middleware；Skills 仅 general-purpose 继承主 Agent | 默认使用 isolated；需要继承时显式传状态或使用 fork |
| Workspace 共享 | 同一 backend 实例；`files` 使用 DeltaChannel 合并 | 原生支持；主写→子读→子写→主读 | `StateBackend` 仅线程内；并行写同一路径需避免或提供 reducer | 统一 Workspace 路径规范；并行子任务写不同文件 |
| Workspace 隔离 | `StateBackend` 文件存 thread checkpoint；不同 thread 独立 | 原生支持；thread 2 为空 | 非跨进程持久化；无 checkpointer 时仅单次调用；大文件会膨胀 checkpoint | 生产用 PostgreSQL checkpointer/StoreBackend；按 run/thread 分区 |
| Skills 渐进式加载 | `SkillsMiddleware` 扫描 backend source；frontmatter 进系统提示；正文/附件按需 `read_file` | 原生支持；元数据先行，正文与参考文件后读 | 依赖模型主动读取；每 thread 只加载一次；SKILL.md 有格式约束；不支持运行时新增 | 建立 POR Skill 规范与校验；关键 Skill 可用 `pinned_skills` 强制注入 |
| 工具结果外部化 | `FilesystemMiddleware` 按 token 阈值写 backend，替换为路径 + 预览 | 配置支持；默认 20k tokens，阈值可配；实测 500 阈值 | 仅非排除工具；预览只含头尾 5 行；需 Agent 回读；backend 写失败则保留原文 | 保留默认或按业务调整；提示 Agent 先读路径；把证据 ID 放在可检索行 |
| 历史上下文压缩 | `SummarizationMiddleware` 按 token/message/fraction 触发，保留窗口，摘要 + 历史落盘 | 配置支持；实测 message 触发、摘要和历史落盘 | DeepSeek profile 为 `None` → 170k/6 条回退；摘要额外模型调用；可能重复压缩；摘要不保证保留证据 ID | 显式配置 trigger/keep；关键事实写入 Skill/提示或结构化摘要；纳入评测 |
| 压缩后原文回查 | 历史写入 `/conversation_history/{session}.md`；摘要消息带路径；`read_file` 可读 | 原生支持；实测回查并引用早期证据 | 仅 backend 可写可读时；`StateBackend` 仅线程内；历史文件会增长 | 生产落 Store/对象存储；建立证据回查提示与审计记录 |

## 五条技术结论

1. **原生 Harness 的核心组件**是 `create_deep_agent` 的 middleware 栈、Backend 协议、
   `task` 子 Agent、Skills、工具结果外部化、历史压缩，以及 LangGraph 的 State/checkpointer。
   它是 LangChain/LangGraph 之上的组合层，不是独立 Agent Runtime。
2. **组件配合方式**：middleware 在模型调用前后装配提示与工具；工具通过 LangChain 执行；
   文件操作统一走 Backend；子 Agent 是独立编译的 `create_agent` 图，父/子共享 backend 与
   `files` 通道；压缩/外部化把大内容写到同一 backend，并把路径注入模型上下文；checkpointer
   负责 thread 级状态。
3. **覆盖的旧版自研设计**：子 Agent 编排与上下文隔离、工具结果截断/外部化、历史压缩与归档、
   工作区文件工具、Skill 加载、HITL 中断骨架、模型适配与流式事件、checkpoint 集成。它不覆盖
   POR 的预算准入、Run 生命周期、权限/调用回执、证据引用授权、DBOS 持久化与业务状态机。
4. **新版 POR 可以不再自研**：自研 Agent 基类/Harness、工具执行主循环、文件系统/工作区、
   工具结果存储与压缩器、Skill 加载器、子 Agent 编排器。仍需自研或配置：POR 领域 Agent、
   提示与结果契约、预算/生命周期/持久化策略、权限与证据治理、评测与回归。
5. **主要缺口与风险**：运行时动态新增子 Agent 不支持；`StateBackend` 不具备跨进程持久化；
   DeepSeek 无 model profile 导致压缩阈值回退；摘要不保证保留证据 ID；并行依赖模型一次发出
   多个 `task`；Backend 权限只在工具层生效；默认 20k 外部化阈值与 85% 压缩阈值未在真实长
   上下文下验证；task planning 在锁定版本中未确认。

## 验证状态分级

| 结论 | 层级 |
|---|---|
| `task` 委派、多个 task 并行、子 Agent 隔离、独立 model/tools/instructions | 官方文档 + 源码 + 本轮实测 |
| `StateBackend` 存在 `files` 通道、thread 内共享、thread 间隔离 | 官方文档 + 源码 + 本轮实测 |
| Skills 元数据先行、正文/参考文件按需读取、父子作用域不同 | 官方文档 + 源码 + 本轮实测 |
| 大工具结果外部化、完整原文保存、Agent 回读 | 官方文档 + 源码；本轮用 500 token 阈值实测（默认 20k 未实测） |
| 历史压缩、历史文件落盘、原文回查、state 保留原始消息 | 官方文档 + 源码；本轮用 message 阈值实测（默认 85%/170k 未实测） |
| 默认 85% 压缩阈值 | 文档 + 源码：仅当 model profile 含 `max_input_tokens`；DeepSeek 实测 profile 为 `None`，走 170k/6 条回退 |
| 外部化预览为“前 10 行” | 文档承诺；源码实际为头 5 行 + 尾 5 行，文档表述不精确 |
| 动态 Subagent（QuickJS 代码内派发） | 官方文档 + 扩展说明；本轮未安装、未实测 |
| task planning | 官方 overview 提及；锁定 0.7.48 源码未发现 todo/planning 工具，未验证 |
| PostgreSQL/DBOS 持久化、崩溃恢复、取消/重试 | 尚未验证（Spike 02） |
| AsyncSubAgent 远程部署、MemoryMiddleware、HITL、permissions、StoreBackend、FilesystemBackend/LocalShell 安全边界 | 尚未验证 |
| DeepSeek 1M 真实长上下文、摘要质量、精确计费对账 | 尚未验证 |

## Spike 02 需要继续验证

1. PostgreSQL checkpointer/Store 下的进程级持久化、崩溃恢复、thread 生命周期。
2. Run 级预算准入、实际 Usage 对账、取消/超时/重试的幂等性。
3. 多租户 Workspace 隔离、文件保留策略、Backend 权限与审计。
4. QuickJS 动态子 Agent 的批量扇出、沙箱安全与角色注册表。
5. DeepSeek 1M 上下文下的压缩阈值、摘要质量、证据 ID 保留率。
6. Skills 库规范、版本化、校验、跨 thread 加载与权限。
7. 结构化子 Agent 结果契约（`response_format`）与主 Agent 聚合。
8. 流式事件、AsyncSubAgent/LangGraph 部署与可观测性。

## 运行成本

最终保留的四份结果合计 **42 次模型调用、约 172k tokens**（A 6 次/22.4k，B 16 次/54.0k，
C 10 次/35.4k，D 10 次/60.4k）。调试和失败重跑未计入该数字。每次运行的实际 Usage 见对应
JSON 的 `usage` 字段。

## 源码与文档参考

源码路径相对 `spikes/deepagents/.venv/Lib/site-packages/`（锁定版本）：

| 机制 | 位置 |
|---|---|
| `create_deep_agent` | `deepagents/graph.py:296-1091` |
| 默认 middleware 栈 | `deepagents/graph.py:966-1049` |
| 子 Agent 声明/编译 | `deepagents/graph.py:765-963`；`deepagents/middleware/subagents.py:623-1033` |
| 子 Agent 隔离与状态排除 | `deepagents/middleware/subagents.py:452-483, 903-936` |
| `StateBackend` | `deepagents/backends/state.py:38-120` |
| `files` 通道 | `deepagents/middleware/filesystem.py:1411-1415` |
| 工具结果外部化 | `deepagents/middleware/filesystem.py:2023, 3997-4026`；`deepagents/middleware/_message_eviction.py:260-279` |
| 历史压缩 | `deepagents/middleware/summarization.py:297-334, 881-892, 1958-2047` |
| 压缩事件与有效消息 | `deepagents/middleware/summarization.py:161-188, 970-1016, 1667-1806` |
| Skills 扫描与提示注入 | `deepagents/middleware/skills.py:691-742, 863-903, 1193-1237, 1341-1361` |
| Backend 类型 | `deepagents/backends/__init__.py`；`deepagents/backends/filesystem.py:92-137` |

官方文档：

- https://docs.langchain.com/oss/python/deepagents/overview
- https://docs.langchain.com/oss/python/deepagents/subagents
- https://docs.langchain.com/oss/python/deepagents/backends
- https://docs.langchain.com/oss/python/deepagents/skills
- https://docs.langchain.com/oss/python/deepagents/context-engineering

## 边界声明

- 本轮没有接入 PostgreSQL、DBOS、Tavily、Apify、Milvus，也没有做压力测试、故障恢复或完整
  舆情研究。
- 没有修改第三方框架源码；没有修改生产代码、业务配置或根依赖。
- 结论以实际运行证据为准；文档描述与源码不一致处已在“验证状态分级”中标出。
- 本 Spike 完成后停止，不自动进入 Spike 02 或正式 MVP 开发。
