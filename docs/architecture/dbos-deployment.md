# DBOS 部署、数据库和恢复

当前应用版本为 `por-manager-v3`，由 `workflow/dbos_config.py:VERSION` 固定，并同时用于入队与 Executor 配置。SDK Runtime 版本为 `sdk-manager-v3`。新环境使用 `--initialize-only`，旧环境先盘点并排空。 [执行架构](agent-loop.md) · [可靠性验收](../audits/dbos-architecture-closeout.md#故障验收清单)

## Local setup

下面使用隔离开发库。PostgreSQL 17.6 的 Compose 端口只绑定 loopback，示例密码供本机隔离环境使用。部署时在 API、Executor 和运维命令的各自进程环境提供同一逻辑数据库的 `DBOS_DATABASE_URL`（`postgresql+psycopg://…`）及相同业务配置。需要入队事务的两个 schema 必须位于同一 PostgreSQL 数据库。

```powershell
docker compose -p por-dbos-phase4 -f compose.dbos.yaml up -d postgres --wait
uv sync --extra dev --locked --python 3.11
$env:DBOS_DATABASE_URL = 'postgresql+psycopg://por_execution:local-dbos-development-only@127.0.0.1:15434/por_execution'
.venv/Scripts/python.exe -m open_deep_research.web.executor --initialize-only
```

初始化账号需有 schema 安装权限。命令先使用 DBOS 公共 `DBOS.migrate(..., schema="por_dbos")`，再安装 `por_domain` 表和共享策略。已有部署排空后，用同一数据库执行 `--initialize-only` 安装 Agent 记忆表并升级工具账本。将接收研究任务的 Executor 更新到本次代码后，再开放新 Web 的图片提交。已有请求和 DBOS 应用版本继续使用。常规数据库角色需访问两个 schema 及其表、序列和原生队列所需对象。Compose 项目名和 `por-integration=dbos-phase4` 标签也供隔离停启夹具定位。

在独立终端运行 Executor；CLI 是主要准入入口，Web 是可选入口。每个进程提供同一逻辑数据库的 `DBOS_DATABASE_URL`。业务设置只来自仓库根目录的 `config.yaml`（`por smoke` 使用 `config.smoke.yaml`）；`.env` 只提供凭据和部署连接。Executor 为每个 Run 读取其冻结快照，不重新读取修改后的配置文件。Langfuse/OTel 默认由 `config.yaml` 的 `tracing_enabled` 决定；它是进程级初始化，`POR_TRACING_ENABLED` 不再覆盖业务配置。正式 Run 与 smoke Run 共用一个 Executor 时共享该进程级追踪状态，逐 Run 快照不会重新初始化追踪。 [业务配置](../../README.md) · [可观测性配置](observability.md)

```powershell
# Executor
.venv/Scripts/python.exe -m open_deep_research.web.executor --executor-id workstation-1
# CLI（主要入口）
por doctor
por run "调研某品牌近期舆情"
# 可选 Web / API（由仓库根目录运行）
npm --prefix frontend ci
npm --prefix frontend run build
.venv/Scripts/python.exe -m open_deep_research.web.server
# PostgreSQL 连接和原生目录读检查
.venv/Scripts/python.exe -m open_deep_research.web.executor --health
```

`/api/health` 可检查 Web 入口，Executor `--health` 只检查数据库及原生目录可读。进程存活由运行环境监督。
`por doctor` 复用同一套启动前检查，覆盖配置、模型凭据、检索、RAG、插件/MCP、预算/超时和
PostgreSQL/DBOS。Web 准入可接受本次 Run 的 RAG 开关，模型、预算及其他业务设置来自 `config.yaml`。
旧输入别名 `workflow_backend=python/dbos` 和 `business_agent_runtime=openai_agents` 校验后丢弃，
退役值（包括环境配置）会被拒绝。历史与 Run API 都需要配置令牌，并在同一个可信 owner 范围内读取。

## Executor、队列和并发

| Queue | Workflow 与容量 |
| --- | --- |
| `por-business` | 根 `por.run` 和同 ID 人工 rewind。采用全局及 owner 分区并发。 |
| `por-control` | 单写 `por.events`。 |
| `por-finalize` | 每个 Run 的 `por.finalize`，每次授权恢复再创建一个代次实例。 |
| `por-recovery` | 原生运维队列。应用授权的根 rewind 使用 `por-business`。 |

锁定的 DBOS 3.3.0 版本中，`recv_async` 在 Workflow 上持久等待时仍保留 Business 席位。规划、澄清、审批、研究和报告统一受这个席位约束。事件交付和取消使用独立队列。升级前用真实等待规模校核容量和交互时限。

| 配置 | 默认值与作用 |
| --- | --- |
| `RUN_MAX_ACTIVE` / `RUN_OWNER_ACTIVE` | `4` / `2`，Business 全局及 owner 并发。 |
| `RUN_QUEUE_CAPACITY` | `1000`，限制活跃或排队的根 Run。 |
| `RUN_APPROVAL_SECONDS` | `86400`，每轮澄清和 Brief 审批期限。编辑和修改沿用当前审批期限。 |
| `RUN_TIMEOUT_SECONDS` | `3600`，Manager 研究段的本次执行时限。规划、子工具及报告受 `workflow_step_timeout_seconds` 约束。 |
| `DBOS_EXECUTOR_ID` 或 `--executor-id` | 每个同时存活的实例使用独立 ID。 |

共享策略存于 `por_domain.policy`，API 和 Executor 启动时核对。

## 数据库设计

业务表由 `workflow/domain_schema.py:initialize_domain` 建立。`value`、`usage` 中承载 JSON 的字段使用应用的 `RunJSON` 序列化约定。记忆表使用 JSONB，其余现有 JSON 值字段沿用 `text`。

| PostgreSQL 业务表 | 关键字段 | 职责 |
| --- | --- | --- |
| `por_domain.requests` | `id` 主键，`owner`、`request_key` 唯一组合，`session` 索引，`value`、`cancel_requested`、`reconciliation` | 接纳身份与审计。`value` 保存请求、指纹、冻结配置与初始 State、版本、创建时间与时限。取消是请求意图，核对记录用于 Session 准入。 |
| `por_domain.policy` | `id=1`、`value` | 共享并发、容量和期限设置，启动及首次取得 RunClient 时校验。 |
| `por_domain.retries` | `(run_id, key)` 主键，`version`、`generation`，`(run_id, generation)` 唯一 | `version` 绑定用户看到的状态游标并对应一个携带原生目标的 Finalizer。应用结果由 DBOS `retry_applied` Event 记录。 |
| `por_domain.model_attempts` | `(run_id, id)` 主键，`stage_id`、可空 `usage` | 一次真实模型请求一条记录，是本 Run 模型调用次数与 Token 用量的唯一权威。准入时插入且 `usage` 为 `NULL`（未结算）；结算后写入实际用量，供应商未报告时带 `usage_complete=false`。`id` 由 Stage、DBOS Step 与尝试序号派生，重放命中同一身份。 |
| `por_domain.tool_calls` | `(run_id, id)` 主键，`name`、`search`、`internal`、`status` | 一次经准入的工具调用一条记录，是工具次数与搜索次数的唯一权威。只要在正式 Run 中准入就写入，预算开关只决定是否检查上限。`id` 包含 Run、专业调用实际尝试以及 SDK call ID。已提交 Manager Tool 的重放不生成新记录，未提交 Step 重执行产生新的真实计费。`status` 为 `admitted`，结算后写 `returned`、`failed` 或 `cancelled`，任何外部调用结果都不返还额度。内部记忆调用单独计数。 |
| `por_domain.operations` | `(run_id, id)` 主键，`tool_call_id`、`name`、`fingerprint`、`executor_id`、可空 `outcome` | 保护需核对的外部副作用，`(run_id, tool_call_id)` 外键指向 `tool_calls`。准入时 outcome 为 `NULL`，后续写 `returned`、`unknown` 或 `not_executed`。本轮之前的历史行保留空的 `tool_call_id`。 |
| `por_domain.agent_memory` | `(run_id, role, ref)` 主键，`value` 为 JSONB，记录 `updated_at` | 存放版本化的角色进度、Session 批次、摘要和原始工具结果。当前记忆由已提交的 Journal 引用决定。 |

| 其他存储 | 所有权与可读内容 |
| --- | --- |
| PostgreSQL `por_dbos` | DBOS 维护原生 Workflow 状态、队列、输入输出、Step 结果、消息、Events 与 Streams。`workflow_status`、`operation_outputs` 等表由库管理。应用执行写入使用原生 API，运维按 API 查询和恢复。 |
| PostgreSQL `por_archive_native_recovery` | 仅迁移安装存在。原 `units`、`operations` 连同数据、索引和约束归档到此；`web/run_data.py:legacy_projection` 读取旧产物、用量与未确认效果。 |

现有安装升级时运行 `--initialize-only`。除 `CREATE TABLE IF NOT EXISTS` 补齐缺失表外，安装器还按目录检查补齐 `tool_calls.name/search/status`、`operations.tool_call_id` 以及 `operations_tool_call_fkey` 外键，旧 `search_calls` 小整数按 `> 0` 折算为 `search` 后删除。所有语句在同一事务内并且可重复执行。

## 历史查询与数据保留

`GET /api/history?limit=10&offset=0` 使用 DBOS 3.3.0 `list_workflows` 按已认证用户、`por.run` 和原生终态筛选，按创建时间倒序读取。可提供 `q` 做主题包含搜索，或提供 `status` 筛选实际业务终态。每项包含 Run ID、会话 ID、主题、状态、RAG 开关和起止时间。列表按 `delivery` 的终态游标定点读取当前代次的 `done`，再组装符合条件的页面。客户端使用接口返回的 `next_offset` 继续查询。

`GET /api/history/{run_id}` 使用与 `GET /api/runs/{run_id}` 相同的响应。已交付终态可读取冻结请求、原生报告及阶段输出、账本用量与错误。研究过程继续通过 `/api/runs/{run_id}/event-page` 或 `/events` 读取原生 Stream。列表和详情均为只读查询。 [工作台查询协议](agent-execution-studio.md)

仓库的 Executor、Compose、CI 和运维脚本没有为持久数据库配置 DBOS 历史清理。部署时核对外部维护任务和 Conductor 的保留策略。所需历史窗口内须保留根 `por.run`、历史版本的业务子 Workflow 及其输出和 Events、`por.events` 的 Stream 和交付 Event、`por.finalize` 的重试回执，以及关联业务表。备份与恢复应覆盖同一时间点的 `por_dbos` 和 `por_domain`。已经清除原生记录、只剩旧表副本的 Run 无法通过新接口查询。 [DBOS 系统表](https://docs.dbos.dev/explanations/system-tables) · [Conductor 数据保留](https://docs.dbos.dev/faq#when-should-i-use-the-dbos-conductor)

## 应用版本切换

`por-manager-v3` 只执行同版本 journal。`por-manager-v2`、`por-manager-v1`、`por-resume-v1`、`por-role-recovery-v1`、`por-native-history-v1` 及其前代都需要匹配发行版完成控制、恢复和终态交付。终态历史可以继续通过 Run API 读取。旧版本的角色 Workflow、原生结果与 Stream 仍属于历史记录。

1. 停止旧版新 Run 准入，保留旧 API 和 Executor。用其版本处理排队、研究、澄清、审批以及已接受的重试与取消。历史 Run 的回执有疑问时，在匹配版本核对。
2. 以 `--migration-check` 盘点根、子 Workflow、Finalizer 和 relay。已经交付失败终态并决定停止恢复的旧 relay 可在保留 Stream 后，用匹配版 DBOSClient 对该 relay 做原生取消。完成后确认进程退出，并备份同一时点的 `por_dbos` 与 `por_domain`。
3. 启动同版本的新 Executor/API。模式检查会拒绝不兼容的未结束 Workflow。初始化升级沿用 `por_domain` schema，增补记忆表和内部工具分类列。此前仍有 `units` 的历史部署按已有归档迁移处理。 [业务 schema 迁移](../audits/dbos-domain-simplification.md)
4. 回滚时先停止新准入，再由匹配 `por-manager-v3` 的 Executor 处理本版已接纳的 Run。旧版只恢复匹配其版本的 journal，切换后的记录随同对应环境保留。

旧终态 Run 的版本、报告、交付前缀和领域账本都保留。用户不能在新版本重开旧 journal。需要重新研究时以新请求和新键接纳。Executor 恢复中应继续使用原版本与原 Executor ID，只有确认旧进程停止后才复用 ID。

## 故障恢复和用户重试

- 进程中断由 DBOS 依据同版 journal 接手。Manager 模型和已提交的专业工具都直接恢复；未提交工具的子 Agent 重新执行，受真实预算和可再查询回执约束。
- 用户从失败 Run 的当前状态提交新键。Finalizer 核对原完成时间，从根的失败 Step rewind，并沿用 owner 分区。截断前缀之后的记录，包括并行晚编号的检查点，需要按新的执行重新判断。涉及无法安全重放的保护操作时拒绝授权。
- 短时数据库故障会让控制与准入失败。API 在数据库恢复后用原请求键查询确认，SSE 从最后完整游标再连接。切换期间的旧请求可凭原 Run ID 或已有提交键查询。
- 取消经已有 Finalizer 送达 native cancellation。退出收据和效果账本无法确认时，Run 进入 `interrupted`。先核对供应商和旧 Executor，再使用 `--reconcile-run ID --state-version VERSION --worker-stopped --note "证据摘要"`。Apify 恢复只查询已记录的原 Actor Run。
- 人工 rewind 的切点和已消耗预算可用 `por inspect` 核对。`por status` 提供 `retry_safe` 及 `retry_reason`。应用对同一键只确认原授权代次。

## 人工验收

先核对 `--migration-check` 输出与运行版本。专用 PostgreSQL 新库初始化一次，多个终端使用同一 `DBOS_DATABASE_URL`。下面的命令由验收者在仓库根目录执行。

~~~powershell
uv sync --extra dev --locked --python 3.11
uv run deep-research-executor --initialize-only
uv run deep-research-executor --migration-check
uv run deep-research-executor --executor-id workstation-1
~~~

CLI 按下列顺序执行。`$runId` 取提交命令返回的 Run ID。测试主题可以选一个品牌、一个产品和七天以内的公开事件。

~~~powershell
uv run por doctor --config config.smoke.yaml
uv run por smoke "核对某品牌过去七天的公开召回公告和传播范围"
uv run por status $runId --json
# 等待 awaiting_approval 后核对 Brief，使用实际 plan.version
uv run por approve $runId --version $briefVersion
uv run por inspect $runId --json
uv run por report $runId --output .tmp/manager-acceptance.md
~~~

Smoke 使用 `config.smoke.yaml`、Tavily、Public Signal 和 Report Agent。Manager 按证据决定补研，研究配置关闭 RAG 和插件。配置预算为 48 次模型、8 次外部工具、1 次搜索，输入和输出上限为 800,000 和 100,000 tokens，保留派工、报告、候选查阅和最终批准额度。页面摘要会消耗模型预算，使用窄主题控制成本。需要验证内部知识、并行取证和社媒时，在独立的正式验收环境使用 `config.yaml`，准备相应本地索引、插件和凭据。正式验收时核对引用、风险评估、响应方案、Review 的证据版本和最终审核的报告 ID。

部署自定义 YAML 时改用 `manager_max_turns` 和 `specialist_max_turns`，移除固定补研轮次和原单次报告预留开关。将旧的 `context_compaction_threshold_ratio` 和 `recent_raw_steps` 替换为 `memory.compact_threshold` 和 `memory.recent_model_turns`。`enabled_business_agents` 只列取证角色。Report Agent 固定装配。

有只读数据库访问的验收者可核对根 Workflow 持久化的审核事实。输出只包含审核决定和证据版本。

~~~powershell
.venv/Scripts/python.exe -c "import json,sys; from open_deep_research.workflow.dbos_config import native_client; result=native_client().retrieve_workflow(sys.argv[1]).get_result(); print(json.dumps({'report_approval': result['report_approval'], 'research_version': result['review']['research_version']}, ensure_ascii=False))" $runId
~~~

Web 使用另一个终端构建和启动，访问 FastAPI 输出的地址并在工作台配置已有操作者令牌。开发模式可改用 `npm --prefix frontend run dev` 与同一 API。

~~~powershell
npm --prefix frontend ci
npm --prefix frontend run build
uv run deep-research-web
~~~

正常顺序为入队、图片与 Plan、可选澄清、Brief 人工审批、Manager 取证及必要补研、Review、Report Agent 起草或修订、Manager 审核和 SSE 完成。`por status` 查看阶段和交付水位，`por inspect` 查看根 Step、调用账本和脱敏事件，Executor 的标准日志用于定位错误。确认 `status=completed`、`settlement=settled`、`events_complete=true`，浏览器断线重连后核对报告和终态。使用 History 检查同一 Run，核对来源、证据缺口和实际用量。

工作台的停止按钮提交取消。启用 Web API 后，也可用已有的 HTTP CLI。`PUBLIC_OPINION_API_TOKEN` 由用户的现有部署环境提供。

~~~powershell
uv run python -m open_deep_research.web.cli cancel $runId
uv run por status $runId --json
uv run por retry $runId
~~~

仅在 `retry_safe=true` 时按当前状态申请恢复。`por retry` 自动读取当前 `state_version`。审批后一直排队时，检查 Executor 版本、连库和其他等待人机交互的 Run 是否占有 owner 席位。报告失败先读 `por inspect` 和 `retry_reason`，核对预算、模型返回和证据格式。出现 `interrupted` 时，核对供应商回执与旧进程停止证明，保留原始数据，再按 `--reconcile-run` 的真实参数登记。 [版本切换与故障处理](#应用版本切换)
