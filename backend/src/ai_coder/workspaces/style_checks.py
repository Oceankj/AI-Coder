"""Deterministic CSS validation with the workflow-owned Stylelint package."""

import json
from datetime import datetime, timezone

from ai_coder.models import format_timestamp
from ai_coder.workspaces.checks import _run_command

STYLELINT_COMMAND = "Stylelint CSS check"
STYLELINT_VERSION = "17.16.0"
STYLELINT_SCRIPT = """
import stylelint from 'stylelint';
const files = JSON.parse(process.argv[1]);
try {
  const result = await stylelint.lint({ files, config: { rules: {} } });
  const issues = result.results.flatMap(file =>
    file.warnings.map(warning => `${file.source}:${warning.line}:${warning.column} ${warning.text}`));
  console.log(issues.join('\\n') || (result.errored ? 'Stylelint rejected the CSS.' : 'CSS passed Stylelint.'));
  process.exitCode = result.errored ? 1 : 0;
} catch (error) {
  if (error.name === 'NoFilesFoundError') {
    console.log(`CSS file missing: ${files.join(', ')}`);
    process.exitCode = 1;
  } else {
    console.log(`Stylelint could not run (${error.name}).`);
    process.exitCode = 2;
  }
}
"""


async def run_stylelint(storage, context, paths):
    """Check project CSS without allowing a model to invent expected style values."""
    project = storage.project_dir(context).resolve()
    started_at = format_timestamp(datetime.now(timezone.utc))
    code, timed_out, output = await _run_command(
        project, ["--input-type=module", "--eval", STYLELINT_SCRIPT, "--", json.dumps(sorted(set(paths)))], 30,
    )
    if code not in (0, 1) or timed_out:
        code = None
        output = f"Stylelint could not run. {output[-1000:]}"
    return storage.append_check_execution(
        context, command=STYLELINT_COMMAND, exit_code=code, timed_out=timed_out,
        passed=int(code == 0), failed=int(code == 1), log=output,
        started_at=started_at,
    )
