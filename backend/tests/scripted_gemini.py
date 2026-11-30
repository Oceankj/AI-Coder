# Author: Ching Kao
# Student ID: 85768427
"""Deterministic Google responses shared by API and browser workflow tests."""

import json

from google.genai import types


def task_instructions(text):
    """Return workflow instructions from the first user message, if present."""
    try:
        task = json.loads(text or "")
    except (ValueError, TypeError):
        return ""
    return task.get("instructions", "") if isinstance(task, dict) else ""


def fixture_prompt(*, contents, config, **_):
    return task_instructions(contents[0].parts[0].text) or config.system_instruction


def planner_wire(plan):
    """Turn fixture workflow handoffs into the Planner's provider output."""
    features = []
    for feature in plan["features"]:
        feature = dict(feature)
        browser = feature.pop("browserChecks", None) or {}
        feature["checks"] = {
            "testFiles": feature.pop("testFiles"),
            "stylesheets": browser.get("stylesheets", []),
            "computedStyles": browser.get("computedStyles", []),
        }
        features.append(feature)
    return {**plan, "features": features}


def structured_gemini(provider):
    """Serialize scripted role outputs in the native Gemini response format."""
    def generate(**kwargs):
        response = provider(**kwargs)
        schema = kwargs["config"].response_json_schema or {}
        if not schema:
            return response
        content = response.candidates[0].content
        part = content.parts[0]
        if fixture_prompt(**kwargs).startswith("Planner.") and part.text:
            part.text = json.dumps(planner_wire(json.loads(part.text)))
        if "reply" in schema.get("properties", {}):
            if call := part.function_call:
                result = {"requests": [{"name": call.name, "arguments": call.args}]}
            else:
                try:
                    result = {"content": json.loads(part.text)}
                except (TypeError, ValueError):
                    return response
            content.parts = [types.Part(text=json.dumps({"reply": result}))]
        return response
    return generate


def planned_feature(title="Addition", criteria=None, *, tests=None, implementation=None):
    return {
        "title": title, "criteria": criteria or ["add(1,2) returns 3"],
        "testFiles": tests or ["add.test.js"], "implementationFiles": implementation or ["add.cjs"],
        "relatedFiles": [],
    }


class ScriptedGemini:
    def __init__(self, block=False, second_feature=False):
        self.block = block
        self.implementations = 0
        self.spec = {
            "spec": "Export add(a,b) from add.cjs using CommonJS.",
            "features": [planned_feature()],
        }

        self.revise_test = second_feature
        if second_feature:
            self.spec["features"].append(planned_feature("Adding zero", ["add(5,0) returns 5"], tests=["zero.test.js"]))

    def __call__(self, *, contents, config, model):
        prompt = fixture_prompt(contents=contents, config=config)
        last = contents[-1].parts[0]
        if "AI Coder Coordinator" in prompt:
            if last.function_response:
                part = types.Part(text=last.function_response.response["result"])
            elif last.text == "progress":
                part = self.tool("getRun", {})
            elif last.text == "Use integers":
                part = self.tool("resumeRun", {"clarification": last.text})
            else:
                part = self.tool("startRun", {"description": "Build an adder", "requirements": []})
        elif prompt.startswith("Coordinator report."):
            part = types.Part(text=json.loads(last.text)["summary"])
        elif prompt.startswith("Planner."):
            task = json.loads(last.text)
            features = self.spec["features"]
            if "feature" in task and len(features) > 1:
                features = [feature for feature in features if feature["title"] == task["feature"]["title"]]
            part = types.Part(text=json.dumps({**self.spec, "features": features}))
        elif prompt.startswith("Tester diagnosis"):
            task = json.loads(last.text)
            assert task["execution"]["id"] and task["execution"]["log"]
            if self.block:
                self.block = False
                decision, reason = "blocked", "Which numeric types are required?"
            elif self.revise_test:
                self.revise_test = False
                decision, reason = "test_invalid", "The test imports the wrong module."
            elif task["execution"]["outcome"] == "passed":
                decision, reason = (
                    "already_passing",
                    "The new zero case and earlier addition test both pass.",
                )
            elif "(Red)" in prompt:
                decision, reason = "expected_failure", "The required add module is missing."
            else:
                decision, reason = "implementation_defect", "Actual sum was 0 instead of 3."
            part = types.Part(text=json.dumps({"decision": decision, "reason": reason}))
        elif prompt.startswith("Tester author."):
            zero = json.loads(last.text)["target"]["path"] == "zero.test.js"
            source = "typo.cjs" if self.revise_test else "add.cjs"
            args, expected = ("5,0", 5) if zero else ("1,2", 3)
            part = types.Part(text=json.dumps({"content": (
                "const test = require('node:test');\nconst assert = require('node:assert/strict');\n"
                f"test('adds {args}', () => assert.equal(require('./{source}').add({args}), {expected}));\n"
            )}))
        elif prompt.startswith("Coder."):
            self.implementations += 1
            expression = "0" if self.implementations == 1 else "a + b"
            part = types.Part(text=json.dumps({"content": f"exports.add = (a, b) => {expression};\n"}))
        else:
            raise AssertionError(prompt[:100])
        if part.function_call and config.tools:
            assert part.function_call.name in [t.name for t in config.tools[0].function_declarations]
        return types.GenerateContentResponse(
            candidates=[types.Candidate(content=types.Content(role="model", parts=[part]))]
        )

    @staticmethod
    def tool(name, args):
        return types.Part(function_call=types.FunctionCall(name=name, args=args))
