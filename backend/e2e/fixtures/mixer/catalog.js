"use strict";

(() => {
  const tracks = [
    { id: "p01", title: "Daylight Softly", artist: "North Window", genre: "Pop", mood: "Relaxing", bpm: 88 },
    { id: "j01", title: "Window Seat", artist: "Elm Trio", genre: "Jazz", mood: "Relaxing", bpm: 94 },
    { id: "p02", title: "Low Tide", artist: "Harbor Letters", genre: "Pop", mood: "Relaxing", bpm: 98 },
    { id: "j02", title: "Sunday Lines", artist: "Elm Trio", genre: "Jazz", mood: "Relaxing", bpm: 102 },
    { id: "e01", title: "Quiet Current", artist: "Field Signal", genre: "Electronic", mood: "Relaxing", bpm: 98 },
    { id: "p03", title: "Morning Lights", artist: "North Window", genre: "Pop", mood: "Energetic", bpm: 118 },
    { id: "e02", title: "Color Cycle", artist: "Field Signal", genre: "Electronic", mood: "Energetic", bpm: 124 },
    { id: "j03", title: "On the Corner", artist: "Elm Trio", genre: "Jazz", mood: "Energetic", bpm: 130 },
    { id: "e03", title: "Long Weekend", artist: "Glass Signal", genre: "Electronic", mood: "Energetic", bpm: 136 },
    { id: "p04", title: "Follow the River", artist: "Harbor Letters", genre: "Pop", mood: "Romantic", bpm: 74 },
    { id: "j04", title: "Soft Replies", artist: "Elm Trio", genre: "Jazz", mood: "Romantic", bpm: 82 },
    { id: "e04", title: "Amber Room", artist: "Glass Signal", genre: "Electronic", mood: "Romantic", bpm: 90 },
  ];

  if (typeof module !== "undefined" && module.exports) {
    module.exports = { tracks };
  } else {
    window.MixerCatalog = { tracks };
  }
})();
