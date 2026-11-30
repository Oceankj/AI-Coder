"""Browser access rules for the local Canvas API."""

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ai_coder.api.errors import error_response


def install_middleware(app: FastAPI, origins: tuple[str, ...]) -> None:
    @app.middleware("http")
    async def local_access(request: Request, call_next):
        origin = request.headers.get("origin")
        if origin is not None and origin not in origins and request.method not in {"GET", "HEAD", "OPTIONS"}:
            return error_response(403, "ORIGIN_FORBIDDEN", "This browser origin cannot modify the local backend.")
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    app.add_middleware(CORSMiddleware, allow_origins=list(origins), allow_methods=["GET", "POST"], allow_headers=["Content-Type"])
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
