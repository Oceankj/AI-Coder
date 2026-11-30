"""Canvas workspace, run, and artifact routes."""

from io import BytesIO
from mimetypes import guess_type
from pathlib import Path
from typing import Annotated
from zipfile import ZIP_DEFLATED, ZipFile

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, StringConstraints

from ai_coder.api.errors import ApiError
from ai_coder.api.runs import USAGE_KEYS
from ai_coder.storage.repository import project_file, project_files, read_json
from ai_coder.workspaces.service import InvalidPathError

router = APIRouter(prefix="/api/workspaces")
RUN_SUMMARY = ("id", "workspaceId", "status", "createdAt")
RUN_DETAIL = (*RUN_SUMMARY, "activeRole", "progress", "coordinatorReport", "error", "checks", "usage")
MAX_TEXT_BYTES = 2 * 1024 * 1024


class WorkspaceInput(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


def run_detail(request: Request, record: dict) -> dict:
    detail = {key: record[key] for key in RUN_DETAIL if key in record}
    if "usage" not in detail:
        path = request.app.state.storage.run_dir(record["workspaceId"], record["id"]) / "usage.json"
        try:
            detail["usage"] = read_json(path)
        except FileNotFoundError:
            detail["usage"] = dict.fromkeys(USAGE_KEYS, 0)
    return detail


def artifact(project: Path, path: Path) -> dict:
    name = path.relative_to(project).as_posix()
    return {"path": name, "size": path.stat().st_size, "mediaType": guess_type(name)[0] or "text/plain"}


@router.get("")
async def workspaces(request: Request):
    return [{"id": item["id"], "name": item["name"]} for item in request.app.state.storage.workspaces()]


@router.post("", status_code=201)
async def create_workspace(body: WorkspaceInput, request: Request):
    item = request.app.state.storage.create_workspace(body.name)
    return {"id": item["id"], "name": item["name"]}


@router.get("/{workspace_id}")
async def workspace(workspace_id: str, request: Request):
    storage = request.app.state.storage
    return {**storage.workspace(workspace_id), "rootPath": str(storage.project(workspace_id))}


@router.get("/{workspace_id}/runs")
async def runs(workspace_id: str, request: Request):
    return [{key: item[key] for key in RUN_SUMMARY} for item in request.app.state.storage.runs(workspace_id)]


@router.get("/{workspace_id}/runs/{run_id}")
async def get_run(workspace_id: str, run_id: str, request: Request):
    return run_detail(request, request.app.state.storage.run(workspace_id, run_id))


@router.post("/{workspace_id}/runs/{run_id}/stop")
async def stop_run(workspace_id: str, run_id: str, request: Request):
    return run_detail(request, await request.app.state.generation.stop(workspace_id, run_id))


@router.get("/{workspace_id}/runs/{run_id}/tasks")
async def tasks(workspace_id: str, run_id: str, request: Request):
    return request.app.state.storage.run(workspace_id, run_id).get("tasks", [])


@router.get("/{workspace_id}/runs/{run_id}/events")
async def events(workspace_id: str, run_id: str, request: Request, after: str = "0"):
    if after and (len(after) > 16 or not after.isascii() or not after.isdecimal() or int(after) > 2**53 - 1):
        raise ApiError(400, "INVALID_CURSOR", "The event cursor must be a nonnegative safe integer.")
    cursor = int(after or 0)
    rows = [row for row in request.app.state.storage.run(workspace_id, run_id).get("events", []) if row["id"] > cursor]
    return {"events": rows, "nextCursor": rows[-1]["id"] if rows else cursor}


@router.get("/{workspace_id}/files")
async def files(workspace_id: str, request: Request):
    project = request.app.state.storage.project(workspace_id)
    return [artifact(project, path) for path in project_files(project)]


@router.get("/{workspace_id}/file")
async def read_file(workspace_id: str, path: str, request: Request):
    project = request.app.state.storage.project(workspace_id)
    try:
        source = project_file(project, path)
    except InvalidPathError as error:
        raise ApiError(400, "INVALID_PATH", str(error)) from None
    with source.open("rb") as stream:
        body = stream.read(MAX_TEXT_BYTES + 1)
    if len(body) > MAX_TEXT_BYTES:
        raise ApiError(413, "FILE_TOO_LARGE", "File preview is limited to 2 MiB.")
    try:
        content = body.decode("utf-8")
    except UnicodeDecodeError:
        raise ApiError(415, "UNSUPPORTED_FILE", "File preview requires UTF-8 text.") from None
    return {**artifact(project, source), "content": content, "encoding": "utf-8"}


@router.get("/{workspace_id}/preview")
def preview(workspace_id: str, request: Request):
    project = request.app.state.storage.project(workspace_id)
    return {"url": request.app.state.previews.url_for(project.parent)}


@router.get("/{workspace_id}/runs/{run_id}/download")
def download(workspace_id: str, run_id: str, request: Request):
    storage = request.app.state.storage
    if storage.run(workspace_id, run_id)["status"] != "completed":
        raise ApiError(409, "NOT_READY", "The run must be completed before downloading its output.")
    project = storage.project(workspace_id, run_id)
    buffer = BytesIO()
    with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as archive:
        for path in project_files(project):
            archive.write(path, path.relative_to(project).as_posix())
    return Response(buffer.getvalue(), media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="{run_id}.zip"',
    })
