<!-- Author: Ching Kao; Student ID: 85768427 -->
# LangChain and LangGraph code guide

This guide maps the running implementation to its files. For the user-facing flow and its two diagrams, see [Coordinator and feature TDD workflow](coordinator-tdd.md).

## Reading order

| Read | File | Responsibility |
| --- | --- | --- |
| 1 | `backend/src/ai_coder/api/chat.py` and `agents/coordinator.py` | API composes runtime and translates HTTP input/output. `Coordinator.respond` owns the chat prompt and workspace-scoped run commands. It runs outside the TDD graph. |
| 2 | `backend/src/ai_coder/orchestration/runs.py` and `scheduler.py` | Create or resume a run, then schedule it in the background. Runs in one workspace execute serially. |
| 3 | `backend/src/ai_coder/orchestration/tdd.py` | Build and execute the LangGraph state machine for one run. Own transitions, repair limits, saved continuation state, and final outcome. |
| 4 | `backend/src/ai_coder/agents/planner.py`, `architect.py`, `tester.py`, and `coder.py` | Role prompts and structured plans, diagnoses, and acceptance verdicts. Architect chooses Node dependencies and reviews the completed project. |
| 5 | `agents/runtime.py`, `gateway_model.py`, `tools.py` | Execute one bounded conversation, adapt LangChain messages to the shared gateway, and expose scoped MCP tools, respectively. |
| 6 | `backend/src/ai_coder/workspaces/environment.py` and `checks.py` | Prepare workspace-local npm dependencies with lifecycle scripts disabled, then execute the fixed Node test command. These are deterministic services, not LLM roles. |
| 7 | `backend/src/ai_coder/llm/gateway.py`, `llm/gemini.py`, `llm/groq.py`, and `storage/repository.py` | Shared AI call recording/provider boundary and durable run data. |

## How `tdd.py` fits together

`TDDWorkflow.run(context)` creates a `TDDRun` for that run. `TDDRun.build_graph()` declares nodes and transitions; `execute()` loads the initial or saved continuation state, streams the graph, then packages and reports a successful run or records a blocker/failure.

The graph state contains the spec, ordered features, current feature index, Architect environment plan and review feedback, whether Architect was consulted for this setup, most recent test execution, Tester assessment, optional clarification, and next route. This state is also the continuation saved for a blocked run.

| Node or method | Work |
| --- | --- |
| `plan` | Ask the Planner for the spec and features. After clarification, revise only the current feature. |
| `environment_gate` | Deterministically check whether this workspace has completed an Architect setup. Reuse the existing manifest when it has; call Architect on first setup. |
| `architecture` and `environment` | Ask Architect for a structured Node dependency plan only when needed, then prepare packages inside the workspace. Environment planning receives file names and the relevant package manifest fields without MCP file tools, so it makes one bounded model decision. Final acceptance receives bounded file contents from the workflow. A setup error after bypass consults Architect; subsequent repairable errors can route to Coder within the shared repair budget. |
| `environment_fix` | Ask the Coder to repair `package.json` after a setup failure. |
| `tests` | Ask the Tester to write executable black-box tests for the current feature. |
| `red` and `green` | Call the same deterministic `run_checks` service and store its result in graph state. Red runs before implementation; Green runs after each Coder change. |
| `red_review` and `diagnose` | Ask the Tester to interpret a specific runner result. `route_assessment` checks that diagnosis against the evidence; `assess` enforces the shared repair budget and records the route. |
| `code` | Ask the Coder to implement or repair the feature using the spec, tests, and recorded failure. |
| `advance` | Mark the current feature complete and move to the next one. |
| `acceptance` | Ask Architect to compare the original request with project files, environment, and recorded checks. Approve or route a specific gap to Planner, Coder, or Tester. |
| `pause` | Save the graph state and blocker so the same run can resume after clarification. |
| `finish` | Package the project, call `summarize_result` to summarize the recorded outcome and mark the run complete. Reporting cannot change the verdict. |

The first-run sequence is `plan → environment_gate → architecture → environment → tests → red → red_review → code → green → advance → acceptance`. Later runs go directly from `environment_gate` to `environment` while setup remains valid. The Red review can skip Coder only when the Tester reports adequate coverage and the recorded tests pass. Invalid tests return to `tests`. A failed Green run goes to `diagnose`, then returns to `code` or `tests` when supported by the evidence and repair budget. Environment errors can consult Architect and then route to `environment_fix`. Blockers and contradictory diagnoses pause the run. Only Architect approval after the final feature lets `execute()` package the ZIP and mark the run complete.

LangGraph controls the order and routing. LangChain executes each model/tool conversation. `GatewayModel` sends every model call through `LLMGateway.complete`, which records calls and invokes the selected Gemini or Groq adapter. The graph's runner steps call `run_checks` directly. MCP file tools are scoped by role; storage records tasks, events, test executions, run status, and usage. These are separate responsibilities even when one node uses several of them.

## On-demand roles and execution

`TDDRun.__init__` reads the saved provider and supplies it, the run context and
shared storage to `AgentRuntime` for scoped task assignments and results.
The workflow constructs lightweight role objects only when needed. There is no
`RunAgents` collection, base-agent inheritance, role registry or execution
callback passed into each method.

```python
tester = Tester(self.runtime)
await tester.write_cases(self.task(state), task_record=self.task_record(state))
```

Each role owns its prompts, output schemas and execution options. Creating the
role object makes no model request and opens no MCP connection. The runtime
executes each invocation with a fresh conversation, budget and tool connection;
it applies the requested output parser and write requirement. It never reads
`assessment`, `taskFeature` or other model input to infer recording metadata.
The workflow supplies `TaskRecord` separately to enrich lifecycle records.
Worker methods supply their stage; runtime automatically records scoped stages
with empty task metadata when none was supplied.
`execute` returns an `AgentResponse` containing the parsed output and conversation
messages. Role methods return its output; API uses its aggregated model metadata.

Read these files by responsibility:

- `agents/gateway_model.py`: translates LangChain messages and normalized gateway
  responses. It has no recorder or usage-persistence responsibility. Only the
  existing `LLMGateway` and provider adapters perform provider calls.
- `agents/tools.py`: adapts MCP file tools, applies the supplied tool budget and
  additional path restriction, and closes connections on leaving their scope.
  Each role explicitly chooses whether file tools are enabled. MCP remains the
  authority for role-specific filesystem permissions.
- `agents/runtime.py`: creates and executes one bounded conversation, parses the
  requested output and returns the result. A provider failure after file writes
  raises `AgentInterrupted` with the safe error and written paths. Scoped tasks
  publish an assignment and submit one result after role validation, failure or
  cancellation. Successful file writes emit the project viewer's refresh event.

Application startup supplies the shared run storage to `LLMGateway` once. After
each successful provider response, the gateway passes normalized usage directly
into `FileStorage.add_usage` using the supplied context. Direct gateway callers and
LangChain callers are counted identically, exactly once per successful gateway
call. Agent-internal lifecycle recording is independent of model usage. A gateway without run storage rejects scoped calls before contacting
the provider rather than silently dropping accounting.

Chat calls have no run context and do not change run totals. Provider failure,
timeout and cancellation still produce gateway diagnostic events; without a
successful response and reported usage, they do not add tokens or successful
calls to `usage.json`. That file is not a count of every attempted provider call.
Accounting begins with calls through the updated gateway; existing totals are
retained without backfilling earlier direct calls.

Recovery decisions stay in the workflow. `checkpoint_node` preserves the existing
Groq-only partial-write recovery policy for authoring steps; runtime reports the
interruption without deciding whether to proceed. The interrupted agent task is
recorded as `outcome: failure`, even if subsequent deterministic checks allow the
run to finish. Previously a recovered partial-write task could appear successful.
Graph transitions and the continuation schema are unchanged.

## Chat API and Coordinator boundary

`coordinate` lives in `api/chat.py`. It creates runtime with an explicit provider,
settings and request ID, constructs `Coordinator`, converts HTTP messages into
plain role/content pairs, and translates the response plus any run action into
the existing HTTP response. Validation, disconnect handling and HTTP error mapping
remain in the API layer.

`agents/coordinator.py` contains the chat role only. `Coordinator.respond` accepts
plain conversation messages, owns its prompt and start/get/resume tools, and
calls the same `runtime.execute` as the other roles. It receives `RunService` and
workspace/selected-run scope explicitly; it does not know FastAPI, ChatInput or
the application object. Cancellation stops a run started/resumed by that request.
Injected tools retain their `return_direct` behavior and use the runtime's model
and tool budgets.

Chat runtime needs no run: `context` and `storage` default to `None`. A selected
run ID scopes chat tools, not the execution's accounting. Gateway records remain
`caller: chat` with the request ID; they are not charged to the queried run.
Development calls supply context/role and keep run usage. File tools require a
run context and storage. Scoped worker stages without lifecycle storage are
rejected before model execution; raw scoped model conversations can still rely
on gateway accounting alone.

Run-outcome summarization lives in `TDDRun.summarize_result`, alongside run
completion. It uses runtime execution with run usage recording but no worker task,
returns the recorded summary on a model outage, and cannot change the verdict.
The workflow persists the final report through `FileStorage.complete_run`.

## Recording without scattered storage calls

Agent and tool records follow execution scopes:

```python
with self._records.agent(role, prompt, stage=stage, task=task_record) as record:
    # Execute the invocation; failure and cancellation are recorded on exit.
    record.result = result
```

The runtime and tool adapter enter these scopes once; individual roles do not
repeat start/result/error storage calls. Task metadata never enters the model
conversation. Failed, interrupted or cancelled invocations now submit an explicit
failure result with any written paths, rather than leaving a task pending. Error
records contain safe codes or exception class names, not raw exception messages.
The task-storage schema and record locations remain unchanged.

Business transitions remain explicit: workflow calls `FileStorage.block_run`,
`complete_run`, `fail_run` and `record_checks`, which save the related state and
event in the existing persistence owner. Environment, diagnosis and
acceptance decisions still emit their own semantic events where the decision is
made. There is no decorator, event bus or graph registry inferring business events.
Checkpoint persistence remains in the workflow because it controls resumption.

## Tracing the Coder handoff

Follow `code(state)` → `coder_input(state)` → `Coder(runtime).implement` →
`AgentRuntime.execute` → `invoke` → `GatewayModel` → `LLMGateway.complete`.

`task_record` builds task numbering, the repair flag and previous failure for
the durable task record. This object is passed separately from model input.
`coder_input` assembles the model's instructions in one place:

- The full spec and current feature's acceptance criteria.
- The selected test runner and actual test files read from the workspace.
- The latest check command, outcome, counts, timeout/exit status and bounded log.
- Clarification and acceptance feedback only when present.

`coder_tests` includes complete test files in storage listing order, up to a
shared 18,000-character content budget. There is currently no per-feature test
file mapping, so it considers all workspace tests, including regression tests.
Files that do not fit are listed with an explicit `omitted` reason; the Coder
is instructed to read them through MCP before implementing. This fallback is
prompt-based, not an enforced read prerequisite. File contents are never silently
truncated. A file read failure blocks the step before starting the Coder.

The model input omits the duplicate `taskFeature`, environment planning rationale
and Tester diagnosis. The latest runner evidence is the repair input. Existing
task records still retain feature numbering, the repair flag and previous failure;
the graph retains its diagnosis and routing state. This change does not alter
the graph's transitions or the on-disk continuation format.

## Readability boundaries

- The graph topology lives in `build_graph`; lifecycle, error handling, and packaging stay in `execute`.
- `route_assessment` is an evidence-only decision. `assess` applies the run's repair budget and writes the diagnostic event.
- Each role supplies an explicit event stage to `AgentRuntime.execute`; event text does not depend on parsing prompt punctuation.
- The graph state remains a small `TypedDict` of JSON-compatible values because blocked runs persist it. Planner and Tester model outputs use Pydantic where their structure is enforced.
- Add a new module only when it gains a separate responsibility. A new graph node does not automatically need a new agent or a new MCP tool.

The integration tests in `backend/tests/test_tdd_workflow.py` replace Google responses with deterministic fixtures while exercising the real graph, MCP processes, file writes, Node checks, clarification/resume, and download path.
