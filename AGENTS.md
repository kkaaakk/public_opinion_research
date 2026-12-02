# Public Opinion Research development guide

## Current architecture and migration boundary

The FastAPI and CLI Run API enqueue `por.run`, `por.events` and `por.lifecycle`.
`por.run` owns image intake, Plan and native clarification/approval. An approved
Brief enters the Manager Agent via official DBOSRunner 0.3.0. Public Signal,
Internal Knowledge and Report are native SDK Agent Tools on OpenAI Agents SDK
0.24.0. The Manager reviews evidence and approves a candidate through its native
structured final output. The Report Agent owns writing, risk and response strategy.
The root validates and delivers the approved report. Read [the migration audit](docs/audits/manager-agent-finalization.md),
[the execution architecture](docs/architecture/agent-loop.md) and
[deployment](docs/architecture/dbos-deployment.md) before changing those boundaries.

The application version is `por-manager-v9` and SDK Runtime is `sdk-manager-v8`.
Older journals, including v5 through v8, require their matching release to drain
or recover. Existing historical records remain available through read-only
projections. The DBOS journal and native status own execution. Lifecycle handles
terminal confirmation, cancellation and authorized rewind, once per failure
generation. Business persistence records cancellation intent and retry
authorization. BudgetManager owns current Run totals in `por_domain.run_budget`
and physical call receipts.

`@business_tool` declares the SDK FunctionTool and trusted domain.
`ToolManager` discovers and binds the catalog. `ToolExecutor` owns permission, tool invocation, observation and
`por.manager_tool`. It uses BudgetManager to admit physical business calls and
writes valuable or oversized tool results to Run-scoped `agent_memory` before
returning the full small result or a preview with its reference to the SDK.
DBOS journals the parent result. A committed Manager Tool replays its result.
An uncommitted tool runs the whole child SDK Runner again and counts each actual
attempt. The child has independent Context. Apify Actor
status and dataset reads are normal SDK tools. The single specialist invocation
is the recovery unit.

RunState carries the approved Brief, evidence by SDK call ID, the versioned
Review, current report and final approval. Each specialist invocation starts a
fresh native SDK Run. It saves its full artifact in `agent_memory` before the
parent Step commits. The Manager accepts checked artifacts from committed Steps
and builds the visibility index for the two paged memory tools. L2 protects readable
references that would disappear from covered history, summary or research progress.
The input filter checkpoints changed Manager windows and compaction state in
`por.agent_context`. Each model and tool settles its own receipt. A cancellation
request blocks new calls under the request row lock and lets admitted calls
return. Harness joins callbacks the SDK may leave running after an exceptional
exit. The root handles the pre-approval transcript. Unknown
model aliases use the configurable 32,768-token application window. RAG owns
its indexing and retrieval. Runtime selectors validate and discard the former
`python`/`dbos` and `openai_agents` aliases, with retired engines rejected.
`get_workflow` remains the migration rejection stub. DeerFlow and the old
business graph, handwritten loop and memory stores are retired.

## Source ownership

- `src/open_deep_research/workflow/`: intake, planning, research orchestration,
  delivery and native DBOS workflows.
- `runtime/`: SDK Runner integration, Harness and role assembly; `public_opinion_agents/`:
  the two research agents and their prompts, contracts and tool policies.
- `tools/plugins.py` owns plugin manifest, Skill and MCP assembly; `plugins/social-research/`
  declares the Apify hosted MCP server plus the xiaohongshu, douyin and weibo research
  skills. There is no local social adapter or HTTP collector: social platform data is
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
