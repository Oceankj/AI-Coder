"""Public contract supplied to agents when a workspace asks for Spotify."""

SPOTIFY_CAPABILITY = ".spotify-enabled"

SPOTIFY_CONTRACT = """
When the request calls for Spotify, implement its generated browser UI using
this AI Coder preview contract.
Fetch /_ai-coder/spotify.json to discover {origin}. If unavailable, show that a
Spotify-enabled AI Coder preview is required. Never embed credentials or invent
Spotify endpoints. Use fetch with credentials: "include" for all requests:
- GET {origin}/spotify/runtime/search?query=<URL encoded song or artist>.
  Success: {tracks: [{name, artists, uri, url}]}. Display results and Spotify
  links as text and let users select tracks in playlist order. Do not hardcode
  Spotify catalog data. Errors return {error, openUrl?}; handle 401 with Connect.
- GET {origin}/spotify/runtime/playlists (optional limit=20 and offset=0).
  Success: {playlists: [{id, name, trackCount, url}], next}. trackCount can be
  null. Render the playlist with its Spotify link.
- GET {origin}/spotify/runtime/playlists/{encodedPlaylistId}/tracks
  (optional limit=50 and offset=0). Success: {tracks: [{name, artists, uri, url}],
  next}. These are flat track objects, with artists an array of strings. Spotify
  can restrict tracks to playlists the user owns or collaborates on. Show the
  error from the backend and allow the user to choose another playlist.
For both paged reads, next is an absolute URL on the AI Coder backend or null.
Append the returned page and preserve the displayed order. On 401, use openUrl
for Connect/Reconnect. Test playlist and track requests by exact parsed pathname
so a playlist-list mock does not also intercept requests for playlist tracks.
- On Sync: POST {origin}/spotify/runtime/draft with a URLSearchParams body:
  name and one track_uris field per selected spotify:track URI, in order.
  Success: {openUrl}, a temporary review page on the trusted backend. The playlist
  is created only when the user confirms on that page. Show a Review link.
For a Connect or Review link in an embedded preview, also send
parent.postMessage({type: "ai-coder:spotify-open", url: openUrl}, "*") so the
Canvas toolbar can show its trusted open-in-new-tab link. In a standalone
preview, use an ordinary link with target="_blank" and rel="noopener noreferrer".
Test this behavior with stubbed browser fetch and synthetic track results.
"""
