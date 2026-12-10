# 02 — Durable execution and runtime governance

本轮验证 LangGraph + PostgreSQL 的持久化执行，以及 Deep Agents / LangChain 的运行治理
能力。实验沿用 `spikes/deepagents/` 工程和 Spike 01 的锁定版本，只新增
`langgraph-checkpoint-postgres==3.2.1`、`psycopg[binary]>=3.2`、`psycopg-pool`。

- 分支：`codex/spike-02-runtime-governance`
- PostgreSQL：独立实验库 `por_spike02`（容器 `por-spike02-postgres`，端口 `55432`）
- 结果：`results/02_durable_execution/*.json`（脱敏）；原始子进程日志在忽略的
  `results/02_durable_execution/child/`，执行账本 `ledger.db` 不提交

## 环境

```powershell
docker run -d --name por-spike02-postgres `
  -e POSTGRES_PASSWORD=spike -e POSTGRES_DB=por_spike02 `
  -p 55432:5432 postgres:17.6

cd spikes/deepagents
uv sync --python 3.11
```

在仓库根 `.env` 或 `spikes/deepagents/.env` 提供 `DEEPSEEK_API_KEY`；实验 A 的真实模型
阶段需要它。`SPIKE_PG_DSN` 默认
`postgresql://postgres:spike@localhost:55432/por_spike02`，可用环境变量覆盖。

Windows 上 psycopg 的异步连接不能运行在 ProactorEventLoop 上；`common/pg.py` 在导入时设置
`WindowsSelectorEventLoopPolicy`，所有脚本都必须通过它打开 saver。

## 实验与脚本

| 脚本 | 内容 |
|---|---|
| `a_checkpoint_basics.py` | 真实 DeepSeek 多轮 + 工具；父进程退出后同 thread 恢复；thread 隔离；sync/async/exit durability 终止对比 |
| `a_durability_delay.py` | 给 checkpoint 写入人为加 2 秒延迟，暴露 sync 与 async 的顺序差异 |
| `b_fault_recovery.py` + `b_child.py` | 六类真实进程终止边界；父进程用 `taskkill /T /F` 杀子进程；外部 SQLite 账本计数 |
| `c_workspace_persistence.py` | StateBackend 文件、工具原文、历史压缩、跨进程回读、存储体积；FilesystemBackend 对比 |
| `d1_budget.py` | ModelCallLimit / ToolCallLimit、父子预算隔离、跨进程计数、摘要调用是否计入、Usage |
| `d2_cancel_retry.py` | asyncio 取消、取消后恢复、应用层工具超时、Model/ToolRetry |
| `d3_observability.py` | `astream_events` 身份、Usage、工具耗时、task 委派、文件事件、压缩可见性 |
| `d4_hitl_permissions.py` | HITL 跨进程审批/拒绝；`FilesystemPermission` deny/interrupt；工具执行边界 |

运行顺序（均从 `spikes/deepagents/`）：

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

每个脚本打印 PASS/FAIL，并把脱敏证据写入 `results/02_durable_execution/`。B 的失败注入
使用外部账本，不以 Python 异常代替进程终止；D1/D2/D3 的模拟模型不产生费用。

## A. Checkpoint 实测

真实模型线程共 3 次模型调用、9,056 tokens（初始 5,936，恢复 3,120）。初始进程退出后，
新进程用同一 `thread_id` 追加一轮，模型输入包含上一进程的工具结果，最终引用
`CHECKPOINT-A7F3`；新 thread 的 `aget_tuple` 为 `None`。新进程第一次模型调用的输入
包含旧 `ToolMessage` 原文，证明消息历史与工具结果可跨进程读取。

PostgreSQL 实际表：

| 表 | 内容 |
|---|---|
| `checkpoints` | `thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, checkpoint JSONB, metadata JSONB` |
| `checkpoint_blobs` | 非内联值/大值：`channel, version, type, blob BYTEA` |
| `checkpoint_writes` | 任务中间写入：`task_id, task_path, idx, channel, type, blob` |
| `checkpoint_migrations` | 迁移版本 |

锁定版本的 `messages`/`files` 使用 DeltaChannel。最新 checkpoint 的 `channel_values`
可能只显示 `__pregel_tasks`，消息正文实际分布在 `checkpoint_writes` 与 delta snapshot 中；
必须通过 `graph.aget_state()` 或 `get_delta_channel_history()` 还原。直接查
`checkpoints.checkpoint->'channel_values'` 不能当作完整消息。

真实 AIMessage 的 `usage_metadata` 随 checkpoint 持久化（本 run 两条：2,867+43 和
2,969+57 tokens，含 cache_read 明细）。checkpoint 保存的是模型可见消息、工具调用/结果、
`files` 状态和 graph channels；不保存物理调用回执、业务 Run 状态、取消意图或外部计费。

Durability（快速终止窗口，`a_checkpoint_basics.py`）：

| 模式 | 终止后 checkpoint | 恢复 |
|---|---|---|
| `sync` | 4 | `ainvoke(None)` 继续；模型决策复用，工具重执行 1 次 |
| `async` | 4 | 同上（本窗口内写入已完成） |
| `exit` | 0 | `EmptyInputError: Received no input for __start__`，必须重新提交输入 |

慢写入对照（`a_durability_delay.py`，每次 `aput`/`aput_writes` 延迟 2 秒）：

| 模式 | 工具入口出现时间 | 终止后 checkpoint | 恢复 |
|---|---|---|---|
| `sync` | 16.1s | 4 | 正常继续 |
| `async` | 6.4s | 0 | `EmptyInputError` |

结论：`sync` 在进入下一步前等待 checkpoint 持久化；`async` 只调度写入，进程在写入完成前
死亡会丢失最新 checkpoint。`exit` 只在整个运行结束时写，崩溃后无法恢复。

## B. 故障恢复矩阵

父进程在故障点标记文件出现后立即 `taskkill /T /F`，随后查询 PostgreSQL 并启动新进程，
用外部 SQLite 账本比较实际模型/工具尝试次数。“重复”指对已提交工作的重复尝试；恢复过程
仍可能有新的最终答案模型调用。

| 中断场景 | 恢复粒度 | 重复模型调用 | 重复工具调用 | 状态一致性 | 结论 |
|---|---|---|---|---|---|
| 模型结果已持久化后终止（s1） | 模型节点已提交，工具未开始 | 0（模型决策复用） | 工具执行 1 次 | 一致；最终含 `SLOW-EVIDENCE-8C4` | checkpoint 复用模型结果，只在应用层重跑工具 |
| 工具执行中终止（s2） | 工具节点未提交 | 0 | 工具 attempt +1（总 2，完成 1） | 一致；外部副作用有重复窗口 | 不提供工具级 exactly-once |
| 并行工具部分完成（s3） | 已完成工具的 pending write 被复用 | 0 | 未完成工具 +1；已完成工具 0 | 一致；两个证据都进入最终答案 | 并行任务按 task 独立提交，完成项可复用 |
| Subagent 执行中终止（s4） | 子图 checkpoint 存在（`tools:<task_uuid>`，`next=["tools"]`） | worker 模型 +1 | 子工具 +1 | 一致；最终含证据 | 父 `task` 重新委派；子 Agent 不从内部状态继续 |
| 并行 Subagent 部分完成（s5） | 已完成子任务在父层 pending write 中复用 | fast worker 0；slow worker +1 | fast 工具 0；slow 工具 +1 | 一致；两个证据都进入最终答案 | 完成项复用，未完成项重新委派 |
| Workspace 写入后终止（s6） | 文件写入已提交 | 0（已提交的工具决策复用） | 后续工具 +1 | 文件仍在；恢复后可读 | `files` 通道随 checkpoint 持久化 |

Subagent 的 checkpoint namespace 由 `task` 调用的 task id 形成，实测为
`tools:<uuid>`。子图状态确实保存了 Human/AI/工具消息和 `next`，但恢复时
`SubAgentMiddleware` 用新的 `HumanMessage` 重新调用子图；因此实际行为是 **重新委派**，
不是从子 Agent 内部执行状态继续。并行任务在父层按 task id 保存 pending writes，已完成
子任务的 `ToolMessage` 可被复用。

恢复必须由应用显式发起（同 thread 的 `ainvoke(None)` 或重新提交输入）；本地库没有
异常任务扫描、租约或自动重启。

## C. Workspace 与存储

初始 run 生成：

| 文件 | 大小 |
|---|---|
| `/large_tool_results/call_fixed_0` | 34,862 chars |
| `/conversation_history/session_*.md` | 6,569 chars（含 `## Summarized at`） |
| `/workspace/report.md` | 2,031 chars |
| `/workspace/report-final.md` | 25,056 chars |
| `/workspace/big.bin` | 100,000 chars |

初始 15 个 checkpoint、13 个 blob、39 个 write；blob payload 129,736 bytes，write payload
435,944 bytes。恢复后 22 / 17 / 58，blob 131,316 bytes，write 572,525 bytes。大文件主要
进入 `files` 的 delta/blob 与 write，checkpoint JSON 只增约 9.5KB；说明 StateBackend 能跨
进程保存文件，但大文件会显著放大 checkpoint 存储，且没有自动 GC。

压缩实测：模型输入消息数依次为 2、4、6、8，触发摘要后为 6（摘要 + 保留窗口），再次
摘要后为 5；`state["messages"]` 仍保留原始消息，历史文件保留早期工具结果原文。摘要模型
调用本身也是一次模型调用。`/large_tool_results/` 的完整原文与 `/conversation_history/`
的归档是两份独立数据：历史文件记录模型可见消息（大工具结果是 stub），完整 payload 仍在
`/large_tool_results/`。

恢复进程重新读取了 offload、history、workspace 三类文件并引用了证据。新 thread 为空。
`FilesystemBackend` 对照：文件写入真实目录，新进程可读，但文件内容不进入 `files` 状态；
StateBackend 与 FilesystemBackend 的持久化边界不同，`StoreBackend` 本轮只读源码，未实测。

## D. 运行治理

### D1 预算

- `ModelCallLimitMiddleware(thread_limit=2)` 在 2 次模型调用后结束；thread 计数跨进程保留，
  第二个进程不再调用模型。`run_limit` 使用 UntrackedValue，不跨 run 保留。
- `ToolCallLimitMiddleware(thread_limit=1)` 对同一条 AIMessage 的两个并行工具请求只放行
  1 个；另一个返回超限 ToolMessage。计数键是 `__all__`，实测 1 次实际执行。
- 父 Agent `thread_limit=1`、子 Agent `thread_limit=2`：父 1 次、子 2 次，父子预算独立；
  父的后续模型调用被父限流结束。预算不是跨 Agent 共享池。
- 摘要模型调用绕过 ModelCallLimit：ledger 3 次模型调用（其中 1 次摘要），graph
  `thread_model_call_count` 只到 2。
- 实际 Usage 可从 `usage_metadata` / `on_chat_model_end` 获取；原生只有调用次数限制，
  没有 Token 预算中间件，也没有 Token 估算。摘要调用不计入 graph 预算。

### D2 取消、超时、重试

- `asyncio.Task.cancel()` 触发 `CancelledError`；异步工具收到取消（账本：cancelled 1、
  finally 2）。取消后 checkpoint 仍可读，显式 `ainvoke(None)` 恢复并重新执行工具
  （工具 start 2、done 1）。
- 同步阻塞工具不会因 asyncio 取消而停止；生产工具应使用可取消的异步实现或在应用层隔离。
- LangChain 工具没有原生 timeout 字段；本轮用 `asyncio.wait_for` 轻量包装演示超时，
  `ToolRetryMiddleware` 可重试超时。`ChatOpenAI` 的 transport timeout 配置为 180s、
  max_retries=2（配置支持，未对真实慢端点实测）。
- `ToolRetryMiddleware` 在 3 次实际尝试后成功；`ToolCallLimit` 仍只记 1 次模型请求的工具
  调用，不把重试尝试计入。
- `ModelRetryMiddleware` 对模型异常重试 3 次成功。
- 重试是进程内中间件；进程级恢复是 checkpoint + 应用显式重入，两者不同。

### D3 可观测性

`astream_events` 原生可获取：

- 主/子 Agent 身份：`lc_agent_name`、`checkpoint_ns`（`tools:...`）、`parent_ids`。
- 模型调用与 `usage_metadata`；工具参数、结果、耗时（耗时由 collector 计算）。
- `task` 委派 start/end；文件 `read_file`/`write_file` 作为普通工具事件。
- 最终 state / `ainvoke` 结果。

需要扩展或额外约定：

- 摘要没有专用事件；只能看到带摘要提示的模型调用、`_summarization_event` 状态和历史文件。
- 中断不是 `astream_events` 事件；通过 stream values 的 `__interrupt__` 或 `Command` 恢复
  获取（D4）。
- 子 Agent 中间过程、工具级因果链、外部副作用回执需要应用侧 collector/账本补充。

### D4 HITL 与权限

- HITL 初始进程返回 `__interrupt__`（action request 含 `publish_report`），进程退出后新进程
  `Command(resume={"decisions":[{"type":"approve"}]})` 执行工具 1 次；拒绝时不执行工具，
  最终文本为 rejected。
- `FilesystemPermission(operations=["write"], paths=["/secrets/**"], mode="deny")` 阻止写入，
  工具返回 permission denied；`/workspace/ok.md` 正常写入。
- `mode="interrupt"` 的读权限会转换为 HITL 中断；批准后可读，拒绝后不可读。
- 锁定版本没有独立的通用“工具权限”声明；原生边界是工具绑定、HITL 决策、
  `FilesystemPermission` 和 Backend。`LocalShellBackend`/`LangSmithSandbox` 只读源码，
  未启用宿主机 Shell；`FilesystemBackend(virtual_mode=True)` 只做路径限制，不是安全沙箱。

## 结果文件

| 文件 | 内容 |
|---|---|
| `a_checkpoint.json` | 真实模型跨进程恢复、checkpoint 表统计、durability 对比 |
| `a_durability_delay.json` | 慢 checkpoint 写入下 sync/async 顺序差异 |
| `b_fault_recovery.json` | 六类终止、pending writes、subagent namespace、重复执行矩阵 |
| `c_workspace.json` | 文件、offload、history、摘要、存储体积、FilesystemBackend |
| `d1_budget.json` | 模型/工具调用限制、父子隔离、摘要绕过、Usage |
| `d2_cancel_retry.json` | 取消/恢复、超时包装、Model/Tool retry |
| `d3_observability.json` | 事件轨迹、身份、Usage、耗时、压缩可见性 |
| `d4_hitl_permissions.json` | 跨进程审批/拒绝、deny/interrupt 权限 |

## 边界

- 没有修改第三方框架源码；`DelayedAsyncPostgresSaver` 是测试用子类，只延迟
  `aput`/`aput_writes`。
- 没有实现生产 RunManager、BudgetManager、Lifecycle、任务调度器或工具幂等账本。
- 没有接入真实舆情数据源、LangSmith 云服务、AsyncSubAgent/QuickJS 或宿主机 Shell。
- PostgreSQL 为独立实验库，未触碰生产数据库。
- B 的六类场景各执行一次必要终止；不是压力测试，也不证明所有时序下都一致。
