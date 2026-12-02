<!-- Author: Ching Kao; Student ID: 85768427 -->
# LangChain and LangGraph code guide

This guide maps the running implementation to its files. For the user-facing flow and its two diagrams, see [Coordinator and feature TDD workflow](coordinator-tdd.md).

## Reading order

| Read | File | Responsibility |
| --- | --- | --- |
| 1 | `backend/src/ai_coder/api/chat.py` and `agents/coordinator.py` | API composes runtime and translates HTTP input/output. `Coordinator.respond` owns the chat prompt and workspace-scoped run commands. It runs outside the TDD graph. |
| 2 | `backend/src/ai_coder/orchestration/runs.py` and `scheduler.py` | Create or resume a run, then schedule it in the background. Runs in one workspace execute serially. |
| 3 | `backend/src/ai_coder/orchestration/tdd.py` | Build and execute the LangGraph state machine for one run. Own transitions, repair limits, saved continuation state, and final outcome. |
| 4 | `backend/src/ai_coder/agents/planner.py`, `tester.py`, and `coder.py` | Role prompts, structured plans and test diagnoses. |
| 5 | `agents/runtime.py`, `gateway_model.py`, `tools.py` | Execute one bounded conversation, adapt LangChain messages to the shared gateway, and expose scoped MCP tools, respectively. |
| 6 | `backend/src/ai_coder/workspaces/environment.py` and `checks.py` | Prepare workspace-local npm dependencies with lifecycle scripts disabled, then execute the fixed Node test command. These are deterministic services, not LLM roles. |
| 7 | `backend/src/ai_coder/llm/gateway.py`, `llm/gemini.py`, `llm/groq.py`, and `storage/repository.py` | Shared AI call recording/provider boundary and durable run data. |

## Workflow and handoff state

`TDDWorkflow.run(context)` creates a `TDDRun`. Read `build_graph` for the four
nodes, then follow `plan → tests → verify (Red) → code → verify (Green)
→ plan`. A failing verification can return to `code` or `tests`, or pause.
After each planned file passes individually, the workflow runs the workspace regression suite. A passing suite lets `plan` advance the feature index. It calls Planner
for an initial plan or a revision. After the last verified feature, it packages
the project and records the Coordinator report.

For a browser plan without an entry page, the workflow creates
`index.html`, `styles.css`, and `app.js` before Tester runs. Both workers
receive the starter paths, the `#app` mount element, and the module entry.

The table follows one addition feature. Agent input cells show the task before
`AgentRuntime` adds `instructions`. State output cells
show updates that merge into the existing graph state.

<table>
<thead>
<tr><th>Step</th><th>Input</th><th>Output and next consumer</th></tr>
</thead>
<tbody>
<tr>
<th scope="row">1. Planner</th>
<td><p>Fresh-run task</p><pre>{
  "request": {
    "description": "Build an adder.",
    "requirements": [
      "Support integer addition."
    ]
  },
  "clarification": null,
  "files": []
}</pre><p>Existing-project file evidence in <code>files</code></p><pre>[
  {
    "path": "styles.css",
    "referencedBy": ["index.html"],
    "snippets": [
      {"startLine": 12, "content": "#output { white-space: pre; }"}
    ]
  },
  {"path": "test/app.test.js"}
]</pre><p>Every inventoried file has a <code>path</code>. The optional <code>referencedBy</code> lists direct local references found in static ES module imports and re-exports or HTML script and stylesheet links. The optional <code>snippets</code> use one-based line numbers in the source. Up to eight files carry evidence, with up to 1,400 characters of excerpts per file. Planner can use <code>readFile</code> for more context. A current-feature revision adds <code>feature</code>, <code>previousSpec</code>, <code>previousAssessment</code>, and <code>execution</code>.</p></td>
<td><p>Feature handoff after validating <code>Plan</code></p><pre>{
  "spec": "Export add(a, b) from add.cjs.",
  "browserApp": false,
  "features": [
    {
      "title": "Addition",
      "criteria": [
        "add(1, 2) returns 3"
      ],
      "testFiles": [
        "add.test.js"
      ],
      "implementationFiles": [
        "add.cjs"
      ],
      "relatedFiles": []
    }
  ]
}</pre><p>The workflow sets <code>index</code> to <code>0</code> and initializes <code>execution</code> and <code>assessment</code> to empty objects.</p></td>
</tr>
<tr>
<th scope="row">2. Tester writes tests</th>
<td><pre>{
  "spec": "Export add(a, b) from add.cjs.",
  "feature": {
    "title": "Addition",
    "criteria": [
      "add(1, 2) returns 3"
    ],
    "testFiles": [
      "add.test.js"
    ],
    "implementationFiles": [
      "add.cjs"
    ],
    "relatedFiles": []
  },
  "target": {
    "path": "add.test.js",
    "content": null
  },
  "relatedFiles": []
}</pre><p>The task includes <code>approvedPackages</code>, <code>execution</code>, <code>assessment</code>, and <code>clarification</code> when present. Test authors and diagnoses also receive <code>laterImplementationFiles</code> when subsequent features own files beyond the current scope.</p></td>
<td><p>Tester returns the full file content.</p><pre>{
  "content": "const test = require('node:test');\nconst assert = require('node:assert/strict');\ntest('adds two integers', () =&gt; assert.equal(require('./add.cjs').add(1, 2), 3));\n"
}</pre><p>The workflow writes the planned test file. After all test files are ready, it sets <code>phase</code> to <code>Red</code>.</p></td>
</tr>
<tr>
<th scope="row">3. Red verification</th>
<td><p>The runner uses workspace files and the current feature index. If an assertion failure needs a Tester diagnosis, the workflow sends a task like this:</p><pre>{
  "spec": "Export add(a, b) from add.cjs.",
  "feature": {
    "title": "Addition",
    "criteria": [
      "add(1, 2) returns 3"
    ],
    "testFiles": [
      "add.test.js"
    ],
    "implementationFiles": [
      "add.cjs"
    ],
    "relatedFiles": []
  },
  "execution": {
    "id": 1,
    "testFile": "add.test.js",
    "passedTestFiles": [],
    "command": "node --permission --allow-fs-read=&lt;project&gt; --test-reporter=tap ./add.test.js",
    "startedAt": "2026-11-27T18:12:00.000Z",
    "finishedAt": "2026-11-27T18:12:00.100Z",
    "exitCode": 1,
    "timedOut": false,
    "passed": 0,
    "failed": 1,
    "outcome": "failed",
    "log": "AssertionError: expected 3, received 0"
  },
  "test": {
    "path": "add.test.js",
    "content": "const test = require('node:test'); test('adds', () =&gt; require('node:assert/strict').equal(require('./add.cjs').add(1,2), 3));"
  },
  "clarification": null
}</pre></td>
<td><p>The following state update shows the branch where the workflow detects a missing implementation and classifies it directly.</p><pre>{
  "execution": {
    "id": 1,
    "testFile": "add.test.js",
    "passedTestFiles": [],
    "command": "node --permission --allow-fs-read=&lt;project&gt; --test-reporter=tap ./add.test.js",
    "startedAt": "2026-11-27T18:12:00.000Z",
    "finishedAt": "2026-11-27T18:12:00.100Z",
    "exitCode": 1,
    "timedOut": false,
    "passed": 0,
    "failed": 1,
    "outcome": "failed",
    "log": "Error: Cannot find module './add.cjs'"
  },
  "assessment": {
    "decision": "expected_failure",
    "reason": "The required implementation module add.cjs has not been created."
  }
}</pre><p>Tester diagnoses return the same <code>assessment</code> shape. The result determines whether the workflow calls Coder, repairs tests, advances an already-passing feature, or pauses.</p></td>
</tr>
<tr>
<th scope="row">4. Coder implements</th>
<td><pre>{
  "spec": "Export add(a, b) from add.cjs.",
  "feature": {
    "title": "Addition",
    "criteria": [
      "add(1, 2) returns 3"
    ],
    "testFiles": [
      "add.test.js"
    ],
    "implementationFiles": [
      "add.cjs"
    ],
    "relatedFiles": []
  },
  "tests": [
    {
      "path": "add.test.js",
      "content": "const test = require('node:test');\nconst assert = require('node:assert/strict');\ntest('adds two integers', () =&gt; assert.equal(require('./add.cjs').add(1, 2), 3));\n"
    }
  ],
  "execution": {
    "testFile": "add.test.js",
    "passedTestFiles": [],
    "command": "node --permission --allow-fs-read=&lt;project&gt; --test-reporter=tap ./add.test.js",
    "outcome": "failed",
    "exitCode": 1,
    "timedOut": false,
    "passed": 0,
    "failed": 1,
    "log": "Error: Cannot find module './add.cjs'"
  },
  "assessment": {
    "decision": "expected_failure",
    "reason": "The required implementation module add.cjs has not been created."
  },
  "target": {
    "path": "add.cjs",
    "content": null
  },
  "relatedFiles": []
}</pre><p>The workflow includes <code>execution</code> when a check has run, and <code>clarification</code> and <code>approvedPackages</code> when present. Files above the shared input budget use this entry shape:</p><pre>{
  "path": "large.test.js",
  "omitted": "Input size limit; use readFile."
}</pre></td>
<td><p>Coder returns the full file content.</p><pre>{
  "content": "exports.add = (a, b) =&gt; a + b;\n"
}</pre><p>Each call returns content for a single <code>target.path</code>. After writing that file, the workflow sends the next target and refreshes its related file snapshots. It sets <code>phase</code> to <code>Green</code> after all planned implementation files are written.</p></td>
</tr>
<tr>
<th scope="row">5. Green verification</th>
<td><p>The runner executes each planned test file against the latest implementation. Each execution in checks.json identifies its testFile. Once all files pass, the workspace suite runs as a separate Regression check.</p></td>
<td><p>When each planned file has a passing case and the full suite passes, verification sends this state update to <code>plan</code>. A failure updates the execution evidence and can trigger a bounded repair.</p><pre>{
  "execution": {
    "id": 2,
    "testFile": "add.test.js",
    "passedTestFiles": ["add.test.js"],
    "command": "node --permission --allow-fs-read=&lt;project&gt; --test-reporter=tap ./add.test.js",
    "startedAt": "2026-11-27T18:12:05.000Z",
    "finishedAt": "2026-11-27T18:12:05.100Z",
    "exitCode": 0,
    "timedOut": false,
    "passed": 1,
    "failed": 0,
    "outcome": "passed",
    "log": "ok 1 - adds two integers\n# pass 1\n# fail 0"
  },
  "resume_node": "advance"
}</pre></td>
</tr>
<tr>
<th scope="row">6. Advance or finish</th>
<td><p>The workflow uses the current <code>index</code>, ordered <code>features</code>, and the verification result.</p></td>
<td><pre>{
  "index": 1,
  "execution": {},
  "assessment": {}
}</pre><p>If another feature remains, the workflow returns to Tester. After the last feature, it packages the project and saves the Coordinator report.</p></td>
</tr>
</tbody>
</table>

`State` contains JSON-compatible planning and execution data, the current verification phase, and the saved step name. LangGraph transitions use conditional
edges or `Command.goto`. Agent payloads are built explicitly from the fields
above. Model task instructions and output format are added by the runtime.
`TaskRecord` provides separate metadata for persisted task handoffs.

`run_step` saves `continuation.resume_node` and the input before the external
operation. `resume_at` maps the saved substep to its owning graph node. The saved `file_index` identifies the pending file. Older checkpoints without file targets acquire paths for pending features. Existing
Red, Green and diagnosis checkpoints remain readable. Pending diagnoses or repairs with legacy suite-only evidence repeat the scoped check. Retrying a blocked regression rechecks each planned test file in the saved Red or Green phase before the suite. Legacy environment
checkpoints map to test authorship or the affected check. A legacy final-review
checkpoint after all features passed proceeds to packaging. The selected provider and project files stay attached
to the run.

## On-demand roles and execution

`TDDRun.__init__` reads the saved provider and supplies it, the run context and
shared storage to `AgentRuntime` for scoped task assignments and results.
The workflow constructs lightweight role objects only when needed.
`write_tests` passes `Tester(self.runtime).write_cases` to `generate_files`.
`generate_files` builds the task for each planned file and supplies
`write_output` as the callback that applies the validated response.

Each role owns one stable `SYSTEM_PROMPT`. Its task methods supply instructions,
output schemas and allowed tools for the current invocation. Runtime passes
worker `instructions` in the task message and the Pydantic class in LangChain's
`response_format`. All adapters use `ProviderStrategy` through the gateway.
Codex submits a native output schema, Groq submits strict `response_format`,
and Gemini submits a JSON response schema. Structured calls with role tools
return one `reply` containing either the final `content` or a nonempty tool
request list. LangChain executes requested tools and continues with the results
as context. Tester and Coder normally receive all planned file snapshots and
submit `FileContent` without tools. When the context budget omits a snapshot,
they can use the role-scoped `readFile` tool to read it. Missing npm imports
detected by the runner go through workspace package approval. If Groq rejects this combined JSON
schema, its adapter retries once with the final role schema. LangChain returns a validated
`structured_response` before the runtime applies the output. Each Planner feature
returns `checks` with `testFiles` and `stylesheets` arrays. The backend requires at least one test or stylesheet,
then stores them as `testFiles` and `cssFiles`. Tester diagnosis uses
separate decision lists for Red and Green. The backend checks the exact UTF-8
byte count, workspace paths, unique targets, and runner evidence locally.
An invalid handoff pauses the run. Creating a role object makes no model request and
opens no MCP connection. Each invocation has its own conversation and budget. It never reads
`assessment`, `taskFeature` or other model input to infer recording metadata.
The workflow supplies `TaskRecord` separately to enrich lifecycle records.
Worker methods supply their stage; runtime automatically records scoped stages
with empty task metadata when none was supplied.
`execute` returns an `AgentResponse` containing the validated output and conversation
messages. Role methods return its output; API uses its aggregated model metadata.

Read these files by responsibility:

- `agents/gateway_model.py`: translates LangChain messages and normalized gateway
  responses. It has no recorder or usage-persistence responsibility. Only the
  existing `LLMGateway` and provider adapters perform provider calls.
- `agents/tools.py`: provides structured file outputs and the bounded
  `readFile` fallback. The fallback calls `readFile` on the role's MCP server;
  `runtime.execute` opens that `AgentMCPClient` only when file tools are enabled.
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

File authoring records a checkpoint before each model call. When a response
fails validation or a provider interrupts the call, the run can resume at the
pending file or coordinated group. Earlier written files can provide context.

## Chat API and Coordinator boundary

`coordinate` lives in `api/chat.py`. It creates runtime with an explicit provider,
settings and request ID, constructs `Coordinator`, converts HTTP messages into
plain role/content pairs, and translates the response plus any run action into
the existing HTTP response. Validation, disconnect handling and HTTP error mapping
remain in the API layer.

`agents/coordinator.py` contains the chat role only. `Coordinator.respond` accepts
plain conversation messages, owns its prompt and start/get/resume/listFiles/readFile tools, and
calls the same `runtime.execute` as the other roles. It receives `RunService` and
workspace/selected-run scope explicitly; it does not know FastAPI, ChatInput or
the application object. Cancellation stops a run started/resumed by that request.
Injected tools retain their `return_direct` behavior and use the runtime's model
and tool budgets.

Workspace chat lists the current project's regular files and may read listed
UTF-8 files up to 30,000 bytes each. It uses the shared project-relative path
validation; symlinks and storage-managed metadata files do not appear in the list.
General chat has no workspace file tools. These reads do not write project files
or attach the whole project to every model call.

CSS validation uses a fixed Stylelint version and does not compare computed
styles. This avoids model-authored assertions about browser serialization.
On resume, stored `browserChecks.stylesheets` from older runs become `cssFiles`;
stored computed-style assertions are dropped.

Chat runtime needs no run: `context` and `storage` default to `None`. A selected
run ID scopes chat tools, not the execution's accounting. Gateway records remain
`caller: chat` with the request ID; they are not charged to the queried run.
Development calls supply context/role and keep run usage. File tools require a
run context and storage. Scoped worker stages without lifecycle storage are
rejected before model execution; raw scoped model conversations can still rely
on gateway accounting alone.

The final report is generated by `TDDRun.summarize_completion`, with
the workflow's deterministic completion summary as a fallback.
The workflow persists the final report through `FileStorage.complete_run`.

## Recording without scattered storage calls

`AgentRuntime.execute` submits one task result after validation, failure or
cancellation. Written paths are retained on failure. Diagnostic events contain
safe codes or exception class names. The file-tool adapter emits a refresh
notification after successful writes.

Business transitions remain explicit: workflow calls `FileStorage.block_run`,
`complete_run`, `fail_run` and `record_checks`, which save the related state and
event in the existing persistence owner. Package approvals and diagnoses emit events at their respective execution points. There is no decorator, event bus or graph registry inferring business events.
Checkpoint persistence remains in the workflow because it controls resumption.

## Tracing the Coder handoff

Follow `code(state)` → `implement(state)` → `generate_files` →
`file_input` → `Coder.implement` → `AgentRuntime.execute` → `LLMGateway.complete`.

`file_input` reads the current target, feature tests, and planned related files
from the workspace within an 18,000-character budget. Target content is null
when the file does not yet exist. Files above the remaining budget are marked
for fall-back reads. Test authors receive existing test context and the public
interfaces from the feature's `publicInterface`, `exports` and spec. Coder receives the feature's actual test contents and
the latest runner evidence. Both roles can request an approved extra package.

`generate_files` opens one `AgentMCPClient` for the authoring role and step.
`write_output` validates the content and saves the single planned path with that
server's `writeFile` tool. A refused write blocks the run with the MCP error
text; a server that cannot start blocks the step. The workflow emits the refresh event and records the
written path on that task. Task metadata
remains separate from the model payload.

## Readability boundaries

- Start at `build_graph`, then read the node methods for their outgoing transitions. `execute` owns top-level error handling and `finish` owns packaging.
- `route_assessment` is an evidence-only decision. `assess` applies the run's repair budget and writes the diagnostic event.
- Each role supplies an explicit event stage to `AgentRuntime.execute`; event text does not depend on parsing prompt punctuation.
- The graph state remains a small `TypedDict` of JSON-compatible values because blocked runs persist it. Planner and Tester model outputs use Pydantic where their structure is enforced.
- Add a new module only when it gains a separate responsibility. A new graph node does not automatically need a new agent or a new MCP tool.

The integration tests in `backend/tests/test_tdd_workflow.py` replace Google responses with deterministic fixtures while exercising the real graph, role-scoped file writes, Node checks, clarification/resume, and download path.
