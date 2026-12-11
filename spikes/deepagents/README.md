# POR Spikes 01–03 — Deep Agents、持久化执行、运行治理与最小集成

本目录是 Public Opinion Research（POR）技术 Spike 的独立实验工程。目标是验证 Deep Agents
原生 Harness、LangGraph 持久化执行、运行治理和最小舆情场景集成，为后续架构决策提供实际
证据，而不是建设新版生产工程。

- Spike 01 分支：`codex/spike-01-native-harness`
- Spike 02 分支：`codex/spike-02-runtime-governance`
- Spike 03 分支：`codex/spike-03-por-integration`
- Python：3.11.9
- 模型：Spike 01/02 使用 `deepseek-flash`（OpenAI 兼容接口，`https://api.deepseek.com`）；
  Spike 01 实验 A 的 `sentiment-analyst` 使用 `deepseek-chat` 以验证子 Agent 独立模型配置；
  Spike 03 使用 DeepSeek-V4.1-Flash，直连端点余额中断后改由 DashScope OpenAI 兼容端点
  提供同族模型（详见 [03_por_integration/README.md](03_por_integration/README.md)）
- 锁定依赖：`deepagents==0.7.48`、`langchain==1.5.3`、`langchain-core==1.9.3`、
  `langgraph==1.3.1`、`langchain-openai==1.8.8`；Spike 02 新增
  `langgraph-checkpoint-postgres==3.2.1`、`psycopg[binary]>=3.2`（完整锁定见 `uv.lock`）

本工程不修改 `src/`、生产配置或根依赖，不依赖旧 POR 运行时实现。Spike 01 不接入
PostgreSQL；Spike 02 使用独立实验数据库 `por_spike02`（容器 `por-spike02-postgres`，端口
`55432`）；Spike 03 使用独立实验数据库 `por_spike03`（容器 `por-spike03-postgres`，端口
`15543`），并接入 Tavily 真实检索。三者都不触碰生产数据库。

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

Spike 02 需要先启动独立 PostgreSQL（见 `02_durable_execution/README.md`），然后：

```powershell
uv run python 02_durable_execution/a_checkpoint_basics.py
uv run python 02_durable_execution/a_durability_delay.py
uv run python 02_durable_execution/b_fault_recovery.py
uv run python 02_durable_execution/c_workspace_persistence.py
uv run python 02_durable_execution/d1_budget.py
uv run python 02_durable_execution/d2_cancel_retry.py
uv run python 02_durable_execution/d3_observability.py
uv run python 02_durable_execution/d4_hitl_permissions.py
```

Spike 03 需要独立 PostgreSQL（`spike03` 库）、`TAVILY_API_KEY` 与 DashScope 或 DeepSeek
凭证（见 `03_por_integration/README.md`），然后：

```powershell
uv run python 03_por_integration/a_autonomy.py
uv run python 03_por_integration/b_context_evidence.py
uv run python 03_por_integration/c_trace_usage.py
uv run python 03_por_integration/d_recovery.py
uv run python 03_por_integration/e_metrics.py
uv run python 03_por_integration/verify_citations.py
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
│   ├── recording.py       # astream_events 证据记录、状态摘要、结果落盘
│   ├── ledger.py          # Spike 02 跨进程 SQLite 执行账本
│   ├── scripted_model.py  # Spike 02 确定性脚本模型
│   ├── pg.py              # Spike 02 PostgreSQL saver/检查工具
│   ├── faults.py          # Spike 02 真实进程终止注入
│   └── evidence.py        # Spike 02 脱敏证据落盘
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
├── 02_durable_execution/
│   ├── README.md
│   ├── a_checkpoint_basics.py
│   ├── a_durability_delay.py
│   ├── b_child.py
│   ├── b_fault_recovery.py
│   ├── c_workspace_persistence.py
│   ├── d1_budget.py
│   ├── d2_cancel_retry.py
│   ├── d3_observability.py
│   └── d4_hitl_permissions.py
├── 03_por_integration/
│   ├── README.md
│   ├── scenario.md
│   ├── final_tech_selection.md
│   ├── porlib.py          # Tavily、参考工具、Agent 组装、事件/Usage 采集
│   ├── a_autonomy.py
│   ├── b_context_evidence.py
│   ├── c_trace_usage.py
│   ├── d_child.py
│   ├── d_recovery.py
│   ├── e_metrics.py
│   ├── verify_citations.py
│   └── fixtures/
│       ├── references/REF-01..05.md
│       └── skills/public-opinion-assessment/
├── results/01_native_harness/
│   ├── subagents.json
│   ├── workspace.json
│   ├── skills.json
│   └── context_management.json
├── results/02_durable_execution/
│   ├── a_checkpoint.json
│   ├── a_durability_delay.json
│   ├── b_fault_recovery.json
│   ├── c_workspace.json
│   ├── d1_budget.json
│   ├── d2_cancel_retry.json
│   ├── d3_observability.json
│   └── d4_hitl_permissions.json
└── results/03_por_integration/
    ├── a_autonomy.json
    ├── b_context_evidence.json
    ├── c_trace_usage.json
    ├── d_recovery.json
    ├── e_metrics.json
    ├── citation_verification.json
    └── 失败/迭代运行 *.json
```

每轮 Spike 只新增自己的实验目录与 `results/` 证据，不修改前一轮实验代码；Spike 03
复用 `common/` 的配置、PostgreSQL、账本与故障注入模块。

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

## Spike 02 — 持久化执行与运行治理

Spike 02 使用独立 PostgreSQL 17.6 实验库（`por_spike02`，容器
`por-spike02-postgres`，端口 `55432`）和 `AsyncPostgresSaver`。除实验 A 的真实模型阶段外，其余实验使用确定性脚本模型
和外部 SQLite 账本；故障注入通过 `taskkill /T /F` 真实终止子进程，不用 Python 异常代替。
详细运行方式见 [02_durable_execution/README.md](02_durable_execution/README.md)。

### A. Checkpoint 范围与恢复粒度

真实模型线程 3 次调用、9,056 tokens；初始进程退出后，新进程用同一 `thread_id` 追加一轮，
模型输入包含上一进程的工具结果并引用 `CHECKPOINT-A7F3`。新 thread 的 `aget_tuple` 为
`None`。`usage_metadata` 随消息持久化（含 cache_read），`files` 与工具调用/结果也可读。

实际表为 `checkpoints`（checkpoint JSONB + metadata）、`checkpoint_blobs`（大值 BYTEA）、
`checkpoint_writes`（task 级中间写入）和 `checkpoint_migrations`。锁定版本的 `messages`/
`files` 使用 DeltaChannel：最新 checkpoint 的 `channel_values` 可能只有
`__pregel_tasks`，消息正文在 `checkpoint_writes`/delta snapshot 中，必须通过
`graph.aget_state()` 还原，不能直接读 JSONB 当作完整消息。

Durability 实测（工具入口终止）：`sync`/`async` 各保留 4 个 checkpoint，恢复后模型决策
复用、工具重执行 1 次；`exit` 为 0 个 checkpoint，恢复报
`EmptyInputError: Received no input for __start__`。把每次 checkpoint 写入人为延迟 2 秒后，
`sync` 在工具入口前已有 4 个 checkpoint，`async` 为 0 且无法恢复——`async` 只调度写入，
不保证进程死亡前落盘。

### B. 故障恢复矩阵

“重复”指对已提交工作的重复尝试；恢复过程仍可能有新的最终答案模型调用。

| 中断场景 | 恢复粒度 | 重复模型调用 | 重复工具调用 | 状态一致性 | 结论 |
|---|---|---|---|---|---|
| 模型结果已持久化后终止 | 模型节点已提交，工具未开始 | 0 | 1 次 | 一致，最终含证据 | 模型结果复用；工具必须重跑 |
| 工具执行中终止 | 工具节点未提交 | 0 | attempt 2 次、完成 1 次 | 一致；外部副作用有重复窗口 | 无工具级 exactly-once |
| 并行工具部分完成 | 已完成工具 pending write 复用 | 0 | 完成项 0、未完成项 +1 | 一致；两个证据都进入最终答案 | 并行任务按 task 独立提交 |
| Subagent 执行中终止 | 子图 checkpoint 存在（`tools:<task_uuid>`，`next=["tools"]`） | worker +1 | 子工具 +1 | 一致；最终含证据 | 父 `task` 重新委派，不从子图内部继续 |
| 并行 Subagent 部分完成 | 已完成子任务在父层 pending write 复用 | fast 0、slow +1 | fast 0、slow +1 | 一致；两个证据都进入最终答案 | 完成项复用，未完成项重新委派 |
| Workspace 写入后终止 | 文件写入已提交 | 0 | 后续工具 +1 | 文件仍在，恢复后可读 | `files` 随 checkpoint 持久化 |

Subagent 的 namespace 实测为 `tools:<task_id>`，子图确实保存了消息和 `next`；但
`SubAgentMiddleware` 恢复时用新的 `HumanMessage` 重新调用子图，因此实际是重新委派。恢复
必须由应用显式发起（同 thread 的 `ainvoke(None)` 或重新提交输入），本地库没有异常任务扫描、
租约或自动重启。

### C. Workspace 与存储

StateBackend 的文件在 `files` 通道，跨进程可从 PostgreSQL 读取。初始 run 生成 34,862 字符
offload、6,569 字符历史文件、2,031/25,056 字符报告和 100,000 字符大文件；15 个
checkpoint、13 个 blob、39 个 write，blob payload 129,736 bytes、write payload 435,944
bytes；恢复后为 22/17/58、131,316/572,525 bytes。大文件主要放大 blob/write，checkpoint
JSON 只增约 9.5KB，且没有自动 GC。

上下文压缩实测模型输入消息数为 2、4、6、8 → 摘要后 6 → 再次摘要后 5；`state["messages"]`
保留原始消息，历史文件保留模型可见消息原文。大工具结果的历史归档是 stub，完整 payload
仍在 `/large_tool_results/`；两处都需要保留。FilesystemBackend 对照显示文件写入真实目录、
新进程可读，但不进入 `files` 状态。StoreBackend 本轮只读源码，未实测。

### D. 运行治理能力矩阵

统一分类：原生支持 / 配置支持 / 需要轻量扩展 / 需要应用层实现 / 尚未验证。

| 能力 | 原生机制 | 实际验证结果 | 限制 | 后续建议 |
|---|---|---|---|---|
| 模型调用次数限制 | `ModelCallLimitMiddleware` | 原生支持；thread_limit=2 生效并跨进程保留 | run_limit 用 UntrackedValue，不跨 run；只管次数 | 直接使用；业务 Run 级预算另行记录 |
| 工具调用次数限制 | `ToolCallLimitMiddleware` | 原生支持；并行两个请求只放行 1 个 | 计数键 `__all__`；重试尝试不计入 | 直接使用；与业务配额解耦 |
| Token 预算 | 无原生中间件 | 仅能取 `usage_metadata` | 无预算/估算/超支拦截 | 应用层 BudgetManager |
| 父子预算共享 | 每图独立 state | 父 1 次、子 2 次，互不占用 | 非共享池 | 应用层汇总子 Agent Usage |
| 摘要调用统计 | 摘要模型直接调用 | ledger 3 次模型调用，graph 计数只到 2 | 绕过 ModelCallLimit | 应用层单独计费 |
| 取消传播 | asyncio cancellation | 异步工具收到 `CancelledError`；checkpoint 可恢复 | 同步阻塞工具不停止 | 工具用可取消异步实现 |
| 工具超时 | 无原生字段 | `asyncio.wait_for` 包装 + ToolRetry 可用 | 属应用层扩展 | 统一工具执行器实现 |
| 模型超时/重试 | `ChatOpenAI(timeout,max_retries)`、`ModelRetryMiddleware` | 配置存在；模拟异常重试 3 次 | 传输层超时未对真实慢端点实测 | 配置 + 中间件 |
| 工具重试 | `ToolRetryMiddleware` | 3 次实际尝试后成功 | 进程内，不是 exactly-once | 用于瞬时错误；外部副作用需幂等 |
| HITL 审批/拒绝 | `HumanInTheLoopMiddleware` + interrupt | 跨进程 approve 执行 1 次；reject 不执行 | 本地库无审批 UI/任务状态 | 应用层审批入口 + Run 状态 |
| 文件权限 deny | `FilesystemPermission` | `/secrets/**` 写入被拒绝 | 只覆盖文件工具层 | 敏感路径统一配置 |
| 文件权限 interrupt | `FilesystemPermission(mode="interrupt")` | 读私有路径暂停，批准后可读、拒绝不可读 | 依赖 HITL | 用于敏感读 |
| 执行事件 | `astream_events` | 身份、Usage、工具耗时、task、文件事件可获取 | 摘要/中断无专用事件 | 应用侧脱敏 collector |
| Subagent 内部恢复 | 子图 checkpoint + `task` | namespace 存在，但父层重新委派 | 未从子图 `next` 继续 | 需要时自定义 CompiledSubAgent |
| 自动异常恢复 | 无 | 必须显式 `ainvoke(None)` 或重提输入 | 本地库无 supervisor | 轻量应用层扫描/重入 |

### DBOS 保留判断

| 能力 | LangGraph 原生支持 | 应用层是否需要补充 | 是否有必要引入额外框架 |
|---|---|---|---|
| Agent 状态持久化 | 是（PostgreSQL checkpointer） | 否 | 否 |
| 进程级故障恢复 | 部分（checkpoint + 显式重入） | 是（状态扫描/重入） | 视自动恢复需求 |
| Subagent 恢复 | checkpoint 有，内部续跑无 | 是（重委派策略/结果复用） | 否 |
| 人工中断与继续 | 是（interrupt/Command） | 是（审批入口、Run 状态） | 否 |
| 后台任务调度 | 本地库无 | 是 | 可用 Agent Server/平台；DBOS 待评估 |
| 异常任务自动恢复 | 无 | 是 | 先轻量 supervisor；不足再评估 DBOS |
| 取消与超时 | 取消原生；工具超时需扩展 | 是（统一工具执行器） | 否 |
| 执行事件获取 | 是（`astream_events`） | 是（collector/脱敏） | 否 |

结论：本轮没有发现必须保留 DBOS 的阻塞性理由。LangGraph 已覆盖状态、HITL、取消和重试；
缺少的是后台调度、异常任务发现/自动重启、运行状态与租约。先用简单的应用层 Run 状态 +
扫描/重入即可；如果后续要求跨进程调度、租约、定时任务或外部副作用的强一致恢复，再对
DBOS 或其他方案做独立 Spike，不在本轮集成。

### 七个问题的回答

1. **LangGraph 的实际恢复粒度是什么？** 超步/节点级 checkpoint，不是工具内部。模型节点
   已提交的结果可复用；未提交的工具/子图任务会重跑；并行任务的已完成 write 可按 task 复用。
2. **Deep Agents 子 Agent 能否从内部执行状态恢复？** 子图 checkpoint 和 namespace 存在，
   但父 `task` 会用新输入重新委派，实测 worker 模型和工具各重复一次；不能依赖内部续跑。
3. **StateBackend 是否适合作为 MVP Workspace？** 适合小文件、thread 级工作区；大文件和
   历史会放大 checkpoint 存储且无自动 GC。MVP 可保留小产物，大原文/归档放对象存储或
   StoreBackend，State 只留清单和引用。
4. **哪些旧版运行治理模块可以直接删除或替代？** Agent 状态/会话 checkpoint、HITL 审批
   骨架、工具结果截断/历史压缩、调用次数限流、模型/工具瞬时重试、执行事件采集可由
   LangGraph/Deep Agents 原生或中间件替代。Run 生命周期/业务状态机、Token 预算与物理回执、
   权限/证据授权、取消意图与重试授权、外部副作用幂等仍需保留或自研。
5. **哪些能力仍然必须自行实现？** Run 状态与自动恢复 supervisor、Token 预算/计费对账、
   业务审批与权限治理、工具幂等/副作用策略、多租户 Workspace 保留策略、交付与审计。
6. **是否存在必须保留 DBOS 的理由？** 本轮没有。只有出现后台调度、自动异常恢复、租约、
   定时任务或强一致外部副作用等明确需求时，才需要独立验证 DBOS。
7. **Spike 03 需要进一步验证什么？** 真实长上下文下的摘要质量与证据保留、Token 预算与
   Run 级对账、子 Agent 内部续跑/自定义 CompiledSubAgent、Workspace 保留与 GC、
   AsyncSubAgent/QuickJS、部署级后台任务与自动恢复、DBOS 对照（仅在需求明确时）。

## Spike 03 — 最小舆情场景集成与最终技术选型

Spike 03 把前两轮验证的能力组合成一个真实企业舆情研究任务，验证技术路线是否满足新版
POR 的核心需求。它不是 MVP，不实现生产 RunManager/BudgetManager/Lifecycle/Supervisor，
不引入 QuickJS、AsyncSubAgent、DBOS、Milvus 或正式 Sandbox。

- 分支：`codex/spike-03-por-integration`
- 场景：西贝莜面村 2025 年 9 月「预制菜」舆情（2025-09-10 至 2025-09-30）
- 材料：`REF-01`–`REF-05` 固定参考材料（含唯一证据编号与原文 URL）+ Tavily 真实检索
  + `public-opinion-assessment` Skill（风险矩阵与引用规则）
- 模型：DeepSeek-V4.1-Flash。首轮直连 `api.deepseek.com` 时余额耗尽（402），后续改用
  DashScope OpenAI 兼容端点；失败运行单独保留，模型家族不变

### 五个实验的实际结果

| 实验 | 结果 |
|---|---|
| A 原生能力组合 | 25 次模型请求、294,037 输入 tokens、173.1s；读取 Skill 正文/参考、10 次真实检索、同一轮并行委派 2 个子 Agent（58.6s/74.4s）、子 Agent 写入 2 个 workspace 文件；主 Agent 用 `task` 摘要汇总，未直接读文件；最终 11,146 字符研判，35 个 REF、21 个 URL、`POR-RISK-L4` |
| B 上下文与证据 | 实验阈值 20,000/1,200 tokens；7 次原生摘要、历史归档 71,067 字符（7 段）、3 个工具结果外部化；压缩后 13 次回查原文；最终 13,569 字符研判，31 个 REF、15 个 URL、`POR-RISK-L4`；21/15/8/9 处事实分级标注 |
| C 轨迹与 Usage | A/B/D 合计 94 次模型请求、1,148,397 输入 / 175,501 输出 tokens、129 次工具调用；主/子/摘要/恢复可按身份与 namespace 区分；摘要无专用事件，按输入标记识别；未做账单对账 |
| D 真实恢复 | 两个子 Agent 完成并写入 workspace 后 `taskkill /T /F`；恢复进程 2 次模型请求、0 次子 Agent 重跑、1 次受控工具重执行、2 次读 workspace；最终 11,568 字符研判，34 个 REF、8 个 URL、`POR-RISK-L4`；checkpoint 57→64 |
| E 运行开销 | A/B/D 分别 173.1s/553.2s/202.6s；输入峰值 37,921/23,633/未知；checkpoint 68/112/64；blob 1.02/1.45/1.22MB；无重复检索，但 A/B 重复读取同一 REF 2–4 次 |

引用核验：A/B/D 三份报告共 343 处 REF 引用，0 个虚构 REF、0 个未知 URL、0 个可能错配；
关键事实命中 9/10、10/10、9/10。A 未显式使用「分析推断」标签，B 标注最完整；这属于
提示遵循问题，不是引用错误。

### 本轮结论

1. Deep Agents + LangGraph + PostgreSQL **满足最小闭环**：自主组合工具/Skill/子 Agent、
   证据引用、压缩后回查、进程终止后恢复都实际完成。
2. **不需要保留 DBOS**；没有发现架构级阻塞，不需要重新选型。
3. 旧版 Agent 主循环、Harness、工具执行、工作区、压缩/归档、Skill 加载、子 Agent 编排、
   checkpoint、HITL 骨架、瞬时重试、调用次数限流可以不再迁移。
4. 必须应用层实现：Run 生命周期/自动恢复、Token 预算与物理回执、权限/证据授权、
   工具幂等、Workspace 保留/GC、交付与审计。
5. 已知但 MVP 可接受的限制：子 Agent 不内部续跑、摘要不保证保留证据 ID、StateBackend
   存储放大、DeepSeek 无 model profile、reasoning 计入 `max_tokens`、并行依赖模型决策。
6. MVP 设计重点：Run/Thread/Tenant 边界、恢复 supervisor、预算记账、证据治理、
   压缩/存储策略、工具幂等、模型适配、交付/API、评测。

完整能力矩阵与六个问题的回答见
[03_por_integration/final_tech_selection.md](03_por_integration/final_tech_selection.md)；
实验运行方式、逐项证据与失败记录见
[03_por_integration/README.md](03_por_integration/README.md)。

## Spike 01 原生能力矩阵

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

## Spike 01 五条技术结论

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
5. **主要缺口与风险**：运行时动态新增子 Agent 不支持；Spike 01 的 `InMemorySaver` 场景下
   `StateBackend` 不具备跨进程持久化（Spike 02 已用 PostgreSQL 验证跨进程读取）；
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
| PostgreSQL checkpoint 持久化、跨进程恢复、thread 隔离 | 官方文档 + 源码 + Spike 02 实测 |
| durability sync/async/exit 差异 | 源码 + Spike 02 实测（含慢写入对照） |
| Subagent checkpoint namespace 与恢复行为 | 源码 + Spike 02 实测：namespace 存在，实际重新委派 |
| HITL 跨进程审批/拒绝、permissions deny/interrupt | 官方文档 + 源码 + Spike 02 实测 |
| Model/ToolCallLimit、Model/ToolRetry、asyncio 取消 | 官方文档 + 源码 + Spike 02 实测 |
| DBOS 与本方案集成 | 未集成、未验证 |
| AsyncSubAgent 远程部署、MemoryMiddleware、StoreBackend、LocalShell/LangSmithSandbox 安全边界 | 尚未验证 |
| DeepSeek 1M 真实长上下文、摘要质量、精确计费对账 | 尚未验证 |
| 真实 Tavily 检索、Skill 按需读取、并行 task、子 Agent 写 workspace | 官方文档 + 源码 + Spike 03 A/B 实测 |
| 压缩后回查原文并完成报告 | Spike 03 B 实测（20,000/1,200 实验阈值）；生产 111,411 阈值未触发 |
| 子 Agent 已完成结果跨进程复用、未完成工具重执行 | Spike 03 D 实测 |
| 生产压缩阈值 111,411 tokens（131,072 × 0.85） | 配置存在；A 的输入峰值 37,921，未触发 |
| DeepSeek 官方端点长期可用性 | 未验证；Spike 03 首轮遇到 402 余额中断 |
| 报告事实分级标注的一致性 | 观测到差异：B 完整，A 未使用「分析推断」标签 |

## MVP 前仍需解决

Spike 03 已完成技术路线验收，以下问题进入 MVP 详细设计，不再作为 Spike 任务：

1. Run 生命周期与自动恢复 supervisor：异常任务发现、租约、重入、取消。
2. Run 级 Token 预算、物理调用回执、主/子/摘要/重试/恢复的 Usage 汇总与超支拦截。
3. 多租户 Workspace 隔离、文件保留/GC、对象存储或 StoreBackend。
4. 证据授权、引用审计、压缩后回查的生产级约束。
5. 工具幂等/外部副作用策略、超时与取消的统一执行器。
6. 结构化子 Agent 结果契约（`response_format`）与批量扇出。
7. 部署级后台任务、异常任务自动恢复与 LangGraph Agent Server。
8. HITL 的 edit/respond 决策、审批 UI 与 Run 状态联动。
9. DeepSeek/其他供应商的余额、限流、reasoning token 预算与故障降级。
10. 旧版 POR 的 RAG、Apify、Tavily、History 投影与新版 Run 边界的迁移顺序。

## 运行成本

Spike 01 最终保留的四份结果合计 **42 次模型调用、约 172k tokens**（A 6 次/22.4k，B 16 次/
54.0k，C 10 次/35.4k，D 10 次/60.4k）。Spike 02 只有实验 A 使用真实模型：**3 次调用、
9,056 tokens**（初始 5,936 + 恢复 3,120）；其余实验使用确定性模拟模型，不产生 provider
费用。Spike 03 的最终证据运行（A/B/C/D/E）合计 **94 次模型请求、1,148,397 输入 /
175,501 输出 tokens**；失败与迭代运行另计 **188 次请求、2,983,618 输入 / 257,706 输出
tokens**（DeepSeek 余额中断、递归上限、输出预算与阈值调试）。调试和失败重跑在
Spike 01/02 中未计入保留结果，在 Spike 03 中单独列示。每次真实运行的实际 Usage 见对应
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
| PostgreSQL 表结构 | `langgraph/checkpoint/postgres/base.py:46-94` |
| `AsyncPostgresSaver` | `langgraph/checkpoint/postgres/aio.py:45-95` |
| durability 默认值/语义 | `langgraph/pregel/main.py:2715-2716`；`langgraph/types.py:100` |
| DeltaChannel | `langgraph/channels/delta.py:29` |
| pending writes | `langgraph/checkpoint/postgres/base.py:314-384` |
| Subagent task 与 checkpoint ns | `deepagents/middleware/subagents.py:701-738, 841-886, 933-936` |
| 文件权限 | `deepagents/middleware/filesystem.py:391-460`；`deepagents/graph.py:296-307, 510-535` |
| HITL interrupt/resume | `langchain/agents/middleware/human_in_the_loop.py:495-601, 761-862` |
| Model/Tool call limit | `langchain/agents/middleware/model_call_limit.py:94-...`；`tool_call_limit.py:141-...` |
| Model/Tool retry | `langchain/agents/middleware/model_retry.py:116-174`；`tool_retry.py:133-224` |
| 摘要模型直接调用 | `langchain/agents/middleware/summarization.py:930-946, 982-987` |

官方文档：

- https://docs.langchain.com/oss/python/deepagents/overview
- https://docs.langchain.com/oss/python/deepagents/subagents
- https://docs.langchain.com/oss/python/deepagents/backends
- https://docs.langchain.com/oss/python/deepagents/skills
- https://docs.langchain.com/oss/python/deepagents/context-engineering

## 边界声明

- Spike 01 没有接入 PostgreSQL、DBOS、Tavily、Apify、Milvus；Spike 02 只接入独立实验
  PostgreSQL；Spike 03 接入独立实验 PostgreSQL 与 Tavily，未接入 DBOS、Apify、Milvus、
  生产数据库或生产 API。
- 没有修改第三方框架源码；没有修改生产代码、业务配置或根依赖。Spike 02 的
  `DelayedAsyncPostgresSaver` 是测试用子类，只延迟写入。
- Spike 02 没有实现生产 RunManager、BudgetManager、Lifecycle、任务调度器或工具幂等账本。
- Spike 03 没有实现生产 RunManager、BudgetManager、Lifecycle、Supervisor、正式 Skill 库、
  数据/评测中台或 Sandbox；没有做压力测试，也没有运行旧版 POR 全量测试。
- Spike 03 的模型由 DashScope OpenAI 兼容端点提供；直连 DeepSeek 的余额中断已单独记录。
- 结论以实际运行证据为准；文档描述与源码不一致处已在“验证状态分级”中标出。
- Spike 03 完成后停止，等待人工验收，不自动进入 MVP 开发。
