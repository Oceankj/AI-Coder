"""Deterministic CSS validation with the workflow-owned Stylelint package."""

import json
from datetime import datetime, timezone
from tempfile import TemporaryFile

from ai_coder.models import format_timestamp
from ai_coder.workspaces.checks import _run_command

STYLELINT_COMMAND = "Stylelint CSS check"
STYLELINT_VERSION = "17.16.0"
STYLELINT_SCRIPT = """
import { readFileSync } from 'node:fs';
import stylelint from 'stylelint';
const files = JSON.parse(process.argv[1]);
try {
  const input = process.argv[2] === 'candidate'
    ? { code: readFileSync(0, 'utf8'), codeFilename: files[0] }
    : { files };
  const result = await stylelint.lint({ ...input, config: { rules: {} } });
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


async def run_stylelint(storage, context, paths, *, candidate: str | None = None):
    """Check stored CSS or a candidate for one file before it becomes part of the project."""
    project = storage.project_dir(context).resolve()
    started_at = format_timestamp(datetime.now(timezone.utc))
    args = ["--input-type=module", "--eval", STYLELINT_SCRIPT, "--", json.dumps(sorted(set(paths)))]
    if candidate is None:
        code, timed_out, output = await _run_command(project, args, 30)
    else:
        with TemporaryFile() as source:
            source.write(candidate.encode("utf-8"))
            source.seek(0)
            code, timed_out, output = await _run_command(project, [*args, "candidate"], 30, stdin=source)
    if code not in (0, 1) or timed_out:
        code = None
        output = f"Stylelint could not run. {output[-1000:]}"
    return storage.append_check_execution(
        context, command=STYLELINT_COMMAND, exit_code=code, timed_out=timed_out,
        passed=int(code == 0), failed=int(code == 1), log=output,
        started_at=started_at,
    )
