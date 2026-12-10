# 01 — Native harness experiments

Four self-contained scripts exercise the Deep Agents 0.7.48 native harness with the repository's
DeepSeek endpoint. Each script writes sanitized evidence to `../results/01_native_harness/*.json`
and prints PASS/FAIL checks. Raw provider logs are not retained.

Run from `spikes/deepagents/`:

```powershell
uv run python 01_native_harness/subagents.py
uv run python 01_native_harness/workspace.py
uv run python 01_native_harness/skills.py
uv run python 01_native_harness/context_management.py
```

## A. Subagents (`subagents.py`)

Two specialist subagents (`policy-analyst`, `sentiment-analyst`) are declared at build time with
different instructions, tools and models (`deepseek-flash` vs `deepseek-chat`). The manager is asked
to issue two `task` calls in one assistant message.

Evidence recorded:

- `task` tool calls with `subagent_type` and delegated description.
- Both `task` executions start at the same time and their intervals overlap.
- Fixture tool intervals overlap (when model latency allows it).
- Subagent model inputs contain their own system prompt plus the delegated task only; the
  parent-only token is absent.
- `task` tool results (final subagent text) are returned to the manager and both evidence ids reach
  the final answer.
- `ls_model_name` differs per subagent, confirming per-subagent model configuration.

Observed limitation: parallel delegation requires the manager model to emit multiple `task` calls in
one message. The framework then runs them concurrently; separate turns remain serial. A subagent's
own tool may start later than its sibling's because the two models have different latency.

## B. Workspace and backend (`workspace.py`)

Uses the default `StateBackend` and an `InMemorySaver` checkpointer.

1. The manager writes `/workspace/brief.md`.
2. Two subagents read that file and write `/workspace/result-a.md` and `/workspace/result-b.md`.
3. The manager reads both result files.
4. A second thread lists `/workspace` and finds no files.

Evidence recorded: state keys under `files`, `read_file`/`write_file` events by agent name, and the
empty second-thread state/ls output. This confirms that `StateBackend` data is stored in the
LangGraph `files` channel, shared by parent and subagents in one thread, and isolated by thread.

Not tested here: `FilesystemBackend`, `StoreBackend`, `CompositeBackend`, shell execution, or
process-level recovery. `StateBackend` is checkpoint-backed but thread-scoped, not a durable store.

## C. Skills (`skills.py`)

A fixture skill lives at `fixtures/skills/public-opinion-triage/` with `SKILL.md` and a reference
file. Files are loaded into `StateBackend` through `invoke({"files": ...})` using
`create_file_data()`.

Two runs:

- Main agent with `skills=["/skills/"]` classifies a case.
- Main agent without skills delegates to a subagent that declares `skills=["/skills/"]`.

Evidence recorded: the first model request contains the skill name, description and path but not the
body marker or reference conclusion code; later `read_file` calls fetch `SKILL.md` and then the
reference; the final answer uses the reference code. In the subagent run, the parent prompt has no
skill metadata while the subagent prompt does.

Observed limitation: the skill body is not injected automatically. The model must decide to read it.
Skills are loaded once per thread; edits require resetting `skills_metadata` to `None`.

## D. Context management (`context_management.py`)

### D1 — Large tool result offload

A deterministic tool returns a ~24 KB report with a unique evidence id in row 200. The filesystem
middleware is replaced with `tool_token_limit_before_evict=500` so the default 20,000-token threshold
does not require a huge payload.

Evidence recorded: the model-visible `ToolMessage` is a 1.6 KB stub containing
`Tool result too large`, the `/large_tool_results/<tool_call_id>` path and a head/tail preview; the
full report exists in the backend under that path; the model reads the file with `read_file` and
`grep`; the final answer quotes the id and source.

### D2 — History summarization

A custom `SummarizationMiddleware` uses `trigger=("messages", 5)`, `keep=("messages", 2)`. A small
`evidence_lookup` result carries `EARLY-EVIDENCE-552`; a second `bulk_export` call adds enough
messages to trigger summarization on the next model call.

Evidence recorded:

- `_summarization_event` contains a cut-off index, a summary message and a
  `/conversation_history/session_*.md` path.
- The archived history file contains the original early tool result and evidence id.
- The summary text also retained the evidence id in this run.
- The model called `read_file` on the history file and quoted the archived line in its final answer.
- `state["messages"]` still contains the raw messages; summarization changes the effective model
  input, not the persisted log.
- Two summarization sections were appended to the same history file, showing repeated compaction.

The run proves three separate facts independently: summary retention, original-text preservation and
successful re-fetch. It does not prove that an arbitrary evidence id survives a generic summary; that
depends on the summary prompt and the model, so POR should not assume it.

The default offload (20,000 tokens) and default summarization trigger (85% of a model profile limit,
or 170,000 tokens / 6 messages when no profile exists) were not exercised; only the configurable
lower thresholds were verified. `ChatOpenAI(model="deepseek-flash").profile` is `None`, so Deep Agents
uses the fixed fallback rather than an 85% fraction.

## Evidence files

| File | Contents |
|---|---|
| `results/01_native_harness/subagents.json` | task delegations, task intervals, subagent model inputs, models, checks |
| `results/01_native_harness/workspace.json` | state files, read/write events, thread-2 isolation, checks |
| `results/01_native_harness/skills.json` | first model requests, read paths, skill metadata, checks |
| `results/01_native_harness/context_management.json` | offload stub/path, history event/file, read inputs, checks |

Each JSON also records Python/framework/model versions and token usage.
