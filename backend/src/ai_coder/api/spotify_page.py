"""Render the user-controlled Spotify search and playlist draft."""

from html import escape
from typing import TYPE_CHECKING

from fastapi.responses import HTMLResponse

if TYPE_CHECKING:
    from ai_coder.api.spotify import SpotifySession


def spotify_page(configured: bool, session: "SpotifySession | None", notice: str, *,
                 review: tuple[str, str, list[dict]] | None = None) -> HTMLResponse:
    if review is not None and session is not None:
        draft, name, tracks = review
        rows = "".join(f'<li><a href="{escape(track["url"])}">{escape(track["name"])}</a></li>' for track in tracks)
        content = f"""
<section><h2>Review playlist from your workspace</h2>
<p>{escape(name)}</p><ol>{rows}</ol>
<form method="post" action="/spotify/review">
<input type="hidden" name="csrf" value="{escape(session.state)}">
<input type="hidden" name="draft" value="{escape(draft)}">
<button>Sync private playlist to Spotify</button></form>
</section>"""
    elif session is not None:
        content = connected_content(session)
    elif configured:
        content = """
<section><h2>Connect your Spotify account</h2>
<p>Search for tracks and build a draft. Sync creates a private playlist on Spotify.</p>
<form action="/spotify/connect" method="post"><button>Connect Spotify</button></form></section>"""
    else:
        content = """
<section><h2>Spotify setup required</h2>
<p>Configure <code>SPOTIFY_CLIENT_ID</code> and <code>SPOTIFY_REDIRECT_URI</code> in the AI Coder backend.</p>
</section>"""
    return HTMLResponse(f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Playlist Mixer · Spotify</title>
<style>
:root {{ color-scheme: dark; font: 1rem/1.5 system-ui,sans-serif; background:#101118; color:#eef0f5; }}
* {{ box-sizing:border-box; }}
main {{ max-width:76rem; margin:auto; padding:clamp(1rem,4vw,3rem); }}
header {{ display:flex; justify-content:space-between; flex-wrap:wrap; align-items:center; gap:1rem; }}
h1 {{ font-size:clamp(1.9rem,5vw,3.2rem); margin:0; line-height:1.1; }}
h2 {{ font-size:1.35rem; margin:0 0 1rem; }}
p {{ color:#c6cad5; }}
section {{ padding:clamp(1rem,3vw,1.7rem); background:#1a1c25; border:1px solid #343746; border-radius:0.85rem; }}
.panels {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(min(100%,25rem),1fr)); gap:1rem; align-items:start; margin-top:1rem; }}
label {{ display:block; margin-bottom:.35rem; }}
input,button {{ font:inherit; font-size:max(1rem,1em); min-height:3rem; padding:.55rem .75rem; border-radius:.45rem; }}
input {{ width:100%; margin-bottom:.6rem; border:1px solid #9297a7; background:#11131c; color:inherit; }}
button {{ cursor:pointer; border:1px solid transparent; background:#d5f56a; color:#171b0e; font-weight:660; }}
button.secondary {{ background:#262a38; color:#eef0f5; border-color:#85899a; }}
a {{ color:#def58c; text-underline-offset:.2em; }}
:focus-visible {{ outline:2px solid #e6fcaf; outline-offset:3px; }}
ul,ol {{ padding:0; margin:1.25rem 0; list-style-position:inside; }}
li {{ display:grid; grid-template-columns:minmax(0,1fr) auto; align-items:center; gap:.8rem; border-bottom:1px solid #393d4c; padding:.6rem 0; overflow-wrap:anywhere; }}
small {{ display:block; color:#c6cad5; }}
li form {{ margin:0; }}
.notice {{ min-height:1.5em; }}
</style></head><body><main>
<header><h1>Playlist Mixer</h1><a href="https://open.spotify.com/" rel="noreferrer">Spotify</a></header>
<p class="notice" role="status">{escape(notice)}</p>
{content}
</main></body></html>""", headers={
        "Cache-Control": "no-store", "Referrer-Policy": "same-origin", "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self' https://accounts.spotify.com; "
                                   "frame-ancestors 'none'; base-uri 'none'",
    })


def connected_content(session: "SpotifySession") -> str:
    csrf = f'<input type="hidden" name="csrf" value="{escape(session.state)}">'

    def tracks_html(tracks, *, in_draft: bool) -> str:
        rows = []
        for track in tracks:
            name = escape(track["name"])
            artists = escape(", ".join(track["artists"]))
            url = escape(track["url"])
            if in_draft or track["uri"] not in session.draft:
                title = "Remove" if in_draft else "Add"
                action = (f'<form method="post" action="/spotify/select">{csrf}'
                          f'<input type="hidden" name="uri" value="{escape(track["uri"])}">'
                          f'<button class="secondary" name="action" value="{title.lower()}" '
                          f'aria-label="{title} {name}">{title}</button></form>')
            else:
                action = "<small>Added</small>"
            rows.append(f'<li><span><a href="{url}" target="_blank" rel="noreferrer">{name}</a>'
                        f'<small>{artists}</small></span>{action}</li>')
        tag = "ol" if in_draft else "ul"
        return f"<{tag}>" + "".join(rows) + f"</{tag}>"

    result = ""
    if session.result is not None:
        url = escape(session.result["url"])
        if session.result["status"] == "synced":
            count = session.result["trackCount"]
            status = f'{count} {"track" if count == 1 else "tracks"} synced.'
        else:
            status = "Playlist created. Spotify did not confirm the tracks. Review it before trying again."
        result = f'<p role="status">{status} <a href="{url}" target="_blank" rel="noreferrer">Open playlist on Spotify</a></p>'

    return f"""
<form method="post" action="/spotify/disconnect">{csrf}<button class="secondary">Disconnect Spotify</button></form>
<div class="panels">
<section><h2 id="search-heading">Search Spotify tracks</h2>
<search><form method="post" action="/spotify/search" aria-labelledby="search-heading">{csrf}
<label for="query">Title or artist</label>
<input type="search" id="query" name="query" required maxlength="250" value="{escape(session.query)}">
<button>Search</button></form></search>
{tracks_html(session.tracks, in_draft=False)}
</section>
<section><h2 id="draft-heading">Playlist draft</h2>
{tracks_html(session.draft.values(), in_draft=True) if session.draft else '<p>Add tracks from Spotify search.</p>'}
<form method="post" action="/spotify/sync" aria-labelledby="draft-heading">{csrf}
<input type="hidden" name="draft_revision" value="{session.draft_revision}">
<label for="name">Playlist name</label>
<input id="name" name="name" required maxlength="100" value="{escape(session.name)}">
<button>Sync private playlist to Spotify</button></form>
{result}</section></div>"""
