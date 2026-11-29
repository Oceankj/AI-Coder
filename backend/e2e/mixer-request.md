Implement Music Playlist Mixer in the seeded browser workspace. The existing
page already links its local stylesheet, catalog, and scripts. Keep the HTML,
CSS, catalog, and `test/catalog.test.js`. Plan two features in this order:

1. Mixer rules, storage, and export. Write `test/mixer.test.js` and
   implement `mixer.js`. Use `catalog.js` as a related file.
2. Browser interaction. Write `test/app.test.js` and implement `app.js`.
   Use `index.html`, `catalog.js`, and `mixer.js` as related files.

- In `mixer.js`, export `mixTracks(catalog, { genres, mood, count })`,
  `savePlaylist(storage, name, tracks)`, `loadPlaylists(storage)`, and
  `exportPlaylist(tracks)` via CommonJS and `window.PlaylistMixer`.
  Mixing returns an array or throws a user-readable error for invalid or
  infeasible input. Match the selected genres and exact mood, return exactly the
  requested number of unique track IDs, and use at least two eligible selected
  genres when possible for a mix of two tracks or more. Keep adjacent BPM
  differences at most 15, with deterministic ordering. Store named playlists
  under `playlist-mixer:v1`. Saving a name again updates that playlist.
  Loading returns an array of `{name, tracks}`. JSON export preserves order.
- In `app.js`, export `initMixer(document, storage)` for tests and initialize the
  seeded page in the browser. Use `window.MixerCatalog.tracks`. Bind the existing
  forms and buttons at the exact IDs below. List track title, artist, genre and
  BPM. Show validation errors in the status area. Save, reopen after reload,
  and download the current playlist as a JSON array of complete track objects
  in displayed order. Label reload buttons “Load” plus the playlist name.
- Test the mixer with fixed feasible and infeasible arrays. Also verify that the
  provided catalog mixes exactly four Relaxing Pop and Jazz tracks. In jsdom,
  load the seeded HTML under an explicit origin and initialize the app manually.
  Cover Mix and save/reload. Exercise the actual download in Chrome.

Use these existing DOM IDs in the plan, implementation, and tests:

- `mix-form`, `genre-select`, `mood-select`, `count-input`, `mix-btn`
- `message`, `results`, `export-btn`
- `save-form`, `save-name`, `save-btn`, `saved-list`

Use the workspace's built-in jsdom dependency for DOM tests and Node's built-in
test and assert modules. Keep each test file focused and concise. Use local
assets and the seeded fictional catalog.
