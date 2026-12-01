import asyncio
import json

import httpx
from mcp.shared.memory import create_connected_server_and_client_session

from ai_coder.mcp.spotify import (
    CREATE_PLAYLIST, LIST_PLAYLISTS, LIST_PLAYLIST_TRACKS, SEARCH_TRACKS, Spotify, create_spotify_mcp_server,
)


def test_spotify_mcp_search_and_confirmed_playlist_sync():
    requests = []

    def spotify_api(request):
        requests.append(request)
        assert request.headers["Authorization"] == "Bearer test-token"
        if request.url.path == "/v1/search":
            assert dict(request.url.params) == {"q": "track:test", "type": "track", "limit": "5"}
            return httpx.Response(200, json={"tracks": {"items": [
                {"id": "track1", "name": "Test track", "artists": [{"name": "Test artist"}]},
                {"id": "local", "is_local": True},
            ]}})
        if request.url.path == "/v1/me/playlists":
            assert request.method == "POST"
            assert json.loads(request.content) == {"name": "Test mix", "public": False}
            return httpx.Response(201, json={"id": "mix1"})
        assert request.url.path == "/v1/playlists/mix1/items"
        assert json.loads(request.content) == {"uris": ["spotify:track:track2", "spotify:track:track1"]}
        return httpx.Response(201, json={"snapshot_id": "snapshot"})

    async def token():
        return "test-token"

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(spotify_api)) as http:
            spotify = Spotify(http, token)
            read_only = create_spotify_mcp_server(spotify)
            async with create_connected_server_and_client_session(read_only._mcp_server) as session:
                tools = (await session.list_tools()).tools
                assert [(tool.name, tool.annotations.readOnlyHint) for tool in tools] == [
                    (SEARCH_TRACKS, True), (LIST_PLAYLISTS, True), (LIST_PLAYLIST_TRACKS, True),
                ]
                result = await session.call_tool(SEARCH_TRACKS, {"query": "track:test"})
                assert result.structuredContent == {"source": "Spotify", "tracks": [
                    {"name": "Test track", "artists": ["Test artist"], "uri": "spotify:track:track1",
                     "url": "https://open.spotify.com/track/track1"},
                ]}
                assert (await session.call_tool(CREATE_PLAYLIST, {"name": "Test mix", "track_uris": []})).isError
            assert len(requests) == 1

            sync = create_spotify_mcp_server(spotify, allow_playlist_writes=True)
            async with create_connected_server_and_client_session(sync._mcp_server) as session:
                bad = await session.call_tool(CREATE_PLAYLIST, {"name": "Test mix", "track_uris": ["https://example.org"]})
                assert bad.isError and len(requests) == 1
                result = await session.call_tool(CREATE_PLAYLIST, {
                    "name": "Test mix", "track_uris": ["spotify:track:track2", "spotify:track:track1"],
                })
                assert result.structuredContent == {
                    "status": "synced", "url": "https://open.spotify.com/playlist/mix1", "trackCount": 2,
                }

    asyncio.run(exercise())
