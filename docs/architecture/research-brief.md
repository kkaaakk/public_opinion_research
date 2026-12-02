# Markdown Research Brief workflow

The Run API uses native interaction messages with
DBOS 3.3.0 and DBOSRunner 0.3.0. [Deployment and cutover](dbos-deployment.md#应用版本切换)
DBOS owns execution and recovery. Runner owns the Public Signal and Internal
Knowledge loops. The Brief describes research intent, and the role reports cite
the evidence used downstream. Workflow code and fixed tool policies control
execution.

## From intake to reporting

~~~mermaid
flowchart TD
  Run["por.run · images and structured Plan"] --> C{"Clarification needed?"}
  C -->|yes| H["DBOS receives versioned reply"]
  H --> Run
  C -->|ready| B["Review or edit the Brief"]
  B -->|AI revision| V["Bounded model call in por.run"]
  V --> B
  B -->|approve current version| M["Lock Brief and start Manager"]
  M --> A["Evidence collection, Review and approved report"]
  A --> R["Bounded report and native Event"]
  R --> F["por.finalize → por.events"]
~~~

The root retains the Business Queue slot during human interaction on the
locked DBOS version. Clarification and approval use native `recv_async`.
The exact approved version is required to enter research.

## Plan and Markdown contract

`workflow/brief.py` defines a strict Pydantic `PlanDecision`:

```json
{"action":"ready","questions":[],"brief_md":"# Research title\n\n## Research objective\n..."}
```

`ask_user` requires 1–4 displayable questions, unique bounded IDs, kinds `single`,
`multiple`, or `text`. Choice questions have 2–8 unique options; text questions
have no options. Its `brief_md` must be empty. `ready` requires readable Markdown
with a title and substantive sections and no questions. No duplicate objective,
scope, constraints or research-question JSON fields exist.

The prompt recommends five sections (objective, scope, core questions, constraints,
completion criteria) and 600–1200 Chinese characters. Headings are not parsed as a
machine control protocol. `validate_brief` enforces a title/sections, substantive
content, and at most **2500 estimated tokens** using `estimate_text_tokens`.
The counter is an application approximation, not a provider tokenizer claim.
An overlong generated Brief gets at most one additional shortening invocation;
another oversize or invalid result fails explicitly. No string truncation or raw
query fallback can bypass validation. The shortening prompt preserves all user
constraints. Structured parsing attempts and shortening share existing Budget,
Usage and Trace accounting. The structured Plan output allowance is at least
4096 tokens to accommodate Markdown plus its decision envelope.

Images retain the existing limits, isolated temporary message and shared Run model admission.
Only the first planning segment parses images, and every later decision sees that
context, the original request and all preceding questions and answers. Ask only
when resolving a material ambiguity changes the research scope, evidence or
business decision. The Brief can mark other details as unspecified. With
clarification disabled, after a skip or after three replies, `ask_user` fails the
planning stage. The usual request takes one Plan decision. Each reply adds one
decision and its accumulated conversation to the prompt, for at most four
decisions before accounting for existing structured parsing attempts and one
optional Brief shortening call.

## Persistent human interaction

`GET /api/runs/{id}` includes either pending `clarification` or `plan`, independently.
Native phase is `awaiting_clarification` or `awaiting_approval`; neither is terminal.
SSE emits a durable status, closes that delivered waiting prefix, and the observer
continues polling. Refresh/reconnect reads the current `round`, `max_rounds` and
questions from the native event. A submitted answer can remain visible until
`por.run` receives it and changes the phase.

`POST .../clarification` accepts `{version, answers, skip}`. Answers are validated
against the pending question IDs/kinds/options. Partial answers are allowed; skip
must have empty answers. Unknown information stays unspecified. Each challenge
gets its own `RUN_APPROVAL_SECONDS` deadline. Brief approval gets a separate
deadline and its edits keep that deadline. The default is up to 24 hours per
interaction. Expiry settles as cancelled. `RUN_TIMEOUT_SECONDS` applies to the
Manager research stage. The Finalizer consumes persisted cancellation intent.

`POST .../approval` accepts `{version, decision}` and retains the `plan_version` input
alias for existing callers. An `edit` supplies `brief_md` and publishes a new version
after validation. The user then approves that exact version in a separate command.
Unsaved edits disable the UI approval button.

Both endpoints require `Idempotency-Key` for every operation, including skip,
reject and AI revision. Keys accept 1–128 characters from `[A-Za-z0-9_.:-]`.
Use a new Key for each new operation. A retry uses the original Key, version
and body.

RunClient validates the Key, owner, accepted configuration, application version,
native workflow status, phase, interaction version and deadline. It computes
`human:<digest({run_id, owner, key})>` and passes it to `DBOSClient.send()` as
`idempotency_key`. The `approval` and `clarification` topics route messages to
their respective waits. DBOS retains the first message for a given Key within the
Run and owner while its native record exists, including after consumption.
The same rule applies if different operations use the same Key. Deduplication
uses the Key alone. The response reflects the current Run snapshot, independent
of any historical request body or response.

DBOS journals the result of each receive. `por.run` discards messages for an
earlier version or the wrong owner and waits within the original deadline. It
checks the database clock after a receive because a message may be queued when
the wait times out. The independent clarification version identifies the
current challenge. The Brief version binds the Run, revision and content.

A successful POST acknowledges native submission and returns a current snapshot.
Admission reads and send occur separately. A request can be rejected when the
interaction has advanced even if DBOS accepted the original message. The workbench
rereads the Run after submission or refresh. After an ambiguous network failure,
an explicit resend checks the latest state and uses the saved Key, version and
body if the interaction is still available. Refresh itself only reads state.

## AI revision during approval

Send `{"version":"…","decision":"revise","feedback":"Compare product quality"}`
to the approval endpoint. Feedback must be nonempty after trimming and is limited
to 4,000 characters. The Run snapshot shows the pending flag, success count,
limit and any settled error. Starting another revision after a settled failure
uses a new Key.

Concurrent requests with different Keys can both enter the mailbox before the
phase changes. `por.run` processes them in sequence and a new Brief version
invalidates queued commands for the old version. A settled AI failure preserves
the version, so an already queued command for that version can still execute
and incur usage. A fresh request during the observed revision phase is rejected.

The same Key digest is carried in `revision_key_hash` and names the AI revision
stage in `por.run`. The model sees the saved Brief, original conversation, image
and clarification context, and feedback. A validated result creates a new Brief revision and consumes one
of the three AI successes. The user approves that exact version. Manual edits
and clarification rounds have independent limits.

The approval deadline covers the physical model attempt and result acceptance.
Root replanning or revision reuses the original provider result when its model
Step committed. A result that arrives after approval expiry cannot change the plan.

### Cost and persistence

A Run without AI feedback incurs no revision call.
A normal feedback attempt adds one provider call. Structured retries and the
single allowed compaction are billed separately. Failed attempts can also
incur usage. The compaction input includes the candidate, current Brief and
explicit feedback. Provider context limits can reject large inputs. The
planner retains the original context and surfaces that failure to the user.

The native DBOS message and root journal preserve request and execution
identity. BudgetManager admits and settles those attempts through `por_domain.run_budget` and `por_domain.model_attempts`. Budget exhaustion ends the Run.
The native plan event publishes the current Brief, success count and error for
preview.

Committed model Steps are reused after Executor restart. If a result was lost
before commit, a new physical attempt needs available budget and an unexpired
approval window. Receipts retain the prior attempt and its known usage.

One local PostgreSQL run with scripted inference measured 341 estimated text
input tokens for the initial plan and 281, 285, and 289 for three revisions.
Those historical measurements used the earlier Brief revision release and
exclude provider schema overhead. Submit to preview took 1.57–1.86 seconds per
revision in that sample, including the queue and status reads.

## Brief persistence and context

Markdown remains the single `workflow.brief` string. Step artifacts and DBOS's
native `plan` event preserve it; no Markdown filesystem database exists. Plan
metadata has `revision` (starting at 1), `content_hash` (SHA256 of normalized UTF-8
Markdown), and `version` (digest binding Run ID, revision and content hash).
Editing back to earlier text still creates a different version. Approval state is
derived from native phase and plan events; research records `brief_locked` and copies
`brief_version`, `brief_hash`, `brief_revision` into the root State. The reducer preserves them across Manager turns.

`research_assignment` injects this same Markdown and version as user
task data, once in each role's initial SDK input. Fixed AgentSpec/System instructions
and tool admission remain unchanged. SDK history compaction keeps the pre-response
input head verbatim; it compacts response/tool units, not that initial assignment.
Tool context is refreshed separately by the Harness. Follow-up Producers receive
the original Brief plus their scoped Gap tasks. Evidence, Finding and source
ownership are unchanged. Long initial assignments still fail the existing
protected-context capacity guard rather than silently dropping constraints.

Old plain-string Briefs remain readable from retained Run records. Old journals require their
matching release; they are not migrated or replayed by this release.

## Review and reporting

The Manager reviews completed evidence and chooses any follow-up assignments.
When it finishes collecting, it sends a structured Review to Report Agent.
The app binds that Review to the accepted evidence version. Report Agent draws
on the full approved Brief, current research, organization context and revision
feedback. It combines analysis, risk assessment and response strategy in Markdown.

The Manager reads the candidate and returns its structured final decision.
The root checks the approval, evidence version, Review and report structure
before publishing. The Finalizer applies authorized recovery on the original
Run ID and the relay retains its Stream. [Research and delivery](agent-loop.md#研究复核与终稿)

## Deployment and rollback

Settle unfinished Runs using the original API and Executor for their application
version. Startup and new admission check for incompatible unfinished journals.
[Deployment and rollback](dbos-deployment.md#应用版本切换)

For verification, measurements and remaining limitations see
[the implementation audit](../audits/research-brief-spec.md).
