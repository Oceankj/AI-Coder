"""Spotify tools for direct UI use with the signed-in user's authorization."""

import re
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field


SPOTIFY_API = "https://api.spotify.com/v1"
SPOTIFY_ID_PATTERN = r"^[A-Za-z0-9]{1,64}$"
SPOTIFY_ID = re.compile(SPOTIFY_ID_PATTERN)
MAX_PAGE_LIMIT = 50
MAX_PAGE_OFFSET = 100_000
SEARCH_TRACKS = "searchSpotifyTracks"
LIST_PLAYLISTS = "listSpotifyPlaylists"
LIST_PLAYLIST_TRACKS = "listSpotifyPlaylistTracks"
CREATE_PLAYLIST = "createSpotifyPlaylist"

SearchQuery = Annotated[str, Field(min_length=1, max_length=250, pattern=r"\S")]
SearchLimit = Annotated[int, Field(ge=1, le=10)]
PlaylistName = Annotated[str, Field(min_length=1, max_length=100, pattern=r"\S")]
PlaylistID = Annotated[str, Field(pattern=SPOTIFY_ID_PATTERN)]
PageLimit = Annotated[int, Field(ge=1, le=MAX_PAGE_LIMIT)]
PageOffset = Annotated[int, Field(ge=0, le=MAX_PAGE_OFFSET)]
TrackURI = Annotated[str, Field(pattern=r"^spotify:track:[A-Za-z0-9]{1,64}$")]
TrackURIs = Annotated[list[TrackURI], Field(min_length=1, max_length=100)]


class SpotifyError(Exception):
    """Safe to return to the UI, including when Spotify sends a private error body."""

    def __init__(self, message: str, *, status: int = 502, retry_after: str | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def track_details(items) -> list[dict]:
    tracks = []
    for item in items:
        if not item or item.get("is_local") or item.get("type", "track") != "track":
            continue
        track_id = item.get("id")
        if not isinstance(track_id, str) or not SPOTIFY_ID.fullmatch(track_id):
            continue
        name = item["name"]
        artists = [artist["name"] for artist in item["artists"]]
        if not isinstance(name, str) or not all(isinstance(artist, str) for artist in artists):
            raise TypeError("Unexpected track metadata")
        tracks.append({"name": name, "artists": artists, "uri": f"spotify:track:{track_id}",
                       "url": f"https://open.spotify.com/track/{track_id}"})
    return tracks


def next_offset(data: dict, offset: int, item_count: int) -> int | None:
    following = offset + item_count
    return following if data.get("next") and item_count and following <= MAX_PAGE_OFFSET else None


class Spotify:
    def __init__(self, http: httpx.AsyncClient, access_token: Callable[[], Awaitable[str]]):
        self.http = http
        self.access_token = access_token

    async def _request(self, method: str, path: str, **kwargs) -> dict:
        token = await self.access_token()
        try:
            response = await self.http.request(
                method, SPOTIFY_API + path, headers={"Authorization": f"Bearer {token}"}, **kwargs,
            )
        except httpx.TimeoutException:
            raise SpotifyError("Spotify did not respond in time.", status=504) from None
        except httpx.RequestError:
            raise SpotifyError("Could not reach Spotify.") from None

        status = response.status_code
        if status == 401:
            raise SpotifyError("Reconnect your Spotify account and try again.", status=status)
        if status == 403:
            raise SpotifyError("Spotify denied access. Check the app's permissions and allowed users.", status=status)
        if status == 429:
            retry_after = response.headers.get("Retry-After", "")
            raise SpotifyError("Spotify is rate limiting requests.", status=status,
                               retry_after=retry_after if retry_after.isdecimal() else None)
        if not response.is_success:
            raise SpotifyError(f"Spotify returned HTTP {status}.")
        try:
            data = response.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise SpotifyError("Spotify returned an unreadable response.")
        return data

    async def search_tracks(self, query: str, limit: int = 5) -> dict:
        data = await self._request("GET", "/search", params={"q": query.strip(), "type": "track", "limit": limit})
        try:
            tracks = track_details(data["tracks"]["items"])
        except (AttributeError, KeyError, TypeError):
            raise SpotifyError("Spotify returned an unreadable track list.") from None
        return {"source": "Spotify", "tracks": tracks}

    async def list_playlists(self, limit: int, offset: int) -> dict:
        data = await self._request("GET", "/me/playlists", params={"limit": limit, "offset": offset})
        try:
            items = data["items"]
            playlists = []
            for item in items:
                if not item:
                    continue
                playlist_id, name = item.get("id"), item.get("name")
                if not isinstance(playlist_id, str) or not SPOTIFY_ID.fullmatch(playlist_id):
                    continue
                if not isinstance(name, str):
                    raise TypeError("Unexpected playlist metadata")
                summary = item.get("items") or item.get("tracks") or {}
                playlists.append({"id": playlist_id, "name": name, "trackCount": summary.get("total"),
                                  "url": f"https://open.spotify.com/playlist/{playlist_id}"})
        except (AttributeError, KeyError, TypeError):
            raise SpotifyError("Spotify returned an unreadable playlist list.") from None
        return {"playlists": playlists, "nextOffset": next_offset(data, offset, len(items))}

    async def list_playlist_tracks(self, playlist_id: PlaylistID, limit: int, offset: int) -> dict:
        data = await self._request("GET", f"/playlists/{playlist_id}/items",
                                   params={"limit": limit, "offset": offset})
        try:
            items = data["items"]
            tracks = track_details(
                (entry.get("item") or entry.get("track")) for entry in items if entry and not entry.get("is_local")
            )
        except (AttributeError, KeyError, TypeError):
            raise SpotifyError("Spotify returned an unreadable playlist track list.") from None
        return {"tracks": tracks, "nextOffset": next_offset(data, offset, len(items))}

    async def create_playlist(self, name: str, track_uris: list[str]) -> dict:
        try:
            record = await self._request("POST", "/me/playlists", json={"name": name.strip(), "public": False})
        except SpotifyError as error:
            if error.status in (502, 504):
                raise SpotifyError(f"{error} Check Spotify for the playlist before retrying.", status=error.status) from None
            raise
        playlist_id = record.get("id")
        if not isinstance(playlist_id, str) or not SPOTIFY_ID.fullmatch(playlist_id):
            raise SpotifyError("Spotify did not return a playlist ID. Check Spotify before retrying.")
        url = f"https://open.spotify.com/playlist/{playlist_id}"
        try:
            await self._request("POST", f"/playlists/{playlist_id}/items", json={"uris": track_uris})
        except SpotifyError as error:
            return {"status": "tracks_unconfirmed", "url": url, "error": str(error),
                    "retryAfter": error.retry_after}
        return {"status": "synced", "url": url, "trackCount": len(track_uris)}


def create_spotify_mcp_server(spotify: Spotify, *, allow_playlist_writes: bool = False) -> FastMCP:
    """Expose Spotify only to the UI session, with writes enabled for an explicit sync."""
    server = FastMCP("spotify", log_level="WARNING")

    @server.tool(name=SEARCH_TRACKS, annotations=ToolAnnotations(readOnlyHint=True))
    async def search_tracks(query: SearchQuery, limit: SearchLimit = 5) -> dict[str, Any]:
        """Search for Spotify tracks by title, artist, or other Spotify search terms."""
        return await spotify.search_tracks(query, limit)

    @server.tool(name=LIST_PLAYLISTS, annotations=ToolAnnotations(readOnlyHint=True))
    async def list_playlists(limit: PageLimit = 20, offset: PageOffset = 0) -> dict[str, Any]:
        """List a page of the signed-in user's Spotify playlists. Continue at nextOffset when present."""
        return await spotify.list_playlists(limit, offset)

    @server.tool(name=LIST_PLAYLIST_TRACKS, annotations=ToolAnnotations(readOnlyHint=True))
    async def list_playlist_tracks(playlist_id: PlaylistID, limit: PageLimit = 50,
                                   offset: PageOffset = 0) -> dict[str, Any]:
        """Return a page of songs in an accessible Spotify playlist. Continue at nextOffset when present."""
        return await spotify.list_playlist_tracks(playlist_id, limit, offset)

    if allow_playlist_writes:
        @server.tool(name=CREATE_PLAYLIST, annotations=ToolAnnotations(destructiveHint=False))
        async def create_playlist(name: PlaylistName, track_uris: TrackURIs) -> dict[str, Any]:
            """Create a private playlist on Spotify with the selected tracks in order."""
            return await spotify.create_playlist(name, track_uris)

    return server
