import base64
import hashlib
import json
import re
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ai_coder.api.errors import install_error_handlers
from ai_coder.api.spotify import create_spotify_router


ORIGIN = "http://127.0.0.1:8000"
PREVIEW = "http://127.0.0.1:63000"


def test_login_search_select_and_sync_through_browser_routes():
    calls = []
    challenge = None

    def spotify_api(request):
        calls.append((request.method, request.url.path))
        if request.url.path == "/api/token":
            assert request.url.host == "accounts.spotify.com"
            form = parse_qs(request.content.decode())
            assert form["grant_type"] == ["authorization_code"]
            hashed = hashlib.sha256(form["code_verifier"][0].encode()).digest()
            assert base64.urlsafe_b64encode(hashed).decode().rstrip("=") == challenge
            return httpx.Response(200, json={"access_token": "test-access", "refresh_token": "test-refresh",
                                             "expires_in": 3600, "scope": "playlist-modify-private playlist-read-private"})
        assert request.headers["Authorization"] == "Bearer test-access"
        if request.url.path == "/v1/search":
            return httpx.Response(200, json={"tracks": {"items": [
                {"id": "testTrack", "name": "<test song>", "artists": [{"name": "Test Artist"}]},
            ]}})
        if request.url.path == "/v1/me/playlists" and request.method == "GET":
            offset = int(request.url.params["offset"])
            assert request.url.params["limit"] == "1"
            return httpx.Response(200, json={
                "items": [{"id": f"source{offset}", "name": f"Source {offset}", "items": {"total": 3}}],
                "next": "https://api.spotify.com/v1/me/playlists?offset=1" if not offset else None,
            })
        if request.url.path == "/v1/playlists/source0/items":
            offset = int(request.url.params["offset"])
            assert request.url.params["limit"] == "2"
            return httpx.Response(200, json={
                "items": [
                    {"item": {"id": "imported", "name": "<imported song>", "artists": [{"name": "Artist"}]}},
                    {"is_local": True, "item": {"id": "local"}},
                ] if not offset else [{"track": {"id": "next", "name": "Next song", "artists": []}}],
                "next": "https://api.spotify.com/v1/playlists/source0/items?offset=2" if not offset else None,
            })
        if request.url.path == "/v1/me/playlists":
            assert json.loads(request.content) == {"name": "Test Mix", "public": False}
            return httpx.Response(201, json={"id": "testMix"})
        assert request.url.path == "/v1/playlists/testMix/items"
        assert json.loads(request.content)["uris"] in (["spotify:track:testTrack"], ["spotify:track:imported"])
        return httpx.Response(201, json={"snapshot_id": "test"})

    app = FastAPI()
    install_error_handlers(app)
    app.include_router(create_spotify_router("test-client", f"{ORIGIN}/spotify/callback",
                                             allows_preview=lambda origin: origin == PREVIEW,
                                             transport=httpx.MockTransport(spotify_api)))
    with TestClient(app, base_url=ORIGIN) as browser:
        headers = {"Origin": ORIGIN}
        start = browser.post("/spotify/connect", headers=headers, follow_redirects=False)
        assert start.status_code == 303 and "HttpOnly" in start.headers["set-cookie"]
        auth = parse_qs(urlsplit(start.headers["location"]).query)
        challenge = auth["code_challenge"][0]
        assert set(auth["scope"][0].split()) == {
            "playlist-modify-private", "playlist-read-private", "playlist-read-collaborative",
        }
        login = browser.get("/spotify/runtime/playlists", headers={"Origin": PREVIEW})
        assert login.status_code == 401 and login.json()["openUrl"] == f"{ORIGIN}/spotify/"
        browser.get("/spotify/callback?state=wrong&code=test-code")
        assert not calls
        logged_in = browser.get("/spotify/callback", params={"code": "test-code", "state": auth["state"][0]})
        assert "Search Spotify tracks" in logged_in.text and "test-access" not in logged_in.text
        csrf = re.search(r'name="csrf" value="([^"]+)"', logged_in.text)[1]
        searched = browser.post("/spotify/search", headers=headers, data={"csrf": csrf, "query": "test"})
        assert searched.status_code == 200
        assert "&lt;test song&gt;" in searched.text and "<test song>" not in searched.text
        selected = browser.post("/spotify/select", headers=headers,
                                data={"csrf": csrf, "uri": "spotify:track:testTrack", "action": "add"})
        revision = re.search(r'name="draft_revision" value="([^"]+)"', selected.text)[1]
        body = {"csrf": csrf, "name": "Test Mix", "draft_revision": revision}
        assert browser.post("/spotify/sync", data=body).status_code == 403
        assert browser.post("/spotify/sync", headers=headers, data={**body, "csrf": "wrong"}).status_code == 403
        assert calls == [("POST", "/api/token"), ("GET", "/v1/search")]
        synced = browser.post("/spotify/sync", headers=headers, data=body)
        assert "https://open.spotify.com/playlist/testMix" in synced.text
        assert "1 track synced" in synced.text
        browser.post("/spotify/sync", headers=headers, data=body)
        assert calls[2:] == [("POST", "/v1/me/playlists"), ("POST", "/v1/playlists/testMix/items")]

        preview_headers = {"Origin": PREVIEW}
        assert browser.get("/spotify/runtime/search", headers={"Origin": "https://other.example"},
                           params={"query": "test"}).status_code == 403
        live = browser.get("/spotify/runtime/search", headers=preview_headers, params={"query": "test"})
        assert live.headers["access-control-allow-origin"] == PREVIEW
        assert live.json()["tracks"][0]["name"] == "<test song>"
        assert browser.get("/spotify/runtime/playlists", headers={"Origin": "https://other.example"}).status_code == 403
        playlist_page = browser.get("/spotify/runtime/playlists?limit=1", headers=preview_headers).json()
        assert playlist_page["playlists"][0]["trackCount"] == 3
        assert playlist_page["next"] == f"{ORIGIN}/spotify/runtime/playlists?limit=1&offset=1"
        assert browser.get(playlist_page["next"], headers=preview_headers).json()["playlists"][0]["id"] == "source1"
        tracks = browser.get("/spotify/runtime/playlists/source0/tracks?limit=2", headers=preview_headers).json()
        assert [track["uri"] for track in tracks["tracks"]] == ["spotify:track:imported"]
        assert tracks["next"] == f"{ORIGIN}/spotify/runtime/playlists/source0/tracks?limit=2&offset=2"
        assert browser.get(tracks["next"], headers=preview_headers).json()["tracks"][0]["name"] == "Next song"
        assert browser.get("/spotify/runtime/playlists?limit=51", headers=preview_headers).status_code == 400
        assert browser.get("/spotify/runtime/playlists/invalid!/tracks", headers=preview_headers).status_code == 400
        draft = browser.post("/spotify/runtime/draft", headers=preview_headers, data={
            "name": "Test Mix", "track_uris": ["spotify:track:imported"],
        })
        assert draft.status_code == 200, draft.text
        review_url = draft.json()["openUrl"]
        key = parse_qs(urlsplit(review_url).query)["draft"][0]
        assert calls[-1] == ("GET", "/v1/playlists/source0/items")
        assert "&lt;imported song&gt;" in browser.get(review_url).text
        form = {"csrf": csrf, "draft": key}
        assert browser.post("/spotify/review", headers=preview_headers, data=form).status_code == 403
        assert calls[-1] == ("GET", "/v1/playlists/source0/items")
        assert "1 track synced" in browser.post("/spotify/review", headers=headers, data=form).text
        assert "already submitted" in browser.post("/spotify/review", headers=headers, data=form).text
        assert calls.count(("POST", "/v1/me/playlists")) == 2
        assert "Connect Spotify" in browser.post("/spotify/disconnect", headers=headers, data={"csrf": csrf}).text
