"""Same-origin UI for Spotify MCP. OAuth credentials live in the backend process."""

import asyncio
import base64
import hashlib
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from time import monotonic
from typing import Literal
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import APIRouter, Form, Path, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from mcp.server.fastmcp.exceptions import ToolError

from ai_coder.api.errors import ApiError
from ai_coder.api.spotify_page import spotify_page
from ai_coder.mcp.spotify import (
    CREATE_PLAYLIST, LIST_PLAYLISTS, LIST_PLAYLIST_TRACKS, SEARCH_TRACKS,
    MAX_PAGE_LIMIT, MAX_PAGE_OFFSET, SPOTIFY_ID_PATTERN,
    PlaylistName, SearchQuery, Spotify, SpotifyError, TrackURI, TrackURIs,
    create_spotify_mcp_server,
)


PREFIX = "/spotify"
COOKIE = "ai_coder_spotify_session"
ACCOUNTS = "https://accounts.spotify.com"
PRIVATE_PLAYLIST_SCOPE = "playlist-modify-private"
PLAYLIST_READ_SCOPE = "playlist-read-private"
SPOTIFY_SCOPES = (PRIVATE_PLAYLIST_SCOPE, PLAYLIST_READ_SCOPE, "playlist-read-collaborative")
PENDING_SECONDS = 600
SESSION_SECONDS = 12 * 60 * 60


@dataclass
class SpotifySession:
    state: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    verifier: str = field(default_factory=lambda: secrets.token_urlsafe(64), repr=False)
    expires: float = field(default_factory=lambda: monotonic() + PENDING_SECONDS)
    token: str = field(default="", repr=False)
    refresh_token: str = field(default="", repr=False)
    token_expires: float = 0
    scopes: frozenset[str] = field(default_factory=frozenset)
    query: str = ""
    tracks: list[dict] = field(default_factory=list)
    draft: dict[str, dict] = field(default_factory=dict)
    draft_revision: int = 0
    name: str = ""
    result: dict | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    preview_tracks: dict[str, dict] = field(default_factory=dict)
    preview_draft: tuple[str, float, str, list[dict]] | None = None


def create_spotify_router(client_id: str, redirect_uri: str, *,
                          allows_preview: Callable[[str], bool] | None = None, transport=None) -> APIRouter:
    """Compose the local Spotify page and user-scoped actions."""
    callback = urlsplit(redirect_uri)
    if client_id and (
        callback.path != f"{PREFIX}/callback" or not callback.hostname
        or callback.username is not None or callback.query or callback.fragment
        or (callback.scheme != "https" and (callback.scheme != "http" or callback.hostname not in {"127.0.0.1", "::1"}))
    ):
        raise ValueError("SPOTIFY_REDIRECT_URI must be an HTTPS or loopback URL ending in /spotify/callback.")
    origin = f"{callback.scheme}://{callback.netloc}"
    cookie_options = {"path": PREFIX, "httponly": True, "samesite": "lax", "secure": callback.scheme == "https"}
    sessions: dict[str, SpotifySession] = {}
    router = APIRouter(prefix=PREFIX, include_in_schema=False)

    def session_of(request: Request) -> SpotifySession | None:
        key = request.cookies.get(COOKIE, "")
        session = sessions.get(key)
        if session and session.expires <= monotonic():
            sessions.pop(key, None)
            return None
        return session

    def authorize_action(request: Request, csrf: str) -> SpotifySession:
        if request.headers.get("origin") != origin:
            raise ApiError(403, "SPOTIFY_ORIGIN", "Open the Spotify page at its configured address.")
        session = session_of(request)
        if session is None or not session.token:
            raise ApiError(401, "SPOTIFY_LOGIN", "Connect Spotify first.")
        if not secrets.compare_digest(csrf.encode(), session.state.encode()):
            raise ApiError(403, "SPOTIFY_FORM", "Reload the Spotify page and try again.")
        return session

    async def exchange(http: httpx.AsyncClient, session: SpotifySession, **grant) -> None:
        try:
            response = await http.post(f"{ACCOUNTS}/api/token", data={"client_id": client_id, **grant})
            data = response.json()
            if response.is_client_error and data.get("error") == "invalid_grant":
                session.token = session.refresh_token = ""
                raise SpotifyError("Reconnect your Spotify account and try again.", status=401)
            response.raise_for_status()
            access_token = data["access_token"]
            refresh_token = data.get("refresh_token") or session.refresh_token
            expires_in = int(data["expires_in"])
            if not (isinstance(access_token, str) and access_token and isinstance(refresh_token, str)
                    and refresh_token and expires_in > 0):
                raise ValueError("Invalid token response")
            # Spotify can omit scope when it matches the original grant.
            granted = data.get("scope")
            scopes = (
                frozenset(granted.split()) if granted is not None else
                (session.scopes if grant["grant_type"] == "refresh_token" else frozenset(SPOTIFY_SCOPES))
            )
            if PRIVATE_PLAYLIST_SCOPE not in scopes:
                raise SpotifyError("Connect again and allow Spotify to create a private playlist.", status=403)
        except (httpx.HTTPError, AttributeError, KeyError, TypeError, ValueError):
            raise SpotifyError("Spotify authorization could not be completed. Try connecting again.") from None
        session.token = access_token
        session.refresh_token = refresh_token
        session.token_expires = monotonic() + expires_in
        session.scopes = scopes

    async def invoke(session: SpotifySession, tool: str, arguments: dict) -> dict:
        async with httpx.AsyncClient(timeout=10, transport=transport) as http:
            async def token() -> str:
                if not session.token:
                    raise SpotifyError("Reconnect your Spotify account and try again.", status=401)
                if session.token_expires <= monotonic() + 30:
                    await exchange(http, session, grant_type="refresh_token", refresh_token=session.refresh_token)
                if tool in (LIST_PLAYLISTS, LIST_PLAYLIST_TRACKS) and PLAYLIST_READ_SCOPE not in session.scopes:
                    raise SpotifyError("Reconnect Spotify and allow playlist reading.", status=401)
                return session.token

            mcp = create_spotify_mcp_server(Spotify(http, token), allow_playlist_writes=tool == CREATE_PLAYLIST)
            try:
                _, result = await mcp.call_tool(tool, arguments)
            except ToolError as error:
                if isinstance(error.__cause__, SpotifyError):
                    raise error.__cause__ from None
                raise SpotifyError("Spotify could not complete the request.") from None
            return result

    def render(request: Request, notice: str = ""):
        session = session_of(request)
        connected = session if session and session.token else None
        return spotify_page(bool(client_id), connected, notice)

    @router.get("/")
    async def page(request: Request):
        notice = {
            "cancelled": "Spotify connection was cancelled.",
            "failed": "Spotify authorization failed or expired. Connect and try again.",
        }.get(request.query_params.get("connection"), "")
        return render(request, notice)

    @router.post("/connect")
    async def connect(request: Request):
        if not client_id or request.headers.get("origin") != origin:
            raise ApiError(403, "SPOTIFY_ORIGIN", "Open the configured Spotify page and connect from there.")
        for key, old in list(sessions.items()):
            if old.expires <= monotonic() or key == request.cookies.get(COOKIE):
                sessions.pop(key, None)
        key = secrets.token_urlsafe(32)
        session = sessions[key] = SpotifySession()
        challenge = base64.urlsafe_b64encode(hashlib.sha256(session.verifier.encode()).digest()).decode().rstrip("=")
        query = urlencode({
            "client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code", "state": session.state,
            "code_challenge_method": "S256", "code_challenge": challenge, "scope": " ".join(SPOTIFY_SCOPES),
        })
        response = RedirectResponse(f"{ACCOUNTS}/authorize?{query}", status_code=303)
        response.set_cookie(COOKIE, key, max_age=SESSION_SECONDS, **cookie_options)
        return response

    @router.get("/callback")
    async def callback_route(request: Request):
        params = request.query_params
        request.scope["query_string"] = b""  # Keep the authorization code out of Uvicorn's access line.
        session = session_of(request)
        if not session or not session.verifier or not secrets.compare_digest(
            params.get("state", "").encode(), session.state.encode(),
        ):
            return RedirectResponse(f"{PREFIX}/?connection=failed", headers={"Referrer-Policy": "no-referrer"})
        verifier, session.verifier = session.verifier, ""
        session.state = secrets.token_urlsafe(32)
        if code := params.get("code"):
            try:
                async with httpx.AsyncClient(timeout=10, transport=transport) as http:
                    await exchange(http, session, grant_type="authorization_code", code=code,
                                   redirect_uri=redirect_uri, code_verifier=verifier)
                session.expires = monotonic() + SESSION_SECONDS
                dest = f"{PREFIX}/"
            except SpotifyError:
                dest = f"{PREFIX}/?connection=failed"
        else:
            dest = f"{PREFIX}/?connection=cancelled"
        return RedirectResponse(dest, status_code=303, headers={"Referrer-Policy": "no-referrer"})

    @router.post("/disconnect")
    async def disconnect(request: Request, csrf: str = Form()):
        session = authorize_action(request, csrf)
        async with session.lock:
            session.token = session.refresh_token = ""
            sessions.pop(request.cookies.get(COOKIE), None)
        response = RedirectResponse(f"{PREFIX}/", status_code=303)
        response.delete_cookie(COOKIE, **cookie_options)
        return response

    @router.post("/search")
    async def search(request: Request, query: SearchQuery = Form(), csrf: str = Form()):
        session = authorize_action(request, csrf)
        async with session.lock:
            session.query, session.tracks = query.strip(), []
            try:
                result = await invoke(session, SEARCH_TRACKS, {"query": session.query})
                session.tracks = result["tracks"]
            except SpotifyError as error:
                return render(request, str(error))
            return render(request, f"{len(session.tracks)} tracks found.")

    @router.post("/select")
    async def select(request: Request, uri: TrackURI = Form(), action: Literal["add", "remove"] = Form(), csrf: str = Form()):
        session = authorize_action(request, csrf)
        async with session.lock:
            if action == "remove":
                if session.draft.pop(uri, None) is not None:
                    session.draft_revision += 1
            elif uri not in session.draft and len(session.draft) < 100:
                track = next((track for track in session.tracks if track["uri"] == uri), None)
                if track:
                    session.draft[uri] = track
                    session.draft_revision += 1
            return render(request)

    @router.post("/sync")
    async def sync(request: Request, name: PlaylistName = Form(), csrf: str = Form(), draft_revision: int = Form()):
        session = authorize_action(request, csrf)
        async with session.lock:
            if draft_revision != session.draft_revision:
                return render(request, "The draft changed. Review it before syncing.")
            if not session.draft:
                return render(request, "Add at least one track to the playlist.")
            session.draft_revision += 1
            session.name = name.strip()
            session.result = None
            try:
                session.result = await invoke(session, CREATE_PLAYLIST, {
                    "name": session.name, "track_uris": list(session.draft),
                })
            except SpotifyError as error:
                if error.status in (502, 504):
                    session.draft.clear()  # A lost create response cannot establish that a retry is safe.
                return render(request, str(error))
            session.draft.clear()
            return render(request)

    def preview_headers(request: Request) -> dict[str, str]:
        sender = request.headers.get("origin", "")
        if not client_id or allows_preview is None or not allows_preview(sender):
            raise ApiError(403, "SPOTIFY_PREVIEW", "Open a Spotify-enabled workspace preview.")
        return {"Access-Control-Allow-Origin": sender, "Access-Control-Allow-Credentials": "true",
                "Vary": "Origin", "Cache-Control": "no-store"}

    def preview_login(headers: dict[str, str], message: str = "Connect Spotify first.") -> JSONResponse:
        return JSONResponse({"error": message, "openUrl": f"{origin}{PREFIX}/"},
                            status_code=401, headers=headers)

    async def preview_read(request: Request, tool: str, arguments: dict, *, page_path: str = ""):
        headers = preview_headers(request)
        session = session_of(request)
        if not session or not session.token:
            return preview_login(headers)
        async with session.lock:
            try:
                result = await invoke(session, tool, arguments)
            except SpotifyError as error:
                if error.status == 401:
                    return preview_login(headers, str(error))
                if error.retry_after:
                    headers["Retry-After"] = error.retry_after
                return JSONResponse({"error": str(error)}, status_code=error.status, headers=headers)
            for track in result.get("tracks", ()):
                session.preview_tracks[track["uri"]] = track
        if page_path:
            next_offset = result.pop("nextOffset")
            result["next"] = (
                f"{origin}{PREFIX}{page_path}?{urlencode({'limit': arguments['limit'], 'offset': next_offset})}"
                if next_offset is not None else None
            )
        return JSONResponse(result, headers=headers)

    @router.get("/runtime/search")
    async def preview_search(request: Request, query: SearchQuery):
        return await preview_read(request, SEARCH_TRACKS, {"query": query})

    @router.get("/runtime/playlists")
    async def preview_playlists(request: Request, limit: int = Query(20, ge=1, le=MAX_PAGE_LIMIT),
                                offset: int = Query(0, ge=0, le=MAX_PAGE_OFFSET)):
        return await preview_read(request, LIST_PLAYLISTS, {"limit": limit, "offset": offset},
                                  page_path="/runtime/playlists")

    @router.get("/runtime/playlists/{playlist_id}/tracks")
    async def preview_playlist_tracks(request: Request, playlist_id: str = Path(pattern=SPOTIFY_ID_PATTERN),
                                      limit: int = Query(50, ge=1, le=MAX_PAGE_LIMIT),
                                      offset: int = Query(0, ge=0, le=MAX_PAGE_OFFSET)):
        return await preview_read(request, LIST_PLAYLIST_TRACKS,
                                  {"playlist_id": playlist_id, "limit": limit, "offset": offset},
                                  page_path=f"/runtime/playlists/{playlist_id}/tracks")

    @router.post("/runtime/draft")
    async def preview_draft(request: Request, name: PlaylistName = Form(), track_uris: TrackURIs = Form()):
        headers = preview_headers(request)
        session = session_of(request)
        if not session or not session.token:
            return preview_login(headers)
        async with session.lock:
            if any(uri not in session.preview_tracks for uri in track_uris):
                return JSONResponse({"error": "Reload the selected tracks from Spotify."}, status_code=400, headers=headers)
            key = secrets.token_urlsafe(24)
            session.preview_draft = (key, monotonic() + PENDING_SECONDS, name.strip(),
                                     [session.preview_tracks[uri] for uri in track_uris])
        return JSONResponse({"openUrl": f"{origin}{PREFIX}/review?draft={key}"}, headers=headers)

    @router.get("/review")
    async def review(request: Request, draft: str):
        session = session_of(request)
        item = session.preview_draft if session and session.token else None
        if item is None or item[0] != draft or item[1] <= monotonic():
            return render(request, "This draft expired. Open a new review from your project.")
        return spotify_page(True, session, "", review=(item[0], item[2], item[3]))

    @router.post("/review")
    async def confirm_review(request: Request, csrf: str = Form(), draft: str = Form()):
        session = authorize_action(request, csrf)
        async with session.lock:
            item = session.preview_draft
            if item is None or item[0] != draft or item[1] <= monotonic():
                return render(request, "This draft expired or was already submitted.")
            session.preview_draft = None
            session.result = None
            try:
                session.result = await invoke(session, CREATE_PLAYLIST, {
                    "name": item[2], "track_uris": [track["uri"] for track in item[3]],
                })
            except SpotifyError as error:
                return render(request, str(error))
            return render(request)

    return router
