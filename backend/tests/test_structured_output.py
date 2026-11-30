"""Check that agent contracts reject the same shapes at the wire and local boundaries."""

import json

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from ai_coder.agents.planner import Plan, _validate_plan
from ai_coder.agents.runtime import AgentExecutionError
from ai_coder.agents.tester import GreenAssessment, RedAssessment
from ai_coder.agents.tools import FileContent
from ai_coder.llm.structured_output import InvalidToolReply, NativeStructuredRequest, parse_tool_reply, tool_reply_schema


@pytest.mark.parametrize(("test_files", "browser_checks", "valid"), [
    (["app.test.js"], None, True),
    (["app.test.js"], {"stylesheets": None, "computedStyles": None}, False),
    ([], None, False),
    ([], {"stylesheets": ["styles.css"], "computedStyles": None}, True),
    ([], {"stylesheets": ["app.js"], "computedStyles": None}, False),
    (["app.test.cjs"], None, False),
])
def test_plan_provider_schema_matches_check_requirements(test_files, browser_checks, valid):
    request = NativeStructuredRequest(Plan.model_json_schema(), None)
    plan = {"spec": "Show the output.", "browserApp": True, "features": [{
        "title": "Output", "criteria": ["Output is visible."], "testFiles": test_files,
        "implementationFiles": ["app.js"], "relatedFiles": None,
        "publicInterface": None, "browserChecks": browser_checks,
    }]}
    assert Draft202012Validator(request.schema).is_valid(plan) is valid
    if valid:
        Plan.model_validate_json(request.output(json.dumps(plan))["message"]["content"])


def test_planner_rejects_duplicate_paths_locally():
    plan = Plan.model_validate({"spec": "Add.", "features": [{
        "title": "Add", "criteria": ["Adds two numbers."],
        "testFiles": ["app.test.js", "app.test.js"], "implementationFiles": ["app.js"],
    }]})
    with pytest.raises(AgentExecutionError, match="testFiles must be unique"):
        _validate_plan(plan, limit=1, pending_count=None, existing_files=[])


@pytest.mark.parametrize("field", ["requests", "tool_calls"])
def test_structured_reply_requires_one_nonempty_choice(field):
    tools = [{"name": "readFile", "parameters": {
        "type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"],
    }}]
    model = FileContent.model_json_schema()
    validator = Draft202012Validator(tool_reply_schema(tools, model, requests_field=field))
    content = {"content": "export {};"}
    calls = [{"name": "readFile", "arguments": {"path": "app.js"}}]
    for body in ({"content": content}, {field: calls}):
        assert validator.is_valid({"reply": body})
        parse_tool_reply(json.dumps({"reply": body}), tools, response_schema=model, requests_field=field)
    for body in ({}, {field: []}, {"content": content, field: calls}):
        assert not validator.is_valid({"reply": body})
        with pytest.raises(InvalidToolReply):
            parse_tool_reply(json.dumps({"reply": body}), tools, response_schema=model, requests_field=field)


@pytest.mark.parametrize(("model", "payload"), [
    (FileContent, {"content": " \n"}),
    (RedAssessment, {"decision": "implementation_defect", "reason": "Failed."}),
    (GreenAssessment, {"decision": "expected_failure", "reason": "Failed."}),
    (RedAssessment, {"decision": "expected_failure", "reason": " \n"}),
])
def test_invalid_file_content_and_diagnoses_fail_wire_and_local_validation(model, payload):
    schema = NativeStructuredRequest(model.model_json_schema(), None).schema
    assert not Draft202012Validator(schema).is_valid(payload)
    with pytest.raises(ValidationError):
        model.model_validate(payload)
