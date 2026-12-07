# DBOS 部署、数据库和恢复

当前应用版本为 `por-manager-v12`，由 `workflow/dbos_config.py:VERSION` 固定，并同时用于入队与 Executor 配置。SDK Runtime 版本为 `sdk-manager-v11`。新环境使用 `--initialize-only`，旧环境先盘点并排空。 [执行架构](agent-loop.md)

## Local setup

下面使用隔离开发库。PostgreSQL 17.6 的 Compose 端口只绑定 loopback，示例密码供本机隔离环境使用。部署时在 API、Executor 和运维命令的各自进程环境提供同一逻辑数据库的 `DBOS_DATABASE_URL`（`postgresql+psycopg://…`）及相同业务配置。需要入队事务的两个 schema 必须位于同一 PostgreSQL 数据库。

```powershell
docker compose -p por-dbos-phase4 -f compose.dbos.yaml up -d postgres --wait
uv sync --extra dev --locked --python 3.11
$env:DBOS_DATABASE_URL = 'postgresql+psycopg://por_execution:local-dbos-development-only@127.0.0.1:15434/por_execution'
.venv/Scripts/python.exe -m open_deep_research.web.executor --initialize-only
```

初始化账号需有 schema 安装权限。命令先使用 DBOS 公共 `DBOS.migrate(..., schema="por_dbos")`，再安装 `por_domain` 表和共享策略。已有部署按下文版本切换顺序停服、备份和升级，再开放新 Run。常规数据库角色需访问两个 schema 及其表、序列和原生队列所需对象。Compose 项目名和 `por-integration=dbos-phase4` 标签也供隔离停启夹具定位。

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
| `por-lifecycle` | 每个 Run 的 `por.lifecycle`，每次授权恢复再创建一个代次实例。 |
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
| `por_domain.requests` | `id` 主键，`owner`、`request_key` 唯一组合，`session` 索引，`value`、`cancel_requested` | 接纳身份与审计。`value` 保存请求、指纹、冻结配置与初始 State、版本、创建时间与时限。取消字段记录用户意图。 |
| `por_domain.policy` | `id=1`、`value` | 共享并发、容量和期限设置，启动及首次取得 RunClient 时校验。 |
| `por_domain.retries` | `(run_id, key)` 主键，`version`、`generation`，`(run_id, generation)` 唯一 | `version` 绑定用户看到的状态游标并对应一个携带原生目标的 Lifecycle。应用结果由 DBOS `retry_applied` Event 记录。 |
| `por_domain.run_budget` | `run_id` 主键及请求外键，`model_calls`、`tool_calls`、`search_calls`、`input_tokens`、`output_tokens`、`total_tokens`、`cache_read_tokens`、`cache_creation_tokens`、`reasoning_tokens`、`models_with_usage`、`updated_at` | 当前 Run 的预算汇总。新 Run 在同一事务写入请求、零值预算行及三个原生入队记录。 `models_with_usage` 计数完整用量结算，等于 `model_calls` 时用量完整。 |
| `por_domain.model_attempts` | `(run_id, id)` 主键，`stage_id`、`status`、可空 `usage` | 每次物理准入生成新的 ID。状态从 `admitted` 结算为 `returned`、`failed` 或 `cancelled`，用量缺失以 `usage_complete=false` 标记。历史行的状态可为空。 |
| `por_domain.tool_calls` | `(run_id, id)` 主键，`name`、`search`、`internal`、`status` | 一次经准入的工具调用一条明细，状态从 `admitted` 结算为 `returned`、`failed` 或 `cancelled`。内部记忆调用有明细。Manager 的专业 Agent Tool 由原生 Step 记录。 |
| `por_domain.agent_memory` | `(run_id, role, ref)` 主键，`value` 为 JSONB，记录 `updated_at` | 保存工具原文、完整研究成果及旧版报告候选。当前查询权限由 Harness 的已执行调用和已提交成果决定。 |

| 其他存储 | 所有权与可读内容 |
| --- | --- |
| PostgreSQL `por_dbos` | DBOS 维护原生 Workflow 状态、队列、输入输出、Step 结果、消息、Events 与 Streams。`workflow_status`、`operation_outputs` 等表由库管理。应用执行写入使用原生 API，运维按 API 查询和恢复。 |
| PostgreSQL `por_archive_native_recovery` | 已迁移的 RunFacts 安装保留历史产物和计费用量。`web/run_data.py:legacy_projection` 只读历史结果和用量下限。 |

v11 沿用既有业务表及复合主键。v5 至 v11 的用量来自 `run_budget`。更早版本按原有只读路径汇总明细或归档用量。

## 历史查询与数据保留

`GET /api/history?limit=10&offset=0` 使用 DBOS 3.3.0 `list_workflows` 按已认证用户、`por.run` 和原生终态筛选，按创建时间倒序读取。可提供 `q` 做主题包含搜索，或提供 `status` 筛选实际业务终态。每项包含 Run ID、会话 ID、主题、状态、RAG 开关和起止时间。列表按 `delivery` 的终态游标定点读取当前代次的 `done`，再组装符合条件的页面。客户端使用接口返回的 `next_offset` 继续查询。

`GET /api/history/{run_id}` 使用与 `GET /api/runs/{run_id}` 相同的响应。已交付终态可读取冻结请求、原生报告及阶段输出、账本用量与错误。研究过程继续通过 `/api/runs/{run_id}/event-page` 或 `/events` 读取原生 Stream。列表和详情均为只读查询。 [工作台查询协议](agent-execution-studio.md)

仓库的 Executor、Compose、CI 和运维脚本没有为持久数据库配置 DBOS 历史清理。部署时核对外部维护任务和 Conductor 的保留策略。所需历史窗口内须保留根 `por.run`、历史版本的业务子 Workflow 及其输出和 Events、`por.events` 的 Stream 和交付 Event、`por.lifecycle` 的终态与重试回执、旧 `por.finalize` 的只读回执，以及关联业务表。备份与恢复应覆盖同一时间点的 `por_dbos` 和 `por_domain`。已经清除原生记录、只剩旧表副本的 Run 无法通过新接口查询。 [DBOS 系统表](https://docs.dbos.dev/explanations/system-tables) · [Conductor 数据保留](https://docs.dbos.dev/faq#when-should-i-use-the-dbos-conductor)

## 应用版本切换

`por-manager-v12` 只执行同版 Journal。版本边界覆盖 Plan 和 Brief 调用、上下文检查点与报告重试的变更。切换前用匹配的 API、CLI 和 Executor 排空旧版 Run，包含等待审批、澄清、已提交的 AI 修改和旧取消、重试回执的处理。终态历史通过 Run API 读取旧版原生结果、Stream 和保留的业务用量。 [人工交互协议](research-brief.md#persistent-human-interaction)

1. 停止旧版新 Run 准入。保留匹配版本的 API / Executor，处理排队、运行、人工等待及已接受的重试与取消。
2. 用 `--migration-check` 盘点旧版根 Workflow、子 Workflow、`por.finalize` 与 relay。已交付失败且明确放弃重试的旧 Run，可以用匹配发行版取消它的闲置 relay，保留已提交的 Stream。确认旧进程退出并备份同一时间点的 `por_dbos` 和 `por_domain`。
3. 尚有 `por_domain.units` 的 RunFacts 安装先用支持 `--migrate-domain` 的旧发行版完成原归档流程。用 v11 执行 `--initialize-only` 校验旧 Journal 状态。v5 至 v10 安装沿用现有表与记录，早期安装在同一事务内补齐预算汇总和模型状态列，并清理适用的退役字段。新装直接建立现行 schema。 [旧版归档流程](../audits/dbos-domain-simplification.md)
4. 用同一新版本启动 Executor 和 API，核对就绪后开放新 Run。已交付的旧 Run 保持只读。需要再次研究时提交新请求及新键。
5. 回滚时先停止 v11 准入。v11 接纳的任务由对应发行版和数据库完成。恢复旧服务时使用切换前成对备份的数据库及匹配发行版。

## 故障恢复和用户重试

- 进程中断由 DBOS 依据同版 Journal 接手。已提交的 Manager 模型回复、压缩状态和专业工具回执直接重放，模型输入视图从 SDK 历史与可见引用重建。未提交的专业工具重新从任务开始执行整个子 Agent，实际发起的调用分别计入本 Run 预算。已准入但未结算的模型次数保留，统计将用量标为不完整。
- 用户从已交付失败终态的当前状态提交新键。RunClient 在同一个事务内写入授权并入队新代次 Lifecycle。Lifecycle 检查原完成时间，从根的失败位置 rewind，并沿用 owner 分区和原 `run_budget`。Journal 前缀保留，切点后的工作重新执行。准入检查已知失败资源及确定会重跑的模型 Step。
- 报告失败时，rewind 重放已提交的 Manager journal 及 `por.research_conclusion`，复用专业成果和累计账本。前序截断回执重建失败切点的篇幅要求，已经提交的尝试沿用 journal 结果。报告已提交而交付失败时，续跑直接使用 journal 中的 Markdown。切换前保留 v10 及更早版本对应的执行器和配置，历史可通过原 Run ID 查询。
- 短时数据库故障会让控制与准入失败。API 可以在存储恢复后用原请求键查询确认。SSE 从最后完整游标再连接。切换期间的旧请求可凭原 Run ID 或已有提交键查询。
- RunClient 在同一事务写入 `requests.cancel_requested` 和 Lifecycle 邮箱的 `cancel` 命令。排队及人工等待走原生取消，Lifecycle 唤醒人工等待中的根邮箱，使其检查原生取消并退出。执行中的 Run 先协作取消，已准入调用自然收尾，随后在调用或业务边界退出。协作退出为原生 `SUCCESS` 且结果带取消标记，业务终态为 `cancelled`。报告交付提交在先时，后到的取消意图不会覆盖正常结果。协作等待超过 60 秒后发出原生取消，随后进入有界退出确认。
- 根退出后向当前代次发送 `finished`。Lifecycle 接收消息，空闲时每 30 秒通过原生状态兜底。已启动的原生 `CANCELLED` 还需对应 Executor 的退出确认。Lifecycle 检查所有 `admitted` 调用并读取预算。超过确认期限发布 `interrupted` 和已知用量。调用已结算和模型 Usage 完整性分别记录。终态预算和状态由同一代次的 `outcome` Event 与终态 Stream 使用。
- 人工 rewind 切点和已消耗预算可用 `por inspect` 核对。`por status` 提供 `retry_safe` 和 `retry_reason`。同一请求键只引用原授权代次。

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

Smoke 使用 `config.smoke.yaml`、Tavily、Public Signal 和独立报告步骤。配置预算为 48 次模型、8 次外部工具、1 次搜索，输入和输出上限为 800,000 和 100,000 tokens。以窄主题检查人工审批、取证及 Markdown 交付。正式验收在独立环境使用 `config.yaml` 和真实知识库。先选一个可定位到对应材料的主题，再选一个类似澜舟 V09 的主体不匹配或缺核心材料的主题。逐项核对原文、链接、页码或行号、对应 Brief 问题和证据局限。两个场景分别核对常规报告与简洁的证据缺口报告，并记录调用次数和实际用量。

Tavily 在默认配置开启。`social-research` 与 `enterprise-research` 需显式加入 `enabled_plugins`，分别使用 `APIFY_TOKEN` 与 `QCC_API_KEY`。按需单独验收插件，验收主链时使用默认设置。

升级自定义 YAML 时，核对 `plan_model_max_tokens`、`brief_revision_model_max_tokens` 和 `final_report_model_max_tokens`。仓库默认值依次为 4096、4096 和 32768。自定义模型须支持所配置的输出上限。清理退役的 `rag_query_rewrite_*`、`summarization_model`、`summarization_model_max_tokens` 和 `max_content_length`。更早版本的 `memory.session_enabled`、`memory.working_memory_enabled` 和 `memory.offload_threshold` 亦应清理。 [配置字段](../../README.md#run-内记忆)

有只读访问权的验收者可核对根 journal 中先存在 `por.research_conclusion`，后出现 `por.generate_report`。从根原生结果读取综合结论和专业成果引用。

~~~powershell
.venv/Scripts/python.exe -c "import json,sys; from open_deep_research.workflow.dbos_config import native_client; result=native_client().retrieve_workflow(sys.argv[1]).get_result(); print(json.dumps(result['research'], ensure_ascii=False))" $runId
~~~

按阶段核对既有模型账本。专业 Agent 的阶段 ID 含角色名称与调用后缀，普通报告请求使用 `generate_final_report`。按 `por_domain.tool_calls.name` 汇总物理 RAG、网页和专项平台调用。SSE 的 `sdk_event` 中 `event=tool`、`status=returned` 携带 `output_chars`，表示传给模型的本次输出字符数。用量回执不完整时分别记录已尝试调用数与已知 Token。

~~~sql
SELECT stage_id, count(*) AS calls,
       sum((CAST(usage AS jsonb)->>'total_tokens')::int) AS known_tokens
FROM por_domain.model_attempts WHERE run_id = :run_id GROUP BY stage_id;

SELECT name, count(*) AS calls
FROM por_domain.tool_calls WHERE run_id = :run_id AND NOT internal GROUP BY name;
~~~

### 澜舟 V09 旧 Run 对照

下面的数字来自旧 Run 的 PostgreSQL 账本，包含首次运行及授权续跑。报告阶段有一次调用的 Token 回执不完整。

| 阶段 | 物理模型调用 | 已知输入 Token | 已知输出 Token |
| --- | ---: | ---: | ---: |
| Plan | 1 | 632 | 707 |
| Manager | 9 | 122,257 | 17,252 |
| Public Signal | 41 | 313,652 | 20,325 |
| Internal Knowledge | 55 | 315,799 | 32,282 |
| 旧报告阶段 | 4 | 80,766 | 49,152 |
| 合计 | 110 | 833,106 | 119,718 |

旧账本记录 28 次 RAG、4 次网页搜索和 3 次 Apify 调用，包括两次 Actor 工具和一次数据集读取。原日志记录 19 次查询改写的输出截断。阶段账本无法把专业角色内部的 Token 开销精确分配到 Apify、网页搜索或 RAG。

同批历史 MCP 结果离线重放清洗后，抖音运行回执从 13,413 字符变为 349，微博运行回执从 3,026 变为 512，数据集从 6,394 变为 2,902，清洗后仍有 10 项。数字按入记忆前的工具载荷计量。新执行的实际模型可见长度以 `output_chars` 统计。

### Web 与恢复验收

Web 使用另一个终端构建和启动，访问 FastAPI 输出的地址并在工作台配置已有操作者令牌。开发模式可改用 `npm --prefix frontend run dev` 与同一 API。

~~~powershell
npm --prefix frontend ci
npm --prefix frontend run build
uv run deep-research-web
~~~

正常顺序为入队、图片与 Plan、可选澄清、Brief 人工审批、Manager 复核及必要补研、研究结论提交、Markdown 生成、原子交付及 SSE 完成。`por status` 查看阶段和交付水位，`por inspect` 查看根 Step、调用账本和脱敏事件，Executor 的标准日志用于定位错误。确认 `status=completed`、`settlement=settled`、`events_complete=true`，浏览器断线重连后核对报告和终态。使用 History 检查同一 Run，核对来源、证据缺口和实际用量。

工作台的停止按钮提交取消。启用 Web API 后，也可用已有的 HTTP CLI。`PUBLIC_OPINION_API_TOKEN` 由用户的现有部署环境提供。

~~~powershell
uv run python -m open_deep_research.web.cli cancel $runId
uv run por status $runId --json
uv run por retry $runId
~~~

仅在 `retry_safe=true` 时按当前状态申请恢复。`por retry` 读取当前 `state_version`。审批后一直排队时，检查 Executor 版本、连库和等待人机交互的 owner 席位。报告失败时通过 `por inspect` 和 `retry_reason` 核对预算与失败阶段。授权续跑后检查 Manager 和两类取证的物理调用次数，确认仅失败切点之后的工作新增账单。出现 `interrupted` 时检查负责 Executor 的退出状态和模型用量账本。 [版本切换与故障处理](#应用版本切换)
