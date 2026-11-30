"""Local HTTP application for the existing Agent Canvas frontend."""

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request

from ai_coder.api.chat import router as chat_router
from ai_coder.api.errors import error_response, install_error_handlers, not_found
from ai_coder.api.middleware import install_middleware
from ai_coder.api.records import router as records_router
from ai_coder.api.routes import router as workspace_router
from ai_coder.api.runs import GenerationRuns
from ai_coder.config import Settings, load_settings
from ai_coder.storage.repository import FileStorage
from ai_coder.workspaces.preview import WorkspacePreviews


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    storage = FileStorage(settings.workspaces_root)
    generation = GenerationRuns(storage, settings)
    previews = WorkspacePreviews(settings.cors_origins)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        generation.recover()
        try:
            yield
        finally:
            await generation.close()
            previews.close()

    app = FastAPI(title="AI Coder", lifespan=lifespan)
    app.state.storage = storage
    app.state.generation = generation
    app.state.previews = previews
    install_error_handlers(app)
    install_middleware(app, settings.cors_origins)

    @app.exception_handler(FileNotFoundError)
    async def missing_resource(_: Request, __: FileNotFoundError):
        error = not_found()
        return error_response(error.status, error.code, error.message)

    @app.get("/api/health")
    async def health():
        return {"status": "ok"}

    app.include_router(workspace_router)
    app.include_router(chat_router)
    app.include_router(records_router)
    return app
