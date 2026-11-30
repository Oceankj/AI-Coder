"""Workspace metadata, run state, and immutable generated project snapshots."""

import json
import re
from datetime import datetime, timezone
from os import walk
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from ai_coder.orchestration import RunResult
from ai_coder.workspaces.service import InvalidPathError, resolve_project_path, validate_relative_path

SAFE_ID = re.compile(r"^[A-Za-z0-9-]{1,64}$")
PRIVATE_SEGMENTS = {"node_modules"}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def write_json(path: Path, data: dict) -> None:
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def read_json(path: Path) -> dict:
    if path.is_symlink():
        raise FileNotFoundError(path.name)
    return json.loads(path.read_text(encoding="utf-8"))


def _directory(parent: Path, name: str) -> Path:
    if not SAFE_ID.fullmatch(name):
        raise FileNotFoundError(name)
    path = parent / name
    if path.resolve() != path:
        raise FileNotFoundError(name)
    return path


class FileStorage:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def create_workspace(self, name: str) -> dict:
        record = {"id": str(uuid4()), "name": name, "createdAt": now()}
        directory = self.root / record["id"]
        (directory / "runs").mkdir(parents=True)
        (directory / "project").mkdir()
        write_json(directory / "metadata.json", record)
        return record

    def workspace_dir(self, workspace_id: str) -> Path:
        directory = _directory(self.root, workspace_id)
        metadata = directory / "metadata.json"
        if metadata.is_symlink() or not metadata.is_file():
            raise FileNotFoundError(workspace_id)
        return directory

    def workspace(self, workspace_id: str) -> dict:
        return read_json(self.workspace_dir(workspace_id) / "metadata.json")

    def workspaces(self) -> list[dict]:
        result = []
        for path in self.root.iterdir():
            try:
                result.append(self.workspace(path.name))
            except FileNotFoundError:
                continue
        return sorted(result, key=lambda item: item["createdAt"])

    def run_dir(self, workspace_id: str, run_id: str) -> Path:
        return _directory(self.workspace_dir(workspace_id) / "runs", run_id)

    def save_run(self, record: dict) -> None:
        directory = self.run_dir(record["workspaceId"], record["id"])
        directory.mkdir(parents=True, exist_ok=True)
        write_json(directory / "run.json", record)

    def run(self, workspace_id: str, run_id: str) -> dict:
        return read_json(self.run_dir(workspace_id, run_id) / "run.json")

    def runs(self, workspace_id: str) -> list[dict]:
        directory = self.workspace_dir(workspace_id) / "runs"
        if directory.is_symlink() or not directory.is_dir():
            return []
        records = []
        for path in directory.iterdir():
            try:
                records.append(self.run(workspace_id, path.name))
            except FileNotFoundError:
                continue
        return sorted(records, key=lambda record: record["createdAt"], reverse=True)

    def save_result(self, workspace_id: str, run_id: str, result: RunResult) -> None:
        directory = self.run_dir(workspace_id, run_id)
        with TemporaryDirectory(dir=directory) as temporary:
            project = Path(temporary) / "project"
            project.mkdir()
            for artifact in [*result.implementation.files, *result.tests.files]:
                path = resolve_project_path(project, artifact.path)
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("x", encoding="utf-8") as stream:
                    stream.write(artifact.content)
            write_json(directory / "result.json", result.model_dump(mode="json", by_alias=True))
            project.rename(directory / "project")

    def project(self, workspace_id: str, run_id: str | None = None) -> Path:
        workspace = self.workspace_dir(workspace_id)
        runs = [self.run(workspace_id, run_id)] if run_id is not None else self.runs(workspace_id)
        for record in runs:
            path = self.run_dir(workspace_id, record["id"]) / "project"
            if path.is_dir() and not path.is_symlink() and record["status"] not in {"queued", "running"}:
                return path
        fallback = workspace / "project"
        if fallback.is_symlink():
            raise FileNotFoundError(fallback.name)
        return fallback


def project_file(project: Path, name: str) -> Path:
    validate_relative_path(name)
    if any(part.startswith(".") or part in PRIVATE_SEGMENTS for part in name.split("/")):
        raise FileNotFoundError(name)
    path = resolve_project_path(project, name)
    if path != project / name:
        raise InvalidPathError("A project file cannot be a symbolic link.")
    if not path.is_file():
        raise FileNotFoundError(name)
    return path


def project_files(project: Path) -> list[Path]:
    files = []
    for directory, children, names in walk(project):
        children[:] = [name for name in children if not name.startswith(".") and name not in PRIVATE_SEGMENTS]
        for name in names:
            path = Path(directory) / name
            if not name.startswith(".") and path.is_file() and not path.is_symlink():
                files.append(path)
    return sorted(files)
