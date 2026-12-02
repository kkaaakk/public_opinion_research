# 🔬 Public Opinion Research

基于 DBOS、OpenAI Agents SDK、RAG 和 MCP 的企业舆情风险研究与处置辅助系统。支持多模型提供商、多种搜索工具和 MCP (Model Context Protocol) 服务器。在原版 [Open Deep Research](https://github.com/langchain-ai/open_deep_research) 基础上，扩展了企业知识 RAG、舆情分析、社交媒体监控和可追溯来源记录等能力。

## 当前架构

FastAPI 和 `por run` / `por smoke` 通过同一 RunClient 和 DBOSClient 提交任务。`por.run` 在 owner 分区内执行图片理解、Plan、澄清及 Brief 审批。获批后，Manager 经 DBOSRunner 调度公开舆情和内部知识取证，自行复核证据并让 Report Agent 起草或修改报告。三个专业 Agent 使用 SDK 原生 Runner。根验证 Manager 的结构化审核结果，再交付终稿。

`por.events` 交付原生 Stream，`por.finalize` 处理取消、清算和授权恢复。PostgreSQL 保存 Journal、请求和账本。应用版本为 `por-manager-v8`，SDK Runtime 为 `sdk-manager-v7`。旧版 Journal 由匹配发行版排空，历史报告按 Run ID 保留。 [执行架构](docs/architecture/agent-loop.md) · [部署和恢复](docs/architecture/dbos-deployment.md) · [第 04 轮审计](docs/audits/harness-simplification-round04.md)

## 🆕 扩展功能

### 📚 本地 RAG 知识库
独立运行的本地 RAG 流程，支持文档加载、语义检索、混合召回和重排序：
- **知识源**: Markdown / JSON / PDF / 图片 / 源码文件
- **向量存储**: Milvus / FAISS / Chroma
- **混合检索**: 向量 + BM25 + RRF 融合
- **多模态**: OCR + Vision 图片理解和查询
- **MCP Server**: 暴露 `rag_search` / `rag_ensure_indexed` / `rag_status` 等工具

### 📰 舆情分析 Agent
面向品牌/产品舆情监控的多智能体系统：
- `PublicSignalAgent` — 舆情信号采集
- `InternalKnowledgeAgent` — 内部知识检索
- `report_agent` — 证据综合、舆情分析、风险评估、应对策略与完整 Markdown 报告
- Manager — 调度取证和补研，复核证据并审核报告
- 内置知识库：合规文档、FAQ、历史案例、PR 预案

### 📱 外部公开信息
- `social-research` 通过 Apify 官方托管 MCP 采集小红书、抖音、微博和黑猫投诉
- 显式启用 `enterprise-research` 后，可通过企查查官方 MCP 核对企业登记、股权关系和公开风险记录
- `public_signal` 按需加载取证 Skill。插件工具与 Tavily 一起经 `BusinessTool` 进入 `ToolExecutor`

### 💰 预算管理
- 当前 Run 的模型、业务工具和搜索调用共用原子准入。报告和状态查询展示实际用量。
- Token 按供应商实际 Usage 结算。达到任一适用上限后，下一次相关调用终止 Run。

## 🚀 快速开始

### 1. 克隆并激活虚拟环境

```bash
git clone https://github.com/kkaaakk/public_opinion_research.git
cd public_opinion_research
uv venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
```

### 2. 安装依赖

```bash
uv sync --locked
```

开发与离线测试安装 `uv sync --extra dev --locked`；运行学习笔记本时增加
`--extra notebooks`。评测脚本可能调用付费模型，请先阅读对应目录说明。

开发工具默认将缓存统一写入项目 `.tmp/`，本地终端、Codex 和 CI 使用同一份 `pyproject.toml`：

| 工具 | 默认位置 |
| --- | --- |
| pytest | `.tmp/pytest-cache/` |
| pytest-benchmark | `.tmp/benchmarks/` |
| Ruff | `.tmp/ruff-cache/` |
| Mypy | `.tmp/mypy-cache/` |

无需手动传缓存参数。pytest-benchmark 使用项目 `addopts`，测试配置钩子在插件初始化前将默认位置锚定到项目根目录；显式指定其他 benchmark storage 仍有效。Mypy 使用配置目录变量，避免从子目录运行时产生另一套缓存。缓存均被 `.gitignore` 排除。

在项目根目录执行离线检查，例如：

```powershell
.venv/Scripts/python.exe -m pytest --disable-socket --allow-unix-socket --allow-hosts=127.0.0.1,::1
.venv/Scripts/python.exe -m ruff check --select E,F,I --ignore E501 src/open_deep_research tests/conftest.py (Get-ChildItem tests/test_*.py | ForEach-Object { $_.FullName })
$env:MYPYPATH = Join-Path (Get-Location) 'src'
.venv/Scripts/python.exe -m mypy --explicit-package-bases --follow-imports=skip --ignore-missing-imports src/open_deep_research
```

Mypy 的既有错误基线仍会返回非零；缓存配置不改变检查规则或测试选择。配置语义可查阅官方 [pytest](https://docs.pytest.org/en/stable/reference/reference.html#confval-cache_dir)、[pytest-benchmark](https://pytest-benchmark.readthedocs.io/en/stable/usage.html)、[Ruff](https://docs.astral.sh/ruff/settings/#cache-dir) 和 [Mypy](https://mypy.readthedocs.io/en/stable/config_file.html#confval-cache_dir) 文档。

### 3. 配置凭据与业务配置

```bash
cp .env.example .env
# 编辑 .env，只填写 API Key、数据库连接和认证凭据
```

业务配置只来自 `config.yaml`；`config.smoke.yaml` 通过 `extends` 继承正式配置，
只覆盖低成本端到端测试需要缩减的字段。`.env` 不再控制模型、RAG、插件或预算开关；
旧的 `RESEARCH_MODEL`、`RAG_ENABLED`、`ENABLED_PLUGINS` 等变量会被忽略，可以删除。
未知配置字段会直接报错，缺失的模型凭据和显式启用的插件依赖会在运行前失败。

`tracing_enabled` 是 Executor/Web 进程启动时的追踪意图，只由 YAML 决定；
`POR_TRACING_ENABLED` 不再覆盖它。Run 冻结快照会记录该值，但不会重新初始化
进程级 Tracing；正式 Run 与 smoke Run 共用一个 Executor 时共享同一追踪状态，
需要独立关闭 smoke 追踪时应使用单独的 Executor 进程和 `config.smoke.yaml`。

正式配置默认启用本地 OCR 多模态；如果机器没有 Tesseract，`por doctor` 会报
`ERROR`，此时安装 Tesseract 或在 `config.yaml` 中显式设置
`rag_multimodal_provider: disabled`。`config.smoke.yaml` 已关闭多模态。

```powershell
por doctor
```

`por doctor` 检查正式配置、模型凭据、检索服务、RAG 后端、插件/MCP、预算/超时以及
PostgreSQL/DBOS 状态，并打印最终生效配置摘要。`ERROR` 时不会提交研究。

### 4. 启动 DBOS Executor，然后从终端运行

按 [DBOS 部署说明](docs/architecture/dbos-deployment.md) 准备 PostgreSQL 并初始化，
启动一个 Executor（Web 服务不是必需入口）：

```powershell
.venv/Scripts/python.exe -m open_deep_research.web.executor --executor-id workstation-1
```

CLI 直接调用 `RunClient`，经 `DBOSClient` 入队，不经过 FastAPI：

```powershell
por run "调研某品牌近期舆情"
por status <run-id>
por inspect <run-id>
por approve <run-id>
por clarify <run-id>
por report <run-id>
por retry <run-id>
```

`por approve` 和 `por clarify` 默认为本次操作生成 UUID，并在发送前打印 Key 和交互版本。
成功返回表示消息已提交。用 `por status <run-id>` 查看实际操作结果。
需要重发时，传入原 `--key` 和 `--version`，并保留原操作参数和正文。
AI 修改失败后若要再执行一次，使用新 Key，可省略 `--key` 让 CLI 生成。 [人工交互协议](docs/architecture/research-brief.md#persistent-human-interaction)

首次真实端到端验证使用 `por smoke "调研某品牌近期舆情"`。它固定读取
`config.smoke.yaml`，但仍然走完整的 RunClient → DBOS → Executor → Agents SDK 链路。
`run`/`smoke` 只接受研究主题、Run ID、审批和澄清内容等业务数据，不接受
`--model`、`--rag`、`--mode` 等配置覆盖参数。

### 5. 人工验收

运行 `uv run por doctor --config config.smoke.yaml`，再提交一项范围明确的 `por smoke`。Smoke 同样需要核对并批准当前 Brief。用 `por status` 查看阶段，`por inspect` 核对模型、工具和事件，`por report` 读取报告。真实验收及失败处理见 [人工验收步骤](docs/architecture/dbos-deployment.md#人工验收)。

## 🔭 可观测性与预算

DBOS Journal、Step 和 Stream 持久化执行、阶段、错误和重试。研究历史、证据及调用明细共用 Run ID。
BudgetManager 在 PostgreSQL `por_domain.run_budget` 维护当前 Run 用量。SDK Hooks 提供角色执行事实，模型尝试记录实际 Usage 和用量完整性。OpenTelemetry 可按进程启用，只导出经过筛选的诊断信息。LangSmith 仍可用于 RAG 等非模型业务追踪。
详见 [观测说明](docs/architecture/observability.md)。

## 🧩 模块结构

```
src/open_deep_research/
├── configuration.py            # 配置字段、类型与校验
├── config_file.py              # config.yaml / config.smoke.yaml 加载与 Run 快照
├── preflight.py                # 启动前检查（doctor / run / smoke）
├── cli.py                      # por 终端入口（直达 RunClient）
├── state.py                    # 四个业务状态域与消息
├── prompts.py                  # 系统提示词
├── utils.py                    # 旧工具导入路径的兼容导出
├── budget.py                   # Run 预算准入与结算
├── workflow/                   # DBOS 编排、持久步骤、纯状态归并与业务服务
├── runtime/                    # SDK Runner 装配、Context Harness 与滚动压缩
├── public_opinion_agents/      # 两个研究 Agent 的提示词、权限与输出合同
├── rag/                        # 企业知识加载、索引、向量/关键词检索与重排
├── models/                     # 共享 SDK Model 工厂与供应商协议
├── llm/                        # 有界 SDK 生成、上下文窗口和错误处理
├── search/                     # Tavily 搜索与网页摘要
├── mcp/                        # 协议连接、工具命名和领域准入
├── observability/              # 可选 LangSmith 业务观测
├── tools/                      # 工具注册与 RAG 工具
└── web/                        # FastAPI、Run/History/SSE、Executor、CLI 与静态 UI
```

示例报告统一保存在 [docs/examples](docs/examples/arxiv.md)；`examples/rag_local_search.py` 是本地检索示例。历史迁移、评测基线和学习资料保留原有版本边界，清理范围见 [仓库审计](docs/audits/post-sdk-repository-cleanup.md)。

## ⚙️ 核心配置

### LLM 模型

| 角色 | `config.yaml` 默认模型 | 说明 |
|------|------------------------|------|
| Research / Plan / Review / Analysis | `deepseek:deepseek-flash` | 双研究 Agent、Brief、Review、风险评估与回应策略 |
| Final Report | `deepseek:deepseek-flash` | 最终报告生成 |
| Summarization / RAG rewrite / Rolling compaction | `volcengine:doubao-seed-2-0-mini-260428` | 高频辅助调用 |
| Vision | `volcengine:doubao-seed-2-0-mini-260428` | 图片理解与 RAG 多模态 |

模型引用采用 `provider:model`。Manager 与专业 Agent 共用研究模型，Plan、Review、终稿和摘要通过相同的 SDK Model 工厂执行有界生成。真实调用统一记账，终稿另有模型和输出上限。 [供应商兼容范围](docs/architecture/model-providers.md)

### 搜索 API

当前 SDK 研究路径使用 [Tavily](https://tavily.com/)。`config.yaml` 中
`search_api: tavily` 且 `TAVILY_API_KEY` 缺失时，`por doctor` 与 `por run` 会在提交前失败。

### RAG 配置示例

RAG 的开关、模式、Embedding、VectorStore、Reranker、索引路径和多模态统一在
`config.yaml` 的 `rag_*` 字段中配置；Python `Configuration` 只解析和校验这一份快照：

```yaml
rag_enabled: true
retrieval_mode: hybrid          # web_only / rag_only / hybrid
rag_knowledge_base_paths: [data/knowledge/public_opinion]
rag_top_k: 4
rag_embedding_provider: sentence_transformers
rag_vectorstore_provider: milvus
rag_reranker_provider: cross_encoder
rag_multimodal_enabled: true
rag_query_rewrite_enabled: true
```

### Run 内记忆

每次专业调用都有自己的 SDK 历史。补研使用当前任务、获批 Brief 和已接受成果引用。Manager 收到成果摘要及引用，可分页查阅完整正文。L1 在工具返回前保存原文。L2 滚动生成摘要和研究进度，并保护旧历史、摘要或进度中出现的可读引用。 [记忆与执行架构](docs/architecture/agent-loop.md#run-内记忆与上下文)

| 配置 | 默认值与作用 |
| --- | --- |
| `memory.tool_result_max_chars` | `2400`。成功工具结果超过该字符数时以预览和引用进入 SDK。有证据价值的小结果也保存原文，并向 SDK 返回全文和引用。 |
| `memory.tool_result_preview_chars` | `480`。大结果预览的正文字符数，须小于单次结果阈值。 |
| `memory.compression_enabled` / `memory.compact_threshold` | `true` / `0.80`。启用 L2 并按扣除固定输出空间后的窗口计算触发占用率。 |
| `memory.recent_model_turns` | `3`。保留的最近完整模型交互轮次。 |
| `rolling_compaction_model` / `rolling_compaction_model_max_tokens` | 历史摘要与研究进度共用的模型和单次输出上限。 |
| `context_capacity_tokens` | 应用上下文窗口。未设置时按模型解析，未知别名默认 `32768`。 |

### 预算和 SDK 轮次

预算上限随 Run 冻结，Plan、报告、专业 Agent、压缩和工具内推理使用同一组额度。模型、业务工具和搜索次数在准入时扣减，搜索占用两种工具次数。Input 和 Output Token 在结算时累计，并行请求可能超过软上限。Manager 派出的专业 Agent Tool 和内部查询工具免于业务工具计数。关闭 `budget_enabled` 仍记录实际用量。SDK 轮次、上下文窗口和每次输出长度继续作为模型执行约束。

```yaml
budget_enabled: true
max_model_calls: 120
max_tool_calls: 160
max_search_calls: 120
max_input_tokens: 4000000
max_output_tokens: 400000
manager_max_turns: 10
specialist_max_turns: 10
```

## 🖥️ RAG MCP Server

独立启动 RAG MCP 服务：

```bash
# stdio 传输
python -m open_deep_research.rag.mcp_server

# HTTP 传输
python -m open_deep_research.rag.mcp_server --transport streamable-http --host 127.0.0.1 --port 8000
```

暴露的工具：
- `rag_search` — 检索本地知识库
- `rag_ensure_indexed` — 构建/刷新索引
- `rag_status` — 查看索引状态
- `rag_list_sources` — 列出知识源
- `rag_reset_cache` — 重置缓存

## 🌐 Web 研究工作台

工作台支持图片输入、澄清、Research Brief 审批、报告阅读与导出、会话延续、历史检索、企业知识库和执行账本。新建研究可单独启用 RAG。`config.yaml` 管理模型、角色和预算。所有新 Run 必须批准当前 Brief。

首次部署或从现有数据库升级时，在配置好 `DBOS_DATABASE_URL` 后运行一次初始化命令，安装与 Run 一起保留的图片表。然后在不同终端启动 Executor、FastAPI 和开发前端。 [DBOS 部署与保留](docs/architecture/dbos-deployment.md)

```powershell
uv sync --extra dev --locked --python 3.11
uv run deep-research-executor --initialize-only
uv run deep-research-executor --executor-id workstation-1
uv run deep-research-web
```

```powershell
npm --prefix frontend ci
npm --prefix frontend run dev
```

打开 Vite 输出的地址，在系统设置中验证 `PUBLIC_OPINION_API_TOKEN`。Vite 将 `/api` 代理到本机 FastAPI。正式部署先执行 `npm --prefix frontend run build`，再启动 FastAPI，从 `/` 提供静态站点。构建产物可随 Python wheel 交付，正式部署无需运行 Node.js。CLI 可独立于前端使用。 [前端与 Web API](frontend/README.md)

## 📱 公开信息取证插件

在 `.env` 配置 `APIFY_TOKEN` 后，默认启用的 `social-research` 提供小红书、抖音、微博和黑猫投诉 Skill。Agent 加载对应 Skill，直接调用平台专属 Actor 工具，并以运行回执查询结果数据集。 [社媒与投诉采集指南](docs/guide/social-media-skill.md)

在 `.env` 配置 `QCC_API_KEY`，再在 `config.yaml` 的 `enabled_plugins` 中加入 `enterprise-research`。其 `qichacha` Skill 指导企业主体识别、工商及公开风险取证。启用插件需要通过凭据预检。 [企查查接入与验收](docs/guide/enterprise-research.md)

## 📊 数据目录

```
data/
├── knowledge/public_opinion/   # 舆情知识库
│   ├── compliance/             #   合规文档
│   ├── faq/                    #   常见问题
│   ├── historical_cases/       #   历史案例
│   ├── pr_playbooks/           #   PR 预案
│   └── product_docs/           #   产品文档
└── indexes/rag/                # RAG 索引（可重建）
```

## 🧪 测试

```bash
# 默认离线验证（不读取仓库 .env，不访问真实外部服务）
python -m pytest

# Active production source lint
python -m ruff check --select E,F,I --ignore E501 src/open_deep_research tests/conftest.py tests/test_*.py

# 编译与 import smoke
python -m compileall -q src/open_deep_research
python -c "import open_deep_research.runtime; import open_deep_research.rag; import open_deep_research.workflow"

# 需要网络下载模型或外部基础设施的集成测试
python -m pytest -m integration

# RAG 检索评估
python tests/evaluate_rag_retrieval.py

# 舆情 Agent 测试
pytest tests/test_public_opinion_agents.py

# 插件、Skill 与 Apify MCP 装配测试
pytest tests/test_plugins.py

# 预算守卫测试
pytest tests/test_budget.py
```

## 📖 文档

VitePress 文档站：`docs/`

```bash
cd docs
npm install
npx vitepress dev
```

## 📝 许可证

MIT License — 详见 [LICENSE](LICENSE)

## 🙏 致谢

本项目基于 [LangChain AI / Open Deep Research](https://github.com/langchain-ai/open_deep_research) 扩展开发。
