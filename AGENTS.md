# Public Opinion Research development guide

## Current architecture and migration boundary

The FastAPI and CLI Run API enqueue `por.run`, `por.events` and `por.lifecycle`.
`por.run` owns image intake, metered Brief planning and native clarification/approval. An approved
Brief enters the Manager Agent via official DBOSRunner 0.3.0. Public Signal and
Internal Knowledge are native SDK Agent Tools on OpenAI Agents SDK 0.24.0.
The Manager returns text. The Harness adds the successful specialist references to
`ManagerResult`. The root commits it, then generates and delivers Markdown in
separate metered and delivery steps. Read [the migration audit](docs/audits/manager-agent-finalization.md),
[the execution architecture](docs/architecture/agent-loop.md) and
[deployment](docs/architecture/dbos-deployment.md) before changing those boundaries.

The application version is `por-manager-v13` and SDK Runtime is `sdk-manager-v12`.
Older journals, including v5 through v12, require their matching release to drain
or recover. Existing historical records remain available through read-only
projections. The DBOS journal and native status own execution. Lifecycle handles
terminal confirmation, cancellation and authorized rewind, once per failure
generation. Business persistence records cancellation intent and retry
authorization. BudgetManager owns current Run totals in `por_domain.run_budget`
and physical call receipts.

`@business_tool` declares the SDK FunctionTool and trusted domain.
`ToolManager` discovers and binds the catalog. `ToolExecutor` owns permission, tool invocation, observation and
`por.manager_tool`. It uses BudgetManager to admit physical calls and saves
successful tool results and native specialist outputs once in Run-scoped
`agent_memory`. It returns the first page to the SDK after saving the original.
Memory tools return requested pages under the existing reference grants. DBOS
journals the tool outcome and reference, including the returned page for a
Manager memory read. A committed tool replays its result.
An uncommitted tool runs the whole child SDK Runner again and counts each actual
attempt. The child has independent Context. Apify Actor
status and dataset reads are normal SDK tools. The single specialist invocation
is the recovery unit.

The Workflow passes the approved Brief explicitly. Every Agent call owns a fresh
Harness for tool records, reference grants, model turns and actual Usage.
The input filter compacts complete old SDK turns into structured research
progress, with visible references attached to key findings. It checkpoints the
Manager's progress and history boundary in `por.agent_context`.
Each model and tool settles its own receipt. A cancellation
request blocks new calls under the request row lock and lets admitted calls
return. Harness joins callbacks the SDK may leave running after an exceptional
exit. The root handles the pre-approval transcript. Unknown
model aliases use the configurable 32,768-token application window. RAG owns
indexing, direct query retrieval and cited evidence assembly. Runtime selectors validate and discard the former
`python`/`dbos` and `openai_agents` aliases, with retired engines rejected.
`get_workflow` remains the migration rejection stub. DeerFlow and the old
business graph, handwritten loop and memory stores are retired.

## Source ownership

- `src/open_deep_research/workflow/`: intake, planning, research orchestration,
  delivery and native DBOS workflows.
- `runtime/`: SDK Runner integration, Harness and role assembly; `public_opinion_agents/`:
  the two research agents and their prompts, contracts and tool policies.
- `tools/plugins.py` owns plugin manifest, Skill and MCP assembly; `plugins/social-research/`
  declares the opt-in Apify hosted MCP server and the xiaohongshu, douyin, weibo and
  heimao research skills. Social platform data is
  collected through Apify MCP and the shared `ToolExecutor`. Do not reintroduce a
  local social-media backend or a per-platform MCP server.
- `rag/`: enterprise knowledge indexing and hybrid retrieval. `web/runs.py`
  serves owner-scoped Run and history queries via `RunClient`.
- `models/`, `llm/`, `mcp/`, `tools/`: provider adapters, invocation,
  protocol clients and tool admission. `web/runs.py` owns Run authentication.
- `web/`: FastAPI and the existing static UI; `evaluation/` and `tests/`:
  evaluation assets and offline contracts. Root `package.json` is docs tooling.

Prefer small changes inside these existing modules over empty packages or
mechanical renames. Preserve compatibility exports until their consumers,
including external scripts, have been assessed. Keep Golden Sets, meaningful
baselines, reproducible runners and independent learning materials.

## RAG evaluation

Before changing source, configuration, or dependencies that can affect RAG
document processing, retrieval, ranking, query rewriting, evidence output,
model cost, or latency, read and follow the
[rag-evaluation Skill](.agents/skills/rag-evaluation/SKILL.md).
Reuse a valid baseline for the current evaluation fingerprint or run the
baseline first. After the change, evaluate under matching conditions, compare
the results, and save the run records.

## Validation and local data

Use the root dependency lock and root `.venv`:

```powershell
uv sync --extra dev --locked --python 3.11
.venv/Scripts/python.exe -m pytest
.venv/Scripts/python.exe -m ruff check --select E,F,I --ignore E501 src/open_deep_research tests/conftest.py tests/test_*.py
.venv/Scripts/python.exe -m compileall -q src/open_deep_research
```

PowerShell does not expand the final Ruff glob; pass
`(Get-ChildItem tests/test_*.py | ForEach-Object { $_.FullName })` there.
Mypy is an existing development tool without a CI gate/configuration; its
35-error historical baseline and reproducible invocation are in the audit.
Do not call a failing check successful, delete tests or weaken assertions.
Features and fixes require regression tests. Do not call paid models during
offline checks; disable dotenv/tracing and use the audit's socket guard.

Do not commit `.env`, operator configuration, runtime databases, caches or
local outputs. Small configuration copies are retained under the ignored
`.tmp/local-config-archive/`; the original opinion `.env` is restored.
Never use `git clean` against local assets. Preserve the saved pre-cleanup
changes and their safety ref; restoration instructions are in the audit.
Do not edit `CLAUDE.md`.
