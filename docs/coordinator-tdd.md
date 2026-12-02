<!-- Author: Ching Kao; Student ID: 85768427 -->
# Coordinator and feature TDD workflow

Workspace chat invokes the LangChain Coordinator. The production backend schedules a LangGraph StateGraph for each development run. Planner, Tester, Coder and Coordinator share the same LLM gateway with the selected Gemini or Groq adapter.

## From chat to a run

```mermaid
flowchart TD
    user["User enters a request in chat"] --> coord{"Coordinator agent interprets intent"}
    coord -->|"Conversation or clarification"| reply["Coordinator replies or asks a question"]
    reply --> user
    coord -->|"Progress request"| query["getRun reads the selected run"]
    query --> reply
    coord -->|"Answer to a blocked run"| resume["resumeRun saves clarification against the same run ID"]
    resume --> plan
    coord -->|"Development request is clear"| start["startRun creates and schedules a run"]
    start --> ack["Coordinator acknowledges the request with its run ID"]
    start --> plan["Planner agent defines the spec, acceptance criteria and ordered features"]
    plan --> loop["LangGraph runs the TDD cycle for each feature"]
    loop -->|"All features verified"| result["Backend packages the project and records completion"]
    result --> notify["Coordinator reports back to the user"]
```

The chat can clarify a request before a workspace is selected. Starting a run binds it to a workspace. If a run needs requirement clarification, the Coordinator attaches the user's answer to that run ID and the Planner revises the affected feature. Provider interruptions instead retain the input and name of the interrupted step in `run.json` (`continuation.resume_node`). Retrying that run, including after restarting the backend or selecting another model of the same provider, starts at that node without repeating planning, environment setup, or completed features. Older continuations without a node name retain the previous planning-based behavior. Node checkpoints preserve the prior execution and diagnosis; they do not preserve an in-flight agent's model conversation. Authoring checkpoints retain the pending file or coordinated group and use current workspace contents when resumed.

Generated projects use native HTML, CSS and JavaScript with a fixed,
read-only `node:test` runner. When Planner identifies a browser app and the
workspace has no root `index.html`, the workflow creates the missing
`index.html`, `styles.css`, and `app.js` before Tester runs. The default page
imports `init` from `app.js` as an ES module and calls it with the `#app` mount element. A workspace
with an entry page uses its existing files.
For a new browser project using that starter entry, plan validation adds root
`app.js` to each feature's implementation targets until a feature replaces
`index.html`, so each earlier feature can connect its code before its own checks. Unknown `relatedFiles` are omitted
because they are optional reading context; implementation and test target
paths remain validated. For browser projects the backend provisions `jsdom`
as a development dependency before verification or test authorship.
The Tester receives the available package in `testPackages`. For browser projects
the backend also provisions the canonical DOM test loader at
`test/helpers/loadApp.js`, which installs the JSDOM document as the global
document before importing the app module. Tests may also pass the JSDOM
document or mount element directly to an initializer (see the contract in [interfaces.md](interfaces.md)). When Red fails
because the starter entry still needs the planned implementation, the workflow
can send the first implementation task to Coder. Real browser
checks still cover rendering and actual downloads. The backend packages
the project once all features pass verification.

The runner detects missing bare npm imports and blocks the current step with
the package name. The user replies `approve <package>@<version>`
or `decline <package>` in the same workspace chat. The backend verifies the
literal user reply. Approval installs the dependency locally with lifecycle
scripts disabled and resumes the blocked step. Declining returns to Planner to
revise within the fixed stack. An installation error blocks the run and keeps
the explicit approval for retry.

The workspace's `approved-packages.json` stores approvals after installation,
outside the generated project. Existing project files and declared dependencies
are preserved. An approved installation pauses if the manifest also contains an
unapproved dependency. Existing Jest tests need to be rewritten using
`node:test`. Existing checkpoints for removed environment steps resume at test
authorship or the original Red/Green check.

## One feature from Red to Green

The graph runs `plan → tests → verify → code → verify → plan`.
The same `verify` node handles Red and Green. The [handoff table](langgraph-code-guide.md#workflow-and-handoff-state)
lists the exact graph fields, task inputs, and workspace outputs.

```mermaid
flowchart TD
    spec["LangGraph passes the feature spec and acceptance criteria"]
    spec --> write["Tester returns test content for the workflow to write"]
    write --> before["Runner checks each planned test file individually"]
    before --> review["Tester agent compares the actual result with the spec"]
    review --> redRoute{"LangGraph routes the Tester's assessment"}
    redRoute -->|"Feature is missing as expected: Red"| code["Coder agent reads the spec, tests and failure, then returns implementation content for the workflow to write"]
    redRoute -->|"Test is invalid or misses a criterion"| write
    redRoute -->|"Test harness cannot observe the implementation"| write
    redRoute -->|"Failed test hook reported blocked; one setup repair"| write
    redRoute -->|"Already passing and criteria verified"| regression["Run the full project suite"]
    redRoute -->|"Unclear spec or environment blocker"| pause["Record the blocker and notify the Coordinator"]
    code --> after["Runner rechecks the same planned test files"]
    after --> greenRoute{"LangGraph checks the runner result"}
    greenRoute -->|"Each planned file passes"| regression
    regression -->|"Passed"| done["LangGraph completes the feature"]
    regression -->|"Previously passing test regressed"| diagnose
    regression -->|"Unattributed failure or no passing baseline"| pause
    greenRoute -->|"Failure or execution error"| diagnose["Tester agent diagnoses this execution"]
    diagnose --> fixRoute{"LangGraph applies the diagnosis and repair limit"}
    fixRoute -->|"Implementation defect and budget available"| code
    fixRoute -->|"Test or harness defect"| write
    fixRoute -->|"Blocker, unknown cause or budget exhausted"| pause
```

Both phases of the verify node check the same planned files in order, stopping at the first failure. Each file must register at least one passing test. A test repair targets the failed file, then verification starts from the first planned file again. Each hands the next agent a recorded execution from the same run and feature. A failing assertion about required behavior can establish Red. A missing host Node executable blocks verification. If a Red test hook fails and the Tester calls it blocked, the workflow gives the Tester one bounded chance to repair its setup before pausing. During implementation repairs the Coder changes application code and reruns the same tests. The Tester revises tests only when the diagnosis identifies a defect in the tests or the spec changes.

If the project suite fails in a test owned by an earlier completed feature, or in an existing workspace test that passed an earlier full-suite check, the workflow gives Tester the failing test and runner result for Green diagnosis. An implementation defect routes to the current feature's Coder with both current tests and the failing regression test; it consumes a normal repair round. After the write, the workflow reruns current tests and the full suite. A test or harness defect, an unlocated suite failure, a timeout, or a failure without a passing baseline still pauses for review. The regression diagnosis checkpoint preserves this evidence across provider interruptions.

## Feature contract checks

Planner lists the functions each feature's tests call in `exports`, for example:

```json
{
  "exports": [
    {"module": "app.js", "name": "generatePlaylist", "signature": "(songs, options) -> Song[]"}
  ]
}
```

Each module must already exist or be an implementation file of that feature or an earlier one, and each module and name pair is unique per feature. Tester calls only these names and Coder exports them. When a Red or Green check fails, `contract_assessment` in `orchestration/tdd.py` decides who must change before any model diagnosis (`workspaces/contract_checks.py`):

- Green, and a declared module parses as an ES module without a declared name: implementation defect, routed to Coder with the missing `module: name` list. Node links the module graph to read export names, including local re-exports, without evaluating any module.
- Red or Green, and the runner reports a call to an undeclared name (`does not provide an export named 'x'` or `app.x is not a function`): test invalid, routed to Tester with the declared names.
- A browser project's failed test breaks the fixed DOM loader rules (`import.meta`, a static `import`, `global.Event`, `global.localStorage`, assigning `global.navigator`, or `closeApp()` without the loaded object): test invalid, routed to Tester outside the repair budget, within the same two harness rewrites per feature as a loader contract error.

These checks answer only on unambiguous evidence. CommonJS modules, modules with no exports, modules that import npm packages, and any other failure still go to Tester diagnosis. The import scope check also finds literal `import('./x.js')` and `require('./x.js')` loads of files assigned to a later feature; computed specifiers still run normally.

An absent project JavaScript module identified by the runner is routed deterministically to Coder when it matches the specified module paths (or no paths were specified). Red treats this as expected failure; Green treats it as an implementation defect. Imports outside the project, npm packages, test files, and paths conflicting with an explicitly specified module remain outside this shortcut. Other failures still use Tester diagnosis. Completion relies on Planner's criteria and Tester's executable coverage.

When a test run reports SyntaxError, the executor performs up to ten seconds of `node --check` on the implicated JavaScript files. It selects the ES module parser explicitly when the loader identifies the module. If a compiler error has no source location, the fallback also checks CommonJS before assigning the error to a typeless `.js` file. A verified syntax failure in the scoped test goes straight to Tester. A verified syntax failure in an implementation file goes straight to Coder, targeting just that file during Green repair. These paths skip the model diagnosis. If syntax attribution is unavailable, the original failure is retained for diagnosis.

Tester diagnoses DOM loading defects from execution results and test source. Passing a JSDOM document or mount element directly to the application is valid. The canonical loader reports a harness-contract error when a test replaces an ES module export or calls `closeApp` without the complete loaded object. Red and Green route that error directly to Tester, without model diagnosis or a Coder repair. These contract corrections and a Red harness defect allow up to two rewrites per feature outside the regular repair budget. Other test assumptions still require diagnosis.

Repair budget is per feature and global: at most four repair rounds per feature (`max_repairs_per_feature`, default 4) and at most six per run (`max_repairs`, default 6), so one bad feature cannot eat the whole run. A repair round is charged when routing returns to Tester or, in Green, to Coder. Red routing to Coder is not charged. Transient provider errors (rate limit, timeout) do not consume repair budget: the shared LLM gateway retries them up to three attempts with backoff, and a turn interrupted by a provider error resumes at the same node without re-charging.

## Running and verifying the workflow

Use Node.js 22.13+ for the runner. Install the backend dependencies, start both services with MSW disabled, select a workspace, and configure the selected provider in the chat panel. A small development request is “Implement a CommonJS module that exports add(a, b). It must add two integers.” Progress and the final Coordinator report appear in that conversation. A blocked run accepts clarification in the same chat.

Before executing a scoped test, the runner parses its static ES module imports when later features have pending implementation targets. A direct local import of a file assigned only to a later feature produces a static import check result. The workflow uses it to route the affected test file back to Tester within the existing repair limit. Literal `import()` and `require()` paths are checked the same way; computed specifiers still use normal test execution and diagnosis.

Planner lists CSS files in `checks.stylesheets` for the workflow's fixed Stylelint check. For example:

```json
{
  "stylesheets": ["styles.css"]
}
```

An empty `testFiles` list is valid for a CSS-only feature. The backend installs a pinned Stylelint version as a fixed test dependency, then validates CSS syntax without project-specific lint rules. A CSS-only feature always gets a Coder turn after Red: lint alone cannot prove the requested styling exists. Green failures route to Coder within the repair budget. Regression reruns Stylelint on project CSS and the Node suite where present. The workflow no longer accepts Planner-generated computed-style assertions or requires Chrome for CSS checks.

The Node regression suite uses the same per-file command as Red and Green. It
starts a fresh process for each test file, aggregates the outcomes in one
record, and shares one timeout budget across the suite.

Each run stores role handoffs in `tasks.json`, Node and Stylelint checks in `checks.json`, and routing decisions and Coordinator reports in `events.jsonl`. Scoped Node checks include the project-relative `testFile`. The `command` field identifies Stylelint checks. Regression failures outside the diagnosed repair route pause with the check ID and failure details. After workspace changes, retry verifies the feature files and the suite again. A blocked run keeps the current feature and spec in `run.json` across backend restarts. An interrupted active run is marked failed on startup. Completed runs expose their project ZIP through the download API.

For an existing project, Planner gets a single `files` inventory. Each entry has its project-relative path. Up to eight selected files also carry direct incoming references and line-numbered excerpts, prioritized by the request, entry points, and direct references. Excerpts are capped at 1,400 characters per file. The backend indexes static ES module and HTML asset references without a model call. Selector expressions in source can appear in the excerpts. Planner can use read-only `readFile` for missing context. It records existing test and source targets, relevant dependencies in `relatedFiles`, and public exports or selectors in `publicInterface`. Tester gets that contract and existing test contents. Coder gets the selected source and dependency contents and writes only the designated target. Files present before planning can be shared by earlier features using their existing interfaces. Each agent invocation has a model-call, tool-call, and consecutive-tool-error limit in `agents/runtime.py`; graph repairs have a separate limit. LangGraph publishes tasks and records submissions through the existing storage service. Both verification phases call the same execution service as the MCP `runChecks` tool.

Run `backend/e2e/run.sh chat-run` for the Chrome walkthrough, or run `.venv/bin/python -m pytest tests/test_tdd_workflow.py` from `backend/` for the chat API, clarification/resume, repair and ZIP checks. Both tests substitute deterministic Gemini responses and execute the real graph, role-scoped file writes and Node tests.

## Mixer example request

To try the Mixer example, submit the [original product prompt](../backend/e2e/mixer-request.md)
in a new workspace. The workflow uses the standard browser starter. If the
backend has a `YOUTUBE_API_KEY`, Planner can look up public music videos as
references while designing the app.
