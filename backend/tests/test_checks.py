import asyncio

from ai_coder.agents.tester import TestFile as DeliveredTestFile
from ai_coder.checks import check


def test_check_records_actual_assertion_failures(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "fixture-only")
    file = DeliveredTestFile(
        path="tests/playlist.test.mjs",
        content="""import test from 'node:test';
import assert from 'node:assert/strict';

test('[C1] compares the selected jazz songs', () => {
  assert.deepEqual([], ['jazz']);
});
test('[C2] compares the exported playlist', () => {
  assert.equal('[]', '["jazz"]');
});
test('does not inherit model credentials', () => {
  assert.equal(process.env.GROQ_API_KEY, undefined);
});
""",
    )

    result = asyncio.run(check([file], []))

    assert result.outcome == "failed"
    assert result.exit_code == 1
    assert (result.passed, result.failed) == (1, 2)
    assert result.failure_codes == ["ERR_ASSERTION"]
    assert "not ok 1 - [C1]" in result.log
    assert "not ok 2 - [C2]" in result.log


def test_check_records_a_timeout():
    file = DeliveredTestFile(path="tests/hang.test.mjs", content="while (true) {}\n")

    result = asyncio.run(check([file], [], timeout_seconds=0.5))

    assert result.outcome == "failed"
    assert result.timed_out
    assert result.exit_code is None
    assert "0.5-second timeout" in result.reason


def test_check_requires_a_passing_test():
    file = DeliveredTestFile(
        path="tests/skipped.test.mjs",
        content="import test from 'node:test';\ntest.skip('[C1] skipped', () => {});\n",
    )

    result = asyncio.run(check([file], []))

    assert result.exit_code == 0
    assert result.passed == 0
    assert result.outcome == "failed"
