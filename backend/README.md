# AI Coder backend

`ai_coder.orchestration.run(prompt)` sends the original prompt to `Planner.plan(prompt)`
and passes the validated contract directly to `Tester.write_tests(contract)`.
Each interface declares a project-relative `filePath`, validated against the
same path rules as Coder's implementation files. Coder
receives the locked contract and test paths. After Coder delivers the implementation,
`check()` stages the implementation in a fresh temporary directory, runs Node
tests with `node --test`, and runs browser tests with Playwright. Run the workflow from `backend/` with Python 3.11 or newer
and Node.js on `PATH` with support for `--permission` and
`--experimental-test-isolation=none`. Verified on Node.js 22.15.0 and 24.10.0.

```bash
python -m pip install -e '.[dev]'
python -m ai_coder '建立一份爵士樂歌單，並讓我匯出它'
python -m pytest
```

All three roles call Groq through `LLMGateway.complete` and `GroqAdapter`. Set
`GROQ_API_KEY` in the shell or `backend/.env.local`. `AI_CODER_GROQ_API_KEY` is
also accepted. `GROQ_MODEL` defaults to `openai/gpt-oss-120b`, and
`GROQ_TIMEOUT_SECONDS` defaults to 60. Settings use shell values first, then
`backend/.env.local`, then `backend/.env`. The first Planner call uses Groq
JSON Object Mode. Later agent calls use local Groq function calling and the backend
validates their final replies. The configured model must support local function calling.

The first Groq request starts immediately when the backend is idle and the
previous cooldown has elapsed. Each subsequent HTTP request waits at least 60
seconds after the previous attempt finishes, including tool continuations and
retries. Canvas runs in the same backend share this pacing across workspaces.
`GROQ_TIMEOUT_SECONDS` applies to each HTTP attempt after its wait.
Model-call records separate cooldown and queue time (`pacingMs`) from time spent
on HTTP requests (`providerMs`). The first check runs after Coder returns.
Repair checks run after Tester validates the revised suite.

- Planner can read ranges of generated tests during a repair review.
- Tester writes `tests/*.test.mjs` for Node tests and
  `tests/*.browser.test.mjs` for browser tests. Tester can read the previous
  suite during a repair and must deliver a complete suite on each pass.
- Coder can read generated tests and implementation and write implementation files.

File tools operate on artifacts for this run. Writes are staged in a temporary
directory. Handoff messages carry file paths, the contract, and a compact failure
summary when available. Source is sent on demand in read results and in the
model's write arguments.

When Groq rejects a Coder or Tester tool call, the backend retries that model
turn once with a format diagnostic. For schema errors it can name missing fields
in a tool call. The retry continues from the last valid tool result. The gateway records the
retry count as `invalidToolCallRetries`.

The command prints JSON with `status`, `contract`, `tests`, `implementation`, and `checks`.
Tester delivers at least one written test file and covers every contract criterion.
If the expected result is unresolved, Tester reports the criterion ID, concrete
input, and decision needed. If the expected result is defined but Tester cannot
write an executable test, it reports the criterion ID and testing blocker.
When an agent stage rejects a delivery, Planner receives the original prompt,
the last valid contract (if available), and the failing stage's error. The run
restarts through Tester, Coder, and `check()`. The failing role receives
the same error when it runs again. Further delivery errors repeat the restart.

A passing check sets `status` to `completed`. On failure, Planner reviews the
original request, current contract, and failure summary, reading tests as needed.
Coder receives the reviewed contract, file paths, and the same failure summary.
Tester then updates and validates the full test suite against the reviewed contract,
and the same `check()` runs the updated suite. Repair continues until a check
passes or the run is stopped. If the test runner cannot start, the run returns
`needs_fix` and exits with code 1.
Each check includes the actual Node exit code, reported test counts, error
codes, and the last 20,000 bytes of combined output, and is appended to
`backend/records/checks.jsonl` or the file selected by `CHECK_RECORD_PATH`.

Browser test files use plain JavaScript. Tester calls
`test('[C1] description', async ({ page }) => { ... })` and can use
`assertEqual(actual, expected)` to compare lists and JSON objects. The runner
exposes scoped Playwright operations, including `page.reload()`,
`page.locator(selector).evaluateAll(fn, arg)` to read DOM data, and
`page.downloadJSON(selector)` to click and inspect a real download.
Test code runs in an offline Chromium context with no Node imports. Each test
gets a separate application browser context restricted to the temporary
project's preview origin. Browser files use the operations listed in the Tester
prompt.
Install Chromium with `python -m playwright install chromium` in the backend
environment. The runner can also use an installed Chrome. Run the browser
integration test with `AI_CODER_TEST_BROWSER=1 python -m pytest`.
Each browser outcome is stored under `browserChecks` in the check record.

The Node process receives an empty environment and permission to read its
temporary project. It has a 60-second deadline. Node's permission model limits
ordinary file and process access. For hostile test code, run the backend in an
OS sandbox with restricted filesystem and network access.

Model-call records start when the gateway receives the request and append to
`backend/records/llm.jsonl`, or to
the path set in `LLM_RECORD_PATH`. They include IDs, the outcome, duration,
and normalized token counts when available. Credentials, prompt text, and
model response content are excluded from the records.

## Connect Agent Canvas

Start the API from `backend/` using the same Python environment and Groq settings
as the command-line workflow.

```bash
python -m uvicorn ai_coder.main:create_app --factory --app-dir src --host 127.0.0.1 --port 8000
```

In another terminal, start Canvas from the repository root.

```bash
VITE_ENABLE_MSW=false VITE_API_BASE_URL=http://127.0.0.1:8000/api npm --prefix frontend run dev
```

Open `http://127.0.0.1:5173`, create or select a workspace, and enter generation
requirements in its conversation panel. Canvas uses Groq and displays run
progress, test results, and files. A result with a root `index.html` opens on a
separate local preview origin. The frontend can also set a Groq key and model in
memory for subsequent runs.

The API runs as one local server process and starts one run at a time per
workspace. It saves each run's project snapshot under `workspaces/` or
`AI_CODER_WORKSPACES_ROOT`. The default allowed Canvas origins are
`http://127.0.0.1:5173` and `http://localhost:5173`. Set `AI_CODER_CORS_ORIGINS`
to a comma-separated list if Canvas uses a different local port.
