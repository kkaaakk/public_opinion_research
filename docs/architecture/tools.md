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

`ToolManager.discover()` 装配本地工具、全局 MCP 和插件，检查声明类型、名称与领域。`por.manager_catalog` 冻结模型可见的条目及 effect，恢复时重建并核对目录。`ToolManager.bind()` 通过 SDK 的 `ToolContext` 取得该次调用的 Executor。

普通 Python 工具用 `tools/__init__.py:business_tool` 声明：它调用官方 `@function_tool` 生成名称、描述、JSON Schema、参数校验和默认值，并自动把业务函数交给 `ToolExecutor.execute`，业务函数不再显式编排执行器。`register_tool` 仍可为已有声明只附加 domain、effect 与取消排空策略。MCP 工具由官方 `MCPServerStdio` / `MCPServerStreamableHttp` 与 `MCPUtil.to_function_tool()` 生成同等声明，并进入同一执行层。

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
- 解析当前 `conversation_id` 与 `user_id`，用于 MySQL memory 范围过滤。
- 可选调用 query rewrite，把用户问题改写成更适合向量检索和 BM25 的查询。
- 调用 `RAGPipeline.query()`。
- 返回带 SOURCE、CHUNK ID、METADATA、EXCERPT 和 Sources 列表的纯文本上下文。

返回的带引用文本由 SDK 配对为工具输出。Harness 收集证据，并为报告服务生成消息投影。

失败时不会抛出到 agent loop，而是返回：

```text
Local RAG search failed: ...
```

执行入口将该返回值记录为普通工具失败，SDK 可以继续推理。

### 2.2 `tavily_search`

位置：

- `src/open_deep_research/search/tavily.py`

职责：

- 用 Tavily 执行多个 web query。
- 按 URL 去重。
- 对 raw content 调用 summarization model 生成摘要。
- 返回包含 SOURCE、URL、SUMMARY 的文本。

在 `search_api=tavily` 且 retrieval mode 允许 web search 时，装配为名为 `web_search` 的工具。

### 2.3 Native Web Search

位置：

- `src/open_deep_research/tools/registry.py`

入口：

- `get_search_tool(search_api)`

当 `search_api=openai` 时，返回 OpenAI native web search tool schema。

当 `search_api=anthropic` 时，返回 Anthropic native web search tool schema。

这两个 provider-native 声明保留给兼容调用。业务 SDK Runtime 只接收本地可观测工具：这类声明没有本地领域、Effect 与持久调用，`ToolManager.discover()` 会在装配阶段以 `TypeError` 拒绝，而不是在 Runtime 里才失败。

### 2.4 Agent Loop 结束

业务 Agent 没有专用的反思工具或完成信号工具。模型自主决定是否继续调用检索、RAG、Skill 或 MCP 工具；当证据足够时，模型输出普通最终回复，SDK Runner 按默认 `run_llm_again` 行为结束循环。随后现有 `_finish()` 仍会整理角色研究报告并返回 `AgentRuntimeResult`。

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

传输使用 Agents SDK 0.24.0 官方客户端 `MCPServerStdio` / `MCPServerStreamableHttp`。`MCPServerSpec` 保存可信本地策略（`domain`、`effect`）和连接参数；发现阶段用短生命周期连接执行 `list_tools()`，再由 `MCPUtil.to_function_tool()` 生成原生 `FunctionTool` 声明。`mcp/tool_wrapper.py` 只替换 `on_invoke_tool`，让每次调用重新建立连接并进入现有 `ToolExecutor.execute()`。服务方 `annotations` 不会改变领域或 Effect。

社媒插件默认使用 Apify 的专属 Actor 工具：插件 MCP URL 的 `tools` 参数直接列出 `zen-studio/douyin-search-scraper`、`zen-studio/rednote-search-scraper`、`zhorex/weibo-scraper` 和读取 helper。MCP server 返回的工具名是 `username--actor-name`，其 `inputSchema` 就是该 Actor 的业务输入（含 `enum`、`required` 等约束）。`_load_server_tools` 将 Actor 工具标记为 `protected` 并保留 Run ID 回执路径；`get-actor-run`、`get-dataset-items`、`get-key-value-store-record` 为 `read`，`abort-actor-run` 等非 Actor 写入保持 `protected`。通用 `search-actors` / `fetch-actor-details` / `call-actor` 不再出现在社媒插件中。

黑猫投诉使用同一个微博 Actor 的 `complaints` 模式。企查查官方的 `qcc-company`、`qcc-risk` 属于 `public_signal` 的 `enterprise_information` 领域。它们消耗外部积分的查询沿用通用 `protected` 操作回执和未知结果处理。 [社媒与投诉采集](../guide/social-media-skill.md) · [企查查接入](../guide/enterprise-research.md)

`mcp/tool_wrapper.py` 在声明期用服务端原始 `inputSchema` 构建 `jsonschema` validator，并在每次调用进入 `ToolExecutor.execute()` 的外部操作边界前校验模型参数。校验失败作为普通工具错误返回模型，不创建 `operations`、不发起 MCP 请求，也不触发 `ExecutionControlError`；本地 Python 工具继续使用 SDK/Pydantic 校验。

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

业务路径使用 SDK 原生 MCP 声明取得服务方 Schema、协议状态和结构化结果。`mcp/tool_wrapper.py` 将文本、`structuredContent`、`isError`、超时和断连映射到现有执行契约；非文本多模态结果会被明确拒绝。SDK 的 `Agent.mcp_servers` 会由 Runner 直接发现并调用 MCP 工具，跳过当前的工具预算、专业 ToolExecutor 和 Operations 回执，因此业务 Agent 不直接使用该入口。 [Agents SDK 0.24.0 MCP 实现](https://github.com/openai/openai-agents-python/blob/v0.24.0/src/agents/mcp/util.py)

## 6. 业务 Agent 中的工具执行

1. Manager 的 SDK `Agent.as_tool()` 回调在 `por.manager_tool` Step 内启动独立的专业 Context 与 Executor。SDK 的原生 Runner 管理子模型、业务工具并行、参数和输出。
2. `ToolExecutor.invoke` 复检领域，原子登记预算，委托 SDK 验参。`execute` 在真正调用受保护工具前取得 Operation，结算实际结果。相同 SDK 调用 ID 在单次尝试内去重。
3. Manager Tool Step 提交时保留结构化输出、模型可见的摘要引用、角色记忆引用及预算增量。重放时恢复结果与 State，不运行子 Hooks 或调用供应商。子工具和子模型没有独立检查点。
4. 未提交的专业 Step 重新推理并按实际尝试记账。外部身份含根 Run、Manager Step、工具名、规范参数和同参数的出现序号。序号区分合法重复请求，实际尝试 ID 区分账单。对已有 Apify 回执执行只读查询，直到核对完才允许发出不同的保护操作。
5. 已确认未发出的 Operation 可以重新认领。旧返回无可再查询结果、或外部效果仍未知且无回执时停止。应用保存原始回执用于核对。 [恢复边界](dbos-deployment.md#故障恢复和用户重试)

SDK 取消可以早于业务收尾。Context Harness 关闭新准入，等待已实际进入 Executor 的 Future，在宽限内结算。SDK 已宣布而未进入执行器的调用终态为取消。具有未确认效果的退出标为未决。

## 7. Budget Guard 对工具的影响

`ToolExecutor` 和 `budget.py` 共用 `max_tool_calls` 和 `max_search_calls`。正式 Run 中每一次准入的工具调用都会写入 `por_domain.tool_calls`，预算开关只决定是否检查上限，不决定是否记账。已接纳的并发工具在首次等待前占用额度，超限调用会得到配对错误。重复调用和已提交的 Step 各自复用原结果，已记账增量随恢复回执在当前调用中重建一次。 `web_search` 与 `rag_search` 计入检索配额。受保护工具另外写入 `por_domain.operations`，并通过 `tool_call_id` 外键归属到发起它的工具调用。记忆工具以 `internal=true` 登记，保留计数并受每次 Agent 调用的数量限制。摘要模型通过同一物理账本准入，另为下一次业务模型调用保留额度。

## 8. 工具提示词

当前入口是 [`build_dynamic_tool_prompt(tools, configurable)`](https://github.com/kkaaakk/public_opinion_research/blob/534c74a6ccab829fcca0bc8947df3a949665f8c4/src/open_deep_research/tools/registry.py#L258)，根据本次实际绑定的工具列表按领域生成名称与简短说明。

业务角色调用链：

1. [`_business_agent_tools`](https://github.com/kkaaakk/public_opinion_research/blob/534c74a6ccab829fcca0bc8947df3a949665f8c4/src/open_deep_research/runtime/business_agent.py#L194) 委托 `ToolManager.discover()` 根据配置装配工具，再按角色的 `allowed_domains` 过滤，未知或未分类领域默认拒绝。
2. [`_role_tool_prompt`](https://github.com/kkaaakk/public_opinion_research/blob/534c74a6ccab829fcca0bc8947df3a949665f8c4/src/open_deep_research/runtime/business_agent.py#L173) 把过滤后的同一工具列表传给 `build_dynamic_tool_prompt`，补充角色领域及实际工具名称白名单。
3. [`PublicOpinionAgentSpec.format_system_prompt`](https://github.com/kkaaakk/public_opinion_research/blob/534c74a6ccab829fcca0bc8947df3a949665f8c4/src/open_deep_research/public_opinion_agents/base.py#L28) 将生成的 `retrieval_tool_prompt` 注入角色系统提示词。

动态说明要求模型根据已检索证据判断是否继续检索，并在证据足够时用普通最终回复结束；只有实际列表包含 `rag_search` 时，才加入基于 SOURCE 引用作出本地知识或记忆声明的约束。允许 RAG 的角色若没有取得 `rag_search`，`_role_tool_prompt` 会说明内部资料或审批依据缺失时应明确标记，避免编造。

第五轮删除了已弃用且无调用方的静态 helper `get_research_tool_prompt(configurable)`：四角色运行链只使用上述动态入口，静态模板会与实际绑定工具集合脱节。`retrieval_mode` 控制前置工具装配，提示词最终以角色过滤后的实际工具集合为准。

现有契约验证可参见 [角色工具隔离测试](https://github.com/kkaaakk/public_opinion_research/blob/534c74a6ccab829fcca0bc8947df3a949665f8c4/tests/test_public_opinion_tool_permissions.py#L53)、[角色 prompt 契约测试](https://github.com/kkaaakk/public_opinion_research/blob/534c74a6ccab829fcca0bc8947df3a949665f8c4/tests/test_public_opinion_agents.py#L59) 和 [无 RAG 图消费测试](https://github.com/kkaaakk/public_opinion_research/blob/534c74a6ccab829fcca0bc8947df3a949665f8c4/tests/test_graph_consumer_without_rag.py#L27)；后者验证缺失 RAG 提示及实际工具白名单进入模型上下文。

## 9. 扩展新工具

1. 在对应业务模块实现工具函数。第一个参数声明为 SDK 的 `ToolContext`，其余参数用 Python 类型和默认值生成模型可见 Schema。
2. 用 `@business_tool(domain=..., effect=...)` 声明工具。它复用官方 `@function_tool` 生成的 Schema、校验和默认值，并自动在 SDK 校验之后调用 `ToolExecutor.execute`；业务函数只实现业务逻辑。同步业务函数由 Executor 放入线程，并自动启用取消等待。需要运行配置的业务函数在函数体内通过 `context.context.tool_executor.tool_config(context)` 读取，此时受保护操作已经登记。
3. 将声明加入本地工具集合；`ToolManager` 按角色领域白名单筛选并绑定，无需新增第二个注册表或执行器。
