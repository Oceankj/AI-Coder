import asyncio
import json
import os
from copy import deepcopy
from io import BytesIO
from unittest.mock import AsyncMock
from zipfile import ZipFile

import httpx
import pytest

from ai_coder.checks import CheckResult
from ai_coder.config import Provider, Settings
from ai_coder.llm import groq
from ai_coder.llm.gateway import LLMGateway
from ai_coder.main import create_app
from ai_coder.orchestration import run
from ai_coder.storage.records import JsonlRecords

PROMPT = "建立一份爵士樂歌單，並讓我匯出它"
HttpClient = httpx.AsyncClient


@pytest.fixture
def contract_payload():
    return {
        "requirements": [
            {"id": "R1", "source": "建立一份爵士樂歌單", "outcome": "Generate a jazz playlist."},
            {"id": "R2", "source": "讓我匯出它", "outcome": "Export the generated playlist."},
        ],
        "decisions": [
            {"requirementId": "R2", "choice": "Export JSON", "reason": "The prompt leaves the format open."},
        ],
        "interfaces": [
            {"id": "generate", "filePath": "src/jazzPlaylist.mjs", "entryPoint": "createJazzPlaylist(catalog)",
             "input": "Catalog", "output": "Playlist"},
            {"id": "export", "filePath": "src/jazzPlaylist.mjs", "entryPoint": "exportPlaylist(playlist)",
             "input": "Playlist", "output": "JSON"},
        ],
        "criteria": [
            {
                "id": "C1", "requirementId": "R1", "uses": ["generate"], "rule": "Select jazz songs.",
                "example": {"input": [{"id": "a", "genre": "jazz"}], "expected": ["a"]},
            },
            {
                "id": "C2", "requirementId": "R2", "uses": ["export"], "rule": "Serialize the playlist.",
                "example": {"input": ["a"], "expected": '["a"]'},
            },
        ],
    }


@pytest.fixture
def tester_payload():
    return {
        "files": [{
            "path": "tests/playlist.test.mjs",
            "content": """import test from 'node:test';
import assert from 'node:assert/strict';
import { createJazzPlaylist, exportPlaylist } from '../src/jazzPlaylist.mjs';

test('[C1] selects jazz songs', () => {
  assert.deepEqual(createJazzPlaylist([{ id: 'a', genre: 'jazz' }]), ['a']);
});

test('[C2] exports the playlist', () => {
  assert.equal(exportPlaylist(['a']), '["a"]');
});
""",
        }],
    }


@pytest.fixture
def coder_payload():
    return {
        "files": [{
            "path": "src/jazzPlaylist.mjs",
            "content": """export function createJazzPlaylist(catalog) {
  return catalog.filter(song => song.genre === 'jazz').map(song => song.id);
}

export function exportPlaylist(playlist) {
  return JSON.stringify(playlist);
}
""",
        }],
        "blockedCriteria": [],
    }


@pytest.fixture
def coder_repair_payload():
    return {}


@pytest.fixture
def planner_repair_payload(contract_payload):
    return deepcopy(contract_payload)


@pytest.fixture
def tester_repair_payload(tester_payload):
    return deepcopy(tester_payload)


@pytest.fixture
def extra_tool_actions():
    return {}


@pytest.fixture
def rejected_coder_write():
    return []


@pytest.fixture
def restart_deliveries():
    return {}


@pytest.fixture
def mocked_groq(
    monkeypatch, tmp_path, contract_payload, tester_payload, coder_payload, coder_repair_payload,
    planner_repair_payload, tester_repair_payload, extra_tool_actions, rejected_coder_write, restart_deliveries,
):
    records_path = tmp_path / "llm.jsonl"
    checks_path = tmp_path / "checks.jsonl"
    settings = Settings(groq_api_key="test-key", llm_record_path=records_path, check_record_path=checks_path)
    monkeypatch.setattr("ai_coder.orchestration.load_settings", lambda: settings)
    clock = 0.0
    last_finished = None

    async def advance(seconds):
        nonlocal clock
        clock += seconds

    monkeypatch.setattr(groq, "monotonic", lambda: clock)
    monkeypatch.setattr(groq, "sleep", advance)
    requests = []
    restarts = 0

    def reply(request):
        nonlocal last_finished, restarts
        if last_finished is not None:
            assert clock - last_finished == 60
        else:
            assert clock == 0
        last_finished = clock
        payload = json.loads(request.content)
        messages = payload["messages"]
        if len(messages) == 2:
            requests.append({**payload, "followups": []})
        else:
            requests[-1]["followups"].append(payload)
        tools = {entry["function"]["name"] for entry in payload.get("tools", [])}
        in_repair = checks_path.exists()
        if in_repair:
            assert json.loads(checks_path.read_text().splitlines()[-1])["outcome"] == "failed"
        evidence = json.loads(messages[1]["content"]) if tools else None
        tool_results = [json.loads(message["content"]) for message in messages if message["role"] == "tool"]
        actions = []
        if not tools:
            assert payload["response_format"] == {"type": "json_object"}
            if "restarting a Music Playlist Mixer generation" in messages[0]["content"]:
                restarts += 1
                if restarts == restart_deliveries.get("cancel_on_restart", 2):
                    raise asyncio.CancelledError
            response = restart_deliveries.get("planner", contract_payload) if restarts else contract_payload
        elif tools == {"read_file"}:
            assert in_repair
            actions.extend(extra_tool_actions.get("planner", []))
            if evidence["testPaths"]:
                actions.append(("read_file", {"path": evidence["testPaths"][0], "start_line": 4, "end_line": 6}))
            response = planner_repair_payload
        elif payload["messages"][0]["content"].startswith("## Role\nYou are the Tester."):
            assert tools == ({"read_file", "write_file"} if in_repair else {"write_file"})
            actions.extend(extra_tool_actions.get("tester", []))
            delivery = tester_repair_payload if in_repair else tester_payload
            if restarts >= restart_deliveries.get("repair_on_restart", 1) and not in_repair:
                delivery = restart_deliveries.get("tester", delivery)
            if "files" in delivery:
                actions.extend(("write_file", file) for file in delivery["files"])
                response = {"result": {"files": [file["path"] for file in delivery["files"]]}}
            else:
                response = {"result": delivery}
        else:
            assert tools == {"read_file", "write_file"}
            assert ("checkSummary" in evidence) == in_repair
            actions.extend(extra_tool_actions.get("coder", []))
            if evidence["testPaths"]:
                actions.append(("read_file", {"path": evidence["testPaths"][0], "start_line": 3, "end_line": 3}))
            if in_repair:
                actions.append(("read_file", {"path": evidence["implementationPaths"][0], "start_line": 1, "end_line": 2}))
            delivery = coder_repair_payload if in_repair else coder_payload
            if restarts >= restart_deliveries.get("repair_on_restart", 1) and not in_repair:
                delivery = restart_deliveries.get("coder", delivery)
            actions.extend(("write_file", file) for file in delivery["files"])
            response = {"blockedCriteria": delivery["blockedCriteria"]}

        if tools:
            assert "response_format" not in payload
        if len(tool_results) < len(actions):
            name, args = actions[len(tool_results)]
            if payload["messages"][0]["content"].startswith("## Role\nYou are the Coder.") and name == "write_file" and rejected_coder_write:
                return httpx.Response(400, json={"error": {
                    "code": "tool_use_failed",
                    "failed_generation": rejected_coder_write.pop(),
                }})
            message = {"content": None, "tool_calls": [{
                "id": f"call_{len(tool_results)}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }]}
        else:
            message = {"content": json.dumps(response)}
        return httpx.Response(200, json={
            "model": settings.groq_model,
            "choices": [{"message": message}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
        })

    client = httpx.AsyncClient
    transport = httpx.MockTransport(reply)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client(transport=transport, **kwargs))
    return requests, records_path, checks_path


def test_groq_paces_concurrent_adapters_and_rate_limit_retry(monkeypatch):
    clock = 0.0
    sends = []

    async def advance(seconds):
        nonlocal clock
        clock += seconds

    async def reply(request):
        nonlocal clock
        sends.append(clock)
        await asyncio.sleep(0)
        clock += 4
        if len(sends) == 1:
            return httpx.Response(429, headers={"retry-after": "60"}, json={"error": {"message": "rate limit"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "done"}}]})

    monkeypatch.setattr(groq, "monotonic", lambda: clock)
    monkeypatch.setattr(groq, "sleep", advance)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: HttpClient(transport=httpx.MockTransport(reply), **kw))

    async def exercise():
        pacer = groq.GroqPacer()
        adapters = [
            groq.GroqAdapter(api_key="fixture", model="fixture", timeout_seconds=1, pacer=pacer) for _ in range(2)
        ]
        return await asyncio.gather(*(
            adapter.complete([{"role": "user", "content": "test"}], system_instruction="test") for adapter in adapters
        ))

    results = asyncio.run(exercise())
    assert sends == [0, 64.25, 128.25]
    assert sorted(result["usage"]["apiCalls"] for result in results) == [1, 2]


def test_groq_cooldown_does_not_consume_http_timeout(monkeypatch, tmp_path):
    monkeypatch.setattr(groq, "GROQ_REQUEST_INTERVAL_SECONDS", 0.04)
    reply = httpx.Response(200, json={"choices": [{"message": {"content": "done"}}]})
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: HttpClient(transport=httpx.MockTransport(lambda _: reply), **kw))

    async def exercise():
        adapter = groq.GroqAdapter(api_key="fixture", model="fixture", timeout_seconds=0.01)
        gateway = LLMGateway({Provider.GROQ: adapter}, JsonlRecords(tmp_path / "calls.jsonl"))
        for _ in range(2):
            result = await gateway.complete(
                [{"role": "user", "content": "test"}], system_instruction="test", provider=Provider.GROQ,
            )
        return result

    result = asyncio.run(exercise())
    assert result["timing"]["pacingMs"] > 10
    assert result["message"]["content"] == "done"


def test_run_retries_only_rejected_coder_tool_call(mocked_groq, rejected_coder_write):
    requests, records_path, _ = mocked_groq
    rejected_coder_write.append('functions.write_file {"path":"src/jazzPlaylist.mjs" "content":"private-marker"}')

    result = asyncio.run(run(PROMPT))

    assert result.status == "completed"
    assert len(requests) == 3
    rejected, retry, after_write = requests[2]["followups"]
    assert retry["messages"][:-1] == rejected["messages"]
    correction = retry["messages"][-1]["content"]
    assert "Expecting ',' delimiter at line 1" in correction
    assert "Regenerate only the write_file call" in correction
    assert "private-marker" not in correction
    assert retry["tool_choice"] == {"type": "function", "function": {"name": "write_file"}}
    assert after_write["messages"][:-2] == rejected["messages"]
    assert "tool_choice" not in after_write
    records = records_path.read_text()
    completed = [event for event in map(json.loads, records.splitlines()) if event.get("invalidToolCallRetries")]
    assert len(completed) == 1 and completed[0]["apiCalls"] == 2
    assert "private-marker" not in records


def test_run_completes_with_one_check(mocked_groq, contract_payload, tester_payload, coder_payload):
    requests, records_path, checks_path = mocked_groq
    result = asyncio.run(run(PROMPT))

    assert len(requests) == 3
    assert requests[0]["response_format"] == {"type": "json_object"}
    instruction, user_message = requests[0]["messages"]
    assert user_message == {"role": "user", "content": PROMPT}
    assert instruction["role"] == "system"
    assert "- User prompt: See the user message." in instruction["content"]
    assert "- Previously accepted contract, if any: null" in instruction["content"]
    assert "- Available read-only tools and their descriptions: []" in instruction["content"]
    assert "Describe Spotify lookup and sync separately when relevant." in instruction["content"]
    example = json.loads(instruction["content"].split("```json\n", 1)[1].split("\n```", 1)[0])
    assert example["criteria"][1]["example"]["expected"] == ["a", "c"]
    expected_contract = result.contract.model_dump(by_alias=True)
    assert expected_contract == contract_payload
    assert result.tests.model_dump(by_alias=True) == tester_payload

    tester_instruction, tester_contract = requests[1]["messages"]
    test_path = tester_payload["files"][0]["path"]
    assert "Use write_file" in tester_instruction["content"]
    assert json.loads(tester_contract["content"]) == {
        "contract": expected_contract, "testPaths": [], "implementationPaths": [],
    }
    assert [entry["function"]["name"] for entry in requests[1]["tools"]] == ["write_file"]
    assert json.loads(requests[1]["followups"][0]["messages"][-1]["content"]) == {
        "path": test_path, "written": True,
    }

    records = records_path.read_text()
    events = list(map(json.loads, records.splitlines()))
    assert len(events) == 12
    for index, role in enumerate(("planner", "tester", "tester", "coder", "coder", "coder")):
        started, completed = events[2 * index:2 * index + 2]
        assert started["event"] == "started"
        assert started["role"] == role
        assert completed["event"] == "completed"
        assert started["callId"] == completed["callId"]
        assert started["requestId"] == completed["requestId"]
        assert completed["role"] == role
        assert completed["apiCalls"] == 1
        assert completed["totalTokens"] == 30
    assert PROMPT not in records
    assert "selects jazz songs" not in records

    assert result.status == "completed"
    check_result, = result.checks
    assert "--test" in check_result.command
    assert check_result.outcome == "passed"
    assert check_result.exit_code == 0
    assert (check_result.passed, check_result.failed) == (2, 0)
    record = json.loads(checks_path.read_text())
    assert record.pop("attempt") == 1
    assert record.pop("timestamp")
    assert record == check_result.model_dump(by_alias=True)

    coder_instruction, coder_evidence = requests[2]["messages"]
    assert "Write only implementation files." in coder_instruction["content"]
    assert [entry["function"]["name"] for entry in requests[2]["tools"]] == ["read_file", "write_file"]
    assert json.loads(coder_evidence["content"]) == {
        "contract": expected_contract, "testPaths": [test_path], "implementationPaths": [],
    }
    followup = requests[2]["followups"][0]["messages"]
    assert followup[-1]["tool_call_id"] == followup[-2]["tool_calls"][0]["id"]
    read_result = json.loads(followup[-1]["content"])
    assert read_result["content"] == tester_payload["files"][0]["content"].splitlines(keepends=True)[2]
    assert read_result["next_line"] == 4
    assert result.implementation.model_dump(by_alias=True) == coder_payload


@pytest.mark.parametrize("expected_checks", [2, 4])
def test_run_reruns_check_after_repair(
    mocked_groq, contract_payload, tester_payload, coder_payload, coder_repair_payload, expected_checks,
):
    requests, _, checks_path = mocked_groq
    initial_file = coder_payload["files"][0]
    original_source = initial_file["content"]
    initial_file["content"] = original_source.replace("=== 'jazz'", "=== 'pop'")
    helper = {"path": "src/jazzGenre.mjs", "content": "export const jazzGenre = 'jazz';\n"}
    coder_payload["files"].append(helper)
    repaired_file = {
        "path": initial_file["path"],
        "content": "import { jazzGenre } from './jazzGenre.mjs';\n" + original_source.replace("=== 'jazz'", "=== jazzGenre"),
    }
    bad_repair = {**repaired_file, "content": repaired_file["content"].replace("=== jazzGenre", "!== jazzGenre")}
    coder_repair_payload.update(files=[repaired_file if expected_checks == 2 else bad_repair], blockedCriteria=[])

    def progress(role, message):
        if message == f"Running the generated tests (attempt {expected_checks - 1}).":
            coder_repair_payload["files"] = [repaired_file]

    result = asyncio.run(run(PROMPT, on_progress=progress))

    assert len(requests) == expected_checks * 3
    first, second, *later_checks = result.checks
    assert first.outcome == "failed"
    assert first.failure_codes == ["ERR_ASSERTION"]
    assert "not ok 1 - [C1]" in first.log
    repair_evidence = json.loads(requests[4]["messages"][1]["content"])
    assert repair_evidence == {
        "contract": contract_payload,
        "testPaths": [tester_payload["files"][0]["path"]],
        "implementationPaths": [file["path"] for file in coder_payload["files"]],
        "checkSummary": {
            "reason": "ERR_ASSERTION", "codes": ["ERR_ASSERTION"],
            "failures": [{"test": "[C1] selects jazz songs", "path": "tests/playlist.test.mjs",
                          "line": 5, "code": "ERR_ASSERTION"}],
        },
    }
    assert [file.model_dump() for file in result.implementation.files] == [repaired_file, helper]
    assert first.command[-1] == second.command[-1] == tester_payload["files"][0]["path"]
    assert [item.outcome for item in result.checks] == ["failed"] * (expected_checks - 1) + ["passed"]
    assert result.status == "completed"
    if later_checks:
        second_review = json.loads(requests[6]["messages"][1]["content"])
        assert second_review["checkSummary"]["codes"] == second.failure_codes
        second_repair = json.loads(requests[7]["messages"][1]["content"])
        assert second_repair["implementationPaths"] == [repaired_file["path"], helper["path"]]
        implementation_read = json.loads(requests[7]["followups"][1]["messages"][-1]["content"])
        assert implementation_read["content"] == "".join(repaired_file["content"].splitlines(keepends=True)[:2])
    records = list(map(json.loads, checks_path.read_text().splitlines()))
    assert [record["attempt"] for record in records] == list(range(1, expected_checks + 1))
    assert [record["id"] for record in records] == [check.id for check in result.checks]


def test_run_reviews_contradictory_contract_then_updates_tests(
    mocked_groq, contract_payload, tester_payload, coder_payload, coder_repair_payload,
    planner_repair_payload, tester_repair_payload,
):
    requests, _, _ = mocked_groq
    contract_payload["criteria"][0]["example"]["expected"] = []
    old_file = tester_payload["files"][0]
    old_file["content"] = old_file["content"].replace("}]), ['a']);", "}]), []);")
    coder_repair_payload.update(files=[], blockedCriteria=[])
    progress_roles = []

    result = asyncio.run(run(PROMPT, on_progress=lambda role, message: progress_roles.append(role)))

    assert [role for role in progress_roles if role] == ["planner", "tester", "coder", "planner", "coder", "tester"]
    first, second = result.checks
    assert "not ok 1 - [C1]" in first.log
    assert (first.outcome, second.outcome, result.status) == ("failed", "passed", "completed")
    paths = [old_file["path"]]
    review, repair, retest = (json.loads(request["messages"][1]["content"]) for request in requests[3:])
    assert review == {
        "userPrompt": PROMPT,
        "previousContract": contract_payload,
        "testPaths": paths,
        "checkSummary": repair["checkSummary"],
    }
    assert repair["checkSummary"]["codes"] == first.failure_codes
    review_read = json.loads(requests[3]["followups"][0]["messages"][-1]["content"])
    assert "]), []);" in review_read["content"]
    assert repair["contract"] == planner_repair_payload
    assert repair["testPaths"] == paths
    assert retest == {"contract": planner_repair_payload, "testPaths": paths,
                      "implementationPaths": [coder_payload["files"][0]["path"]],
                      "checkSummary": repair["checkSummary"]}
    assert result.contract.model_dump(by_alias=True) == planner_repair_payload
    assert result.tests.model_dump() == tester_repair_payload
    assert result.implementation.model_dump(by_alias=True) == coder_payload


def test_run_rejects_requirement_without_criterion(mocked_groq, contract_payload):
    requests, _, _ = mocked_groq
    contract_payload["criteria"].pop()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(PROMPT))
    error = json.loads(requests[1]["messages"][1]["content"])["generationError"]
    assert "invalid contract" in error["message"]


@pytest.mark.parametrize("file_path", [None, "../playlist.mjs", "tests/playlist.test.mjs"])
def test_run_validates_public_file_path_before_tester(mocked_groq, contract_payload, file_path):
    requests, _, checks_path = mocked_groq
    interface = contract_payload["interfaces"][0]
    if file_path is None:
        del interface["filePath"]
    else:
        interface["filePath"] = file_path

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(PROMPT))

    assert len(requests) == 3
    assert "interfaces.0.filePath" in json.loads(requests[1]["messages"][1]["content"])["generationError"]["message"]
    assert not checks_path.exists()


def test_run_rejects_requirement_source_that_is_not_in_prompt(mocked_groq, contract_payload):
    requests, _, _ = mocked_groq
    contract_payload["requirements"][1]["source"] = "Export the playlist"
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(PROMPT))
    error = json.loads(requests[1]["messages"][1]["content"])["generationError"]
    assert "quote the original prompt" in error["message"]


def test_run_sends_coverage_error_to_planner_and_restarts(
    mocked_groq, contract_payload, tester_payload, restart_deliveries,
):
    requests, _, checks_path = mocked_groq
    restart_deliveries.update(tester=deepcopy(tester_payload), repair_on_restart=2, cancel_on_restart=3)
    file = tester_payload["files"][0]
    file["content"] = file["content"].split("test('[C2]", 1)[0]

    result = asyncio.run(run(PROMPT))

    assert result.status == "completed"
    assert len(requests) == 7
    restart = json.loads(requests[2]["messages"][1]["content"])
    error = "Tester did not deliver tests for: C2."
    assert restart == {
        "userPrompt": PROMPT,
        "previousContract": contract_payload,
        "generationError": {"stage": "tester", "message": error},
    }
    assert json.loads(requests[3]["messages"][1]["content"])["previousDeliveryError"] == error
    assert json.loads(requests[4]["messages"][1]["content"]) == restart
    assert json.loads(requests[5]["messages"][1]["content"])["previousDeliveryError"] == error
    assert "previousDeliveryError" not in json.loads(requests[6]["messages"][1]["content"])
    assert len(checks_path.read_text().splitlines()) == 1


@pytest.mark.parametrize("model_version", [None, 2])
def test_run_accepts_planner_restart_without_using_a_version(
    mocked_groq, contract_payload, tester_payload, restart_deliveries, model_version,
):
    requests, _, _ = mocked_groq
    revised = deepcopy(contract_payload)
    if model_version is not None:
        revised["version"] = model_version
    restart_deliveries.update(planner=revised, tester=deepcopy(tester_payload))
    tester_payload["files"][0]["content"] = tester_payload["files"][0]["content"].split("test('[C2]", 1)[0]

    result = asyncio.run(run(PROMPT))

    assert result.status == "completed"
    assert result.contract.model_dump(by_alias=True) == contract_payload
    assert len(requests) == 5
    assert json.loads(requests[3]["messages"][1]["content"])["contract"] == contract_payload


def test_run_rejects_delivery_without_export_test(mocked_groq, tester_payload):
    requests, _, _ = mocked_groq
    file = tester_payload["files"][0]
    file["content"] = file["content"].split("test('[C2]", 1)[0]

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(PROMPT))
    error = json.loads(requests[2]["messages"][1]["content"])["generationError"]
    assert "Tester did not deliver tests for: C2" in error["message"]


def test_tester_reports_test_authoring_failure_separately(mocked_groq, tester_payload):
    requests, _, checks_path = mocked_groq
    tester_payload.clear()
    tester_payload.update(criterionId="C1", testingBlocker="The requirement needs two browser tabs.")

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(PROMPT))
    error = json.loads(requests[2]["messages"][1]["content"])["generationError"]
    assert "could not write an executable test for C1" in error["message"]

    assert len(requests) == 5
    assert not checks_path.exists()


@pytest.mark.parametrize("misrouted_source", [
    "import { test } from '@playwright/test';\n",
    "",
])
def test_run_returns_runner_mismatch_to_tester_before_coder(
    mocked_groq, monkeypatch, tester_payload, restart_deliveries, misrouted_source,
):
    requests, _, _ = mocked_groq
    check = AsyncMock(return_value=CheckResult(outcome="passed"))
    monkeypatch.setattr("ai_coder.orchestration.check", check)
    restart_deliveries["tester"] = deepcopy(tester_payload)
    tester_payload["files"].append({
        "path": "tests/export.test.mjs",
        "content": misrouted_source + "test('[C2] exports the playlist from the page', async ({ page }) => { await page.goto('/'); });",
    })

    result = asyncio.run(run(PROMPT))

    assert result.status == "completed"
    assert len(requests) == 5
    error = json.loads(requests[2]["messages"][1]["content"])["generationError"]
    assert error["stage"] == "tester"
    assert "tests/export.test.mjs" in error["message"]
    assert ".browser.test.mjs" in error["message"]
    assert json.loads(requests[3]["messages"][1]["content"])["previousDeliveryError"] == error["message"]
    check.assert_awaited_once()


def test_run_returns_html_criterion_missing_browser_coverage_to_tester(
    mocked_groq, contract_payload, tester_payload,
):
    requests, _, checks_path = mocked_groq
    contract_payload["interfaces"][1]["filePath"] = "index.html"

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(PROMPT))

    error = json.loads(requests[2]["messages"][1]["content"])["generationError"]
    assert error["stage"] == "tester"
    assert "C2 (tests/playlist.test.mjs)" in error["message"]
    assert "so Playwright runs them" in error["message"]
    assert json.loads(requests[3]["messages"][1]["content"])["previousDeliveryError"] == error["message"]
    assert not any("You are the Coder." in request["messages"][0]["content"] for request in requests)
    assert not checks_path.exists()


@pytest.mark.parametrize("has_html_interface", [True, False])
def test_run_returns_missing_root_entrypoint_to_coder_before_check(
    mocked_groq, monkeypatch, contract_payload, tester_payload, coder_payload,
    restart_deliveries, has_html_interface,
):
    requests, _, _ = mocked_groq
    if has_html_interface:
        contract_payload["interfaces"][1]["filePath"] = "index.html"
    node_test = tester_payload["files"][0]
    node_test["content"] = node_test["content"].split("test('[C2]", 1)[0]
    tester_payload["files"].append({
        "path": "tests/export.browser.test.mjs",
        "content": "test('[C2] exports from the page', async ({ page }) => { await page.locator('#export').click(); });",
    })
    coder_payload["files"].append({"path": "public/index.html", "content": "<!doctype html>"})
    restarted_coder = deepcopy(coder_payload)
    restarted_coder["files"].append({"path": "index.html", "content": "<!doctype html>"})
    restart_deliveries["coder"] = restarted_coder
    check = AsyncMock(return_value=CheckResult(outcome="passed"))
    monkeypatch.setattr("ai_coder.orchestration.check", check)

    result = asyncio.run(run(PROMPT))

    assert result.status == "completed"
    assert len(requests) == 6
    error = json.loads(requests[3]["messages"][1]["content"])["generationError"]
    assert error["stage"] == "coder"
    assert "project-root index.html" in error["message"]
    assert "previousDeliveryError" not in json.loads(requests[4]["messages"][1]["content"])
    assert json.loads(requests[5]["messages"][1]["content"])["previousDeliveryError"] == error["message"]
    check.assert_awaited_once()
    assert any(file.path == "index.html" for file in check.await_args.args[1])


@pytest.mark.skipif(not os.getenv("AI_CODER_TEST_BROWSER"), reason="Requires local Chromium or Chrome and loopback access.")
@pytest.mark.parametrize("browser_only", [False, True])
def test_run_checks_browser_files_and_repairs_failure(
    mocked_groq, tester_payload, tester_repair_payload, coder_payload, coder_repair_payload, browser_only,
):
    requests, _, checks_path = mocked_groq
    browser_path = "tests/playlist.browser.test.mjs"
    export_test = """test('[C2] exports the selected playlist', async ({ page }) => {
  await page.locator('#generate').click();
  const download = await page.downloadJSON('#export');
  assertEqual(download, { filename: 'playlist.json', value: ['a'] });
});
"""
    browser_file = {"path": browser_path, "content": export_test}
    if browser_only:
        browser_file["content"] += """test('[C1] shows the full list of genres after reload', async ({ page }) => {
  assertEqual(typeof process, 'undefined');
  await page.reload();
  const genres = await page.locator('#genre-select option').evaluateAll(options => options.map(option => option.value));
  assertEqual(genres, ['jazz', 'soul']);
});
"""
    for suite in (tester_payload, tester_repair_payload):
        if browser_only:
            suite["files"] = []
        else:
            file = suite["files"][0]
            file["content"] = file["content"].split("test('[C2]", 1)[0]
        suite["files"].append(browser_file)
    page = """<!doctype html>
<select id="genre-select"><option value="jazz">Jazz</option><option value="soul">Soul</option></select>
<button id="generate">Generate</button>
<button id="export" disabled>Export</button>
<script>
document.querySelector('#generate').onclick = () => {
  document.querySelector('#export').disabled = false;
};
document.querySelector('#export').onclick = () => {
  const file = document.createElement('a');
  file.href = URL.createObjectURL(new Blob(['["a"]'], {type: 'application/json'}));
  file.download = 'playlist.json';
  file.click();
};
</script>"""
    if browser_only:
        broken_page = page.replace("</select>", '<option value="rock">Rock</option></select>')
        failed_criterion, reason = "C1", 'received ["jazz","soul","rock"]'
    else:
        broken_page = page.replace('["a"]', '["wrong"]')
        failed_criterion, reason = "C2", 'received {"filename":"playlist.json","value":["wrong"]}'
    coder_payload["files"].append({"path": "index.html", "content": broken_page})
    coder_repair_payload.update(files=[{"path": "index.html", "content": page}], blockedCriteria=[])

    result = asyncio.run(run(PROMPT))

    first, second = result.checks
    assert result.status == "completed"
    assert (first.outcome, first.passed, first.failed) == ("failed", 1, 1)
    assert (second.outcome, second.passed, second.failed) == ("passed", 2, 0)
    failure = next(test for test in first.browser_checks if test.outcome == "failed")
    assert failure.criterion_id == failed_criterion
    assert reason in failure.reason
    summary = json.loads(requests[3]["messages"][1]["content"])["checkSummary"]
    assert summary["browserFailures"] == [failure.model_dump(by_alias=True)]
    assert browser_path in json.loads(requests[2]["messages"][1]["content"])["testPaths"]
    assert browser_path in json.loads(requests[3]["messages"][1]["content"])["testPaths"]
    assert result.tests.files[-1].path == browser_path
    assert "browserChecks" in checks_path.read_text()


def test_run_rejects_empty_test_files(mocked_groq, tester_payload):
    requests, _, checks_path = mocked_groq
    tester_payload["files"] = []

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(PROMPT))
    error = json.loads(requests[2]["messages"][1]["content"])["generationError"]
    assert "Tester returned an invalid test delivery" in error["message"]

    assert len(requests) == 5
    assert not checks_path.exists()


def test_run_replans_on_unresolved_playlist_criterion(mocked_groq, monkeypatch, contract_payload, tester_payload):
    requests, _, checks_path = mocked_groq
    check = AsyncMock()
    monkeypatch.setattr("ai_coder.orchestration.check", check)

    criterion = contract_payload["criteria"][0]
    criterion["rule"] = "Produce exactly 10 songs with an adjacent tempo gap of at most 20 BPM."
    normal_catalog = [{"id": str(i), "bpm": 90 + i * 2} for i in range(10)]
    criterion["example"] = {
        "input": {"catalog": normal_catalog},
        "expected": [song["id"] for song in normal_catalog],
    }
    constrained_catalog = normal_catalog[:7] + [
        {"id": str(i), "bpm": bpm} for i, bpm in enumerate((140, 160, 180), start=7)
    ]
    tester_payload.clear()
    tester_payload.update({
        "criterionId": "C1",
        "input": json.dumps({"catalog": constrained_catalog}),
        "decisionNeeded": "When only seven songs fit, return seven, report failure, or relax the 20 BPM limit?",
    })

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(PROMPT))

    message = json.loads(requests[2]["messages"][1]["content"])["generationError"]["message"]
    assert all(value in message for value in tester_payload.values())
    assert len(requests) == 5
    check.assert_not_awaited()
    assert not checks_path.exists()


def test_run_rejects_coder_delivery_that_replaces_a_test(mocked_groq, coder_payload):
    coder_payload["files"][0]["path"] = "tests/playlist.test.mjs"

    requests, _, checks_path = mocked_groq
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run(PROMPT))
    assert len(requests) == 7
    error = "Coder did not deliver any implementation files or blocked criteria."
    assert json.loads(requests[3]["messages"][1]["content"])["generationError"] == {
        "stage": "coder", "message": error,
    }
    assert json.loads(requests[5]["messages"][1]["content"])["previousDeliveryError"] == error
    rejected = json.loads(requests[5]["followups"][-1]["messages"][-1]["content"])
    assert "error" in rejected
    assert not checks_path.exists()


def test_run_file_tools_reject_unauthorized_actions(mocked_groq, extra_tool_actions, coder_payload, coder_repair_payload):
    requests, _, _ = mocked_groq
    coder_repair_payload.update(deepcopy(coder_payload))
    coder_payload["files"][0]["content"] = coder_payload["files"][0]["content"].replace("=== 'jazz'", "=== 'pop'")
    extra_tool_actions.update({
        "tester": [
            ("write_file", {"path": "src/playlist.js", "content": "forbidden"}),
            ("read_file", {"path": "tests/playlist.test.mjs"}),
        ],
        "coder": [
            ("read_file", {"path": "../outside.js"}),
            ("write_file", {"path": "../outside.js", "content": "forbidden"}),
        ],
        "planner": [("write_file", {"path": "tests/playlist.test.mjs", "content": "forbidden"})],
    })

    result = asyncio.run(run(PROMPT))

    assert result.status == "completed"
    for stage, denied_count in [(1, 2), (2, 2), (3, 1)]:
        for call in requests[stage]["followups"][:denied_count]:
            assert "error" in json.loads(call["messages"][-1]["content"])
    assert [file.path for file in result.tests.files] == ["tests/playlist.test.mjs"]
    assert [file.path for file in result.implementation.files] == ["src/jazzPlaylist.mjs"]


def test_canvas_http_starts_workflow_and_serves_generated_files(mocked_groq, tmp_path):
    requests, records_path, checks_path = mocked_groq
    app = create_app(Settings(
        groq_api_key="test-key", workspaces_root=tmp_path / "workspaces",
        llm_record_path=records_path, check_record_path=checks_path,
    ))

    async def exercise():
        async with app.router.lifespan_context(app), HttpClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1",
        ) as client:
            config = (await client.get("/api/chat/config?provider=gemini")).json()
            assert config["supportedProviders"] == ["groq"] and config["configured"]
            assert "test-key" not in json.dumps(config)
            created = await client.post("/api/workspaces", json={"name": "Playlist"})
            assert created.status_code == 201
            workspace = created.json()
            base = f"/api/workspaces/{workspace['id']}"
            assert (await client.get("/api/workspaces")).json() == [workspace]
            submission = await client.post("/api/chat", json={
                "workspaceId": workspace["id"], "provider": "groq",
                "messages": [{"role": "user", "content": PROMPT}],
            })
            assert submission.status_code == 200 and submission.json()["status"] == "running"
            run_id = submission.json()["runId"]
            route = f"{base}/runs/{run_id}"
            await asyncio.gather(*app.state.generation.active.values())

            record = (await client.get(route)).json()
            assert record["status"] == "completed" and record["checks"]["tests"] == "passed"
            assert record["usage"] == {"apiCalls": 6, "inputTokens": 60, "outputTokens": 120, "totalTokens": 180}
            assert requests[0]["messages"][-1]["content"] == PROMPT
            assert len((await client.get(f"{route}/tasks")).json()) == 3
            events = (await client.get(f"{route}/events")).json()
            assert any("Waiting 60s" in row["message"] for row in events["events"])
            assert (await client.get(f"{route}/events", params={"after": events["nextCursor"]})).json()["events"] == []
            assert (await client.get(f"{base}/preview")).json() == {"url": None}
            names = [item["path"] for item in (await client.get(f"{base}/files")).json()]
            assert names == ["src/jazzPlaylist.mjs", "tests/playlist.test.mjs"]
            source = (await client.get(f"{base}/file", params={"path": names[0]})).json()["content"]
            assert "export function createJazzPlaylist" in source
            assert (await client.get(f"{base}/file", params={"path": "../run.json"})).status_code == 400
            bundle = await client.get(f"{route}/download")
            assert bundle.status_code == 200
            with ZipFile(BytesIO(bundle.content)) as archive:
                assert archive.namelist() == names
            records = (await client.get("/api/llm/records")).json()
            assert len(records) == 6 and {row["requestId"] for row in records} == {run_id}

    asyncio.run(exercise())


def test_canvas_rejects_duplicate_run_and_stops_active_run(monkeypatch, tmp_path):
    app = create_app(Settings(groq_api_key="test-key", workspaces_root=tmp_path / "workspaces"))

    async def exercise():
        started = asyncio.Event()

        async def pause(*args, **kwargs):
            started.set()
            await asyncio.Future()

        monkeypatch.setattr("ai_coder.api.runs.run", pause)
        async with app.router.lifespan_context(app), HttpClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1",
        ) as client:
            workspace = (await client.post("/api/workspaces", json={"name": "Playlist"})).json()
            body = {"workspaceId": workspace["id"], "messages": [{"role": "user", "content": PROMPT}]}
            run_id = (await client.post("/api/chat", json=body)).json()["runId"]
            await asyncio.wait_for(started.wait(), timeout=2)
            response = await client.post("/api/chat", json=body)
            assert response.status_code == 409 and response.json()["error"]["code"] == "RUN_ACTIVE"
            base = f"/api/workspaces/{workspace['id']}/runs/{run_id}"
            assert (await client.post(f"{base}/stop", json={})).json()["status"] == "stopped"
            assert (await client.get(base)).json()["status"] == "stopped"

    asyncio.run(exercise())
