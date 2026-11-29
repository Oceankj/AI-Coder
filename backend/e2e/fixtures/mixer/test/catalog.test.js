"use strict";

const assert = require("node:assert/strict");
const test = require("node:test");
const { tracks } = require("../catalog.js");

test("the demo catalog supports four relaxing Pop and Jazz tracks", () => {
  const eligible = tracks.filter(({ genre, mood }) =>
    mood === "Relaxing" && (genre === "Pop" || genre === "Jazz")
  );
  const ordered = eligible.toSorted((left, right) => left.bpm - right.bpm);
  assert.equal(ordered.length, 4);
  assert.equal(new Set(ordered.map(track => track.genre)).size, 2);
  assert.ok(ordered.slice(1).every((track, index) => track.bpm - ordered[index].bpm <= 15));
});

test("the catalog has distinct IDs and covers all supported moods", () => {
  assert.equal(new Set(tracks.map(track => track.id)).size, tracks.length);
  assert.deepEqual(new Set(tracks.map(track => track.mood)), new Set(["Relaxing", "Energetic", "Romantic"]));
});
