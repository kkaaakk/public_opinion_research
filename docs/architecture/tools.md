# Tools 模块说明

## 本页速览

| 项目     | 内容                                                                                                                       |
| -------- | -------------------------------------------------------------------------------------------------------------------------- |
| 阅读目标 | 理解 Public Opinion 业务 Agent 可调用工具如何注册、筛选、执行和失败兜底。                                    |
| 关键代码 | `src/open_deep_research/tools/__init__.py`、`src/open_deep_research/tools/manager.py`、`src/open_deep_research/tools/registry.py`、`src/open_deep_research/tools/rag_tool.py`、`src/open_deep_research/runtime/tool_executor.py` |
| 上游文档 | [Agent Loop 模块说明](agent-loop.md)                                                                                       |
| 下游文档 | [RAG 模块说明](rag.md)、[RAG 检索测试记录](../evaluation/rag-retrieval-test-records.md)                                    |

本文关注工具装配层和运行时行为；具体 RAG 检索实现请跳到 RAG 文档。

## 1. 模块定位

`ToolManager.discover()` 装配本地工具、全局 MCP 和插件，检查声明类型、名称与领域。`por.manager_catalog` 冻结工具名称、领域、描述、Schema 和内部工具标记，恢复时重建并核对目录。`ToolManager.bind()` 通过 SDK 的 `ToolContext` 取得该次调用的 Executor。

普通 Python 工具用 `@business_tool` 声明。官方 `@function_tool` 生成名称、描述、JSON Schema、参数校验和默认值。`ToolManager.bind()` 将 SDK 回调绑定到当前 ToolExecutor，执行器准入后调用原声明。`register_tool` 为已有声明附加可信的 `domain`、`internal` 与取消排空策略。MCP 使用同一绑定入口。

`utils.py` 和 RAG 公共入口继续提供已有的 Tavily、RAG LangChain 导出，供直接调用这些工具的客户端使用。

## 2. 核心工具

### 2.1 `rag_search`

位置：

- `src/open_deep_research/tools/rag_tool.py`

SDK 工具只公开 `query: str`。`rag_search_tool` 从 `ToolContext` 读取配置并调用共享检索函数。

职责：

- 读取运行时 `Configuration`。
- 检查 `rag_enabled` 与本地数据源配置。
- 把全局配置转换成 `RAGPipelineConfig`。
- 把原查询直接交给 `RAGPipeline.query()`。
- 返回合并后的文档原文及 SOURCE、分块 ID、页码、行号和其他可用定位信息。

ToolExecutor 检查有效命中，保存原文与引用，并在首次工具结果中交付可见证据。空搜索不生成证据引用，极端长度标记截断。

检索后端异常由共享工具执行器记录失败并返回错误信息。

```text
Local RAG search failed: ...
```

执行入口将该返回值记录为普通工具失败，SDK 可以继续推理。

### 2.2 `tavily_search`

位置：

- `src/open_deep_research/search/tavily.py`

职责：

- 至多执行 4 个不同查询，每个默认取 4 条，可通过工具参数调整为 1–5 条，合并后至多交付 8 个来源。
- 按规范化 URL 选取最完整的原文版本，再保留每个查询的原始排序轮询选取。重复 URL、重复正文和无效记录跳过当前候选，剩余名额由仍有有效结果的查询补足。
- 清理 HTML 导航、广告容器等标记。
- 返回来源链接、可用的标题、发布时间和作者，以及清理后的原文或 Tavily 原始搜索摘录。单来源正文至多 6,000 字符，整次文本至多 24,000 字符。

在 `search_api=tavily` 且 retrieval mode 允许 web search 时，装配为名为 `web_search` 的工具。

Apify 专项采集由 `social-research` 显式开启。Actor 的结果回执保留运行、状态和数据集定位信息。数据集读取保留帖子、评论、来源、发布时间、作者和互动量，清理重复字段、运行参数及重复记录。在声明允许时，单次 `get-dataset-items` 请求最多读取 12 项。企业 MCP 只折叠与结构化内容相同的文本副本。

### 2.3 Native Web Search

位置：

- `src/open_deep_research/tools/registry.py`

入口：

- `get_search_tool(search_api)`

当 `search_api=openai` 时，返回 OpenAI native web search tool schema。

当 `search_api=anthropic` 时，返回 Anthropic native web search tool schema。

这两个 provider-native 声明保留给兼容调用。业务 SDK Runtime 要求工具具备本地领域与受管的执行入口。`ToolManager.discover()` 会在装配时以 `TypeError` 拒绝这类声明。

### 2.4 Agent Loop 结束

模型根据证据决定是否继续调用检索、RAG、Skill 或 MCP 工具，并以原生最终输出结束 SDK Runner。每次模型和工具调用独立结算。专业工具校验成果并保存全文。Manager 通过原生 Step 获得摘要和成果引用。

`load_skill` 只返回研究方法，不计为外部检索能力；`has_external_research_tool()` 仅把它视为指导工具。

## 3. 工具装配流程

核心入口：

```python
async def get_all_tools(config: RunnableConfig)
```

位置：

- `src/open_deep_research/tools/registry.py`

装配顺序：

1. 调用 `get_retrieval_tools(config)` 加入检索工具。
2. 收集已有工具名，避免 MCP 工具重名。
3. 调用 `load_mcp_tools(config, existing_tool_names)` 加入 MCP 工具。
4. 返回最终工具列表。

## 4. Retrieval Mode 与工具选择

配置枚举：

```python
class RetrievalMode(Enum):
    WEB_ONLY = "web_only"
    RAG_ONLY = "rag_only"
    HYBRID = "hybrid"
```

工具选择规则位于：

- `get_retrieval_tools(config)`
- `rag_requested(configurable)`

规则：

| retrieval_mode | web_search          | rag_search                |
| -------------- | ------------------- | ------------------------- |
| `web_only`     | 取决于 `search_api` | 不启用                    |
| `rag_only`     | 不启用              | `rag_enabled=True` 时启用 |
| `hybrid`       | 取决于 `search_api` | `rag_enabled=True` 时启用 |

如果 `search_api=none`，则不加入 web search。

如果 `rag_enabled=False`，即使 `retrieval_mode=rag_only/hybrid` 也不会加入 `rag_search`。

## 5. MCP 工具接入

位置：

- `src/open_deep_research/mcp/tools.py`

核心函数：

- `load_mcp_tools(config, existing_tool_names)`
- `_load_server_tools(spec, existing_tool_names)`
- `fetch_tokens(config)`
- `get_mcp_access_token(...)`

传输使用 Agents SDK 0.24.0 官方客户端 `MCPServerStdio` 和 `MCPServerStreamableHttp`。`MCPServerSpec` 保存可信本地领域及连接参数。发现阶段通过短生命周期连接执行 `list_tools()`，再由 `MCPUtil.to_function_tool()` 生成原生 `FunctionTool`。`mcp/tool_wrapper.py` 的调用回调校验参数并为每次调用建立独立 SDK 连接。

社媒插件的 MCP URL 暴露 `zen-studio/douyin-search-scraper`、`zen-studio/rednote-search-scraper`、`zhorex/weibo-scraper` 和读取工具。服务端返回的专属工具名为 `username--actor-name`，参数由各 Actor 的 Schema 指定。SDK 可以显式调用 `get-actor-run` 查询本次 Actor 的状态，再使用 `get-dataset-items` 读取结果。

黑猫投诉使用微博 Actor 的 `complaints` 模式。企查查的 `qcc-company` 和 `qcc-risk` 属于 `public_signal` 的 `enterprise_information` 领域。它们与社媒采集共用工具预算，重跑可能产生额外外部费用。 [社媒与投诉采集](../guide/social-media-skill.md) · [企查查接入](../guide/enterprise-research.md)

MCP 声明使用服务端原始 `inputSchema` 构建 validator，领域由本地配置确定。工具获准后校验参数，字段错误作为普通工具错误返回 SDK，外部请求只在校验通过后发出。Python 工具沿用 SDK/Pydantic 校验。

兼容的单服务器配置对象（`mcp_config` 路径）：

```python
class MCPConfig(BaseModel):
    url: Optional[str]
    tools: Optional[List[str]]
    auth_required: Optional[bool]
```

加载条件：

- `mcp_config.url` 存在。
- `mcp_config.tools` 指定允许暴露的工具名。
- 如果 `auth_required=True`，必须能拿到 MCP token。
- MCP 工具与已有名称冲突时使用服务名前缀。

认证逻辑：

- 通过 Supabase access token 换取 MCP access token。
- 当前配置需要鉴权时在发现阶段交换令牌。

错误处理：

- 对 MCP `interaction required` 错误做用户友好包装。
- 连接失败时返回空工具列表，不中断主流程。

SDK 原生 MCP 声明提供服务方 Schema、协议状态和结构化结果。`mcp/tool_wrapper.py` 保留文本、`structuredContent` 以及错误、超时和断连的映射。业务工具要求文本或已支持的结构化结果。业务 Agent 通过 `ToolManager.bind()` 接入 MCP，所有调用进入现有工具权限和预算。 [Agents SDK 0.24.0 MCP 实现](https://github.com/openai/openai-agents-python/blob/v0.24.0/src/agents/mcp/util.py)

## 6. 业务 Agent 中的工具执行

1. `ToolManager.bind` 按当前 `ToolContext` 绑定 `ToolExecutor.invoke`。Manager 调用经过 `por.manager_tool`。实际执行时，`_perform` 复检领域、通过 BudgetManager 原子准入，再调用 SDK 声明。SDK 校验 Python 工具参数、填充默认值并运行原函数。MCP 回调校验服务方 Schema 后发起 SDK 请求。
2. Executor 根据完整结果判断取证状态并执行 L1，运行时保留模型可见全文或预览、引用和状态。同一 SDK 调用 ID 通过 Future 共享实际执行结果。普通工具错误返回 SDK，数据库、预算和取消等执行控制异常继续传播。
3. Manager 的 `Agent.as_tool()` 回调在 `por.manager_tool` 内启动独立的专业 Harness 和 Executor。SDK Runner 管理专业 Agent 的推理、并行工具调用和结构化成果。
4. 专业调用校验 SDK 最终输出并生成两字段 `SpecialistSettlement`。确认退出后把完整成果写入 `agent_memory`，随后由父 Step 提交成果和模型可见回执。DBOS 重放后 Manager 通过同一接收逻辑重建已接受引用。Step 未提交时，整个专业 Agent 从第一轮重跑，新的物理调用分别准入。 [恢复边界](dbos-deployment.md#故障恢复和用户重试)

Harness 在退出时关闭新准入，使用 `finish_owned` 保护有界等待。已宣布但尚未执行的 SDK 调用结为取消。超时时，Executor 返回仍在途的调用 ID，供子调用向父级和根报告未确认退出。此状态包括工具体已结束但仍在提交账本或 Step 的调用。 [取消与终态](dbos-deployment.md#故障恢复和用户重试)

### L1 工具原文与成果查询

有证据价值或超过 `memory.tool_result_max_chars` 的成功业务结果写入一条不可变原文。证据判断依据本地工具领域、工具名和完整结果。Tavily、RAG、企查查和实际社交数据集可提供证据。Actor 启动、状态、发现工具和 Skill 指令属于执行信息，大结果仍可引用。引用以 Run、角色、调用实例、SDK 工具调用 ID 和原文为输入生成。

| 内部工具 | 输入与返回 | 可见性 |
| --- | --- | --- |
| `get_tool_result` | `result_ref`、`offset`、`limit`。默认每页 6,000 字符，最多 12,000。 | 当前调用成功保存的结果，或已接受成果公开且调用者有权查看的证据引用。 |
| `get_research_result` | 成果 ID、`section=full/markdown`、`offset`。每页最多 12,000 字符，返回 `next_offset` 和 `total_chars`。 | Manager 接受的本 Run 成果，经角色授权后从 `agent_memory` 读取。 |

两项查询与 L2 共用 Harness 的引用可见规则。查询保留内部工具的明细记录及单次 Agent 的 32 次上限，免占业务工具和搜索额度。分页内容直接作为查询结果返回，原来的存储引用保持有效。

## 7. 业务工具与搜索准入

BudgetManager 在事务内依次锁定 Run 请求和预算行。已准入的业务调用消耗一次工具额度，可信工具名或目录声明标识的搜索同时消耗一次搜索额度。失败和取消保留已扣次数，结算只更新明细状态。短时账本写入故障在现有恢复窗口内重试同一调用回执。内部查询仍校验权限并写明细，适用每次 Agent 调用的内部工具数量上限。Manager 的专业 Agent Tool 由 `por.manager_tool` 跟踪，子 Agent 发起的实际模型和工具调用正常计费。独立报告生成沿用统一模型准入。成功工具的 SDK 事件记录 `output_chars`。

## 8. 工具提示词

当前入口 `build_dynamic_tool_prompt(tools, configurable)` 根据本次实际绑定的工具列表按领域生成名称与简短说明。 [工具注册表](../../src/open_deep_research/tools/registry.py)

业务角色调用链：

1. `discover_role_tools` 委托 `ToolManager.discover()` 根据配置装配工具，再按角色的 `allowed_domains` 过滤，未知或未分类领域默认拒绝。 [角色工具装配](../../src/open_deep_research/runtime/business_agent.py)
2. `_role_tool_prompt` 把筛选后的同一工具列表传给 `build_dynamic_tool_prompt`，补充角色领域及实际工具名称白名单。 [角色工具提示词](../../src/open_deep_research/runtime/business_agent.py)
3. `PublicOpinionAgentSpec.format_system_prompt` 将生成的 `retrieval_tool_prompt` 注入角色系统提示词。 [角色规范](../../src/open_deep_research/public_opinion_agents/base.py)

动态说明要求模型根据已检索证据判断是否继续检索，并在证据足够时用普通最终回复结束；只有实际列表包含 `rag_search` 时，才加入基于 SOURCE 引用作出本地知识或记忆声明的约束。允许 RAG 的角色若没有取得 `rag_search`，`_role_tool_prompt` 会说明内部资料或审批依据缺失时应明确标记，避免编造。

`retrieval_mode` 控制前置工具装配，两位取证角色的提示词使用实际绑定的工具列表。 [角色工具隔离测试](../../tests/test_public_opinion_tool_permissions.py) · [角色提示词契约测试](../../tests/test_public_opinion_agents.py)

## 9. 扩展新工具

1. 在对应业务模块实现工具函数。第一个参数声明为 SDK 的 `ToolContext`，其余参数用 Python 类型和默认值生成模型可见 Schema。
2. 用 `@business_tool(domain=...)` 声明。SDK 校验参数并执行函数。同步函数由 SDK 放入线程，Executor 在取消时等待该线程收尾。业务函数从 `context.context.tool_executor.runtime_config` 读取运行配置。
3. 将声明加入本地工具集合；`ToolManager` 按角色领域白名单筛选并绑定，无需新增第二个注册表或执行器。
