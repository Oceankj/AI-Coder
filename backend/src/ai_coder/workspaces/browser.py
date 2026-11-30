"""The default files for a browser project without an existing entry page."""

from pathlib import Path


BROWSER_STARTER_FILES = {
    "styles.css": "/* Application styles. */\n",
    "app.js": "// Application entry point.\nexport {};\n",
    "index.html": """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>App</title>
  <link rel="stylesheet" href="./styles.css">
  <script type="module" src="./app.js"></script>
</head>
<body>
  <main id="app"></main>
</body>
</html>
""",
}


def seed_browser_project(project: Path) -> list[str]:
    """Create missing starter files, with the entry page written last."""
    for name in BROWSER_STARTER_FILES:
        path = project / name
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError(f"Browser starter needs a regular file at {name}.")

    created = []
    for name, content in BROWSER_STARTER_FILES.items():
        try:
            with (project / name).open("x", encoding="utf-8") as file:
                file.write(content)
        except FileExistsError:
            continue
        created.append(name)
    return created


# Path of the canonical DOM test loader, relative to the project root. Tests
# import it relative to their own file (for example ./helpers/loadApp.js from
# test/*.test.js). It is provisioned by the backend, not authored by Tester,
# so every DOM test loads the app the same way the real page does.
TEST_LOADER_PATH = "test/helpers/loadApp.js"

# Loads the app module inside a JSDOM document and installs that document as
# the global document before the import, so the module under test mounts into
# the same document the assertions query. Importing an app module in Node and
# asserting on a separate JSDOM document can never observe the mounted UI:
# Node has no document, so a guarded app module mounts nothing.
TEST_LOADER_CONTENT = '''// Canonical DOM test loader, provisioned by the AI Coder workflow. Do not edit.
// It mirrors the real page: the app module runs with a live document, mounts
// into #app, and the test asserts on that same document.
"use strict";

const { JSDOM } = require("jsdom");
const path = require("path");
const { pathToFileURL } = require("url");

const DEFAULT_HTML = "<!doctype html><html><body><main id=\\"app\\"></main></body></html>";
const PREVIOUS = Symbol("previousGlobals");

/**
 * Load the app module into a fresh JSDOM document.
 *
 * @param {object} [options]
 * @param {string} [options.html] Page markup; defaults to a bare page with <main id="app">.
 * @param {string} [options.module] App module path, relative to the project root; defaults to "app.js".
 * @returns {Promise<{dom, window, document, app}>} The JSDOM document, its window, and the imported module.
 */
async function loadApp({ html = DEFAULT_HTML, module: modulePath = "app.js" } = {}) {
  const dom = new JSDOM(html, { url: "http://localhost/", pretendToBeVisual: true });
  const { window } = dom;
  const previous = { window: globalThis.window, document: globalThis.document };
  globalThis.window = window;
  globalThis.document = window.document;
  try {
    const app = await import(pathToFileURL(path.resolve(modulePath)).href);
    await new Promise((resolve) => {
      if (window.document.readyState === "complete") resolve();
      else window.addEventListener("load", resolve);
    });
    const mount = window.document.getElementById("app");
    if (typeof app.init === "function" && mount && !mount.hasChildNodes()) {
      app.init(mount);
    }
    const loaded = { dom, window, document: window.document, app };
    loaded[PREVIOUS] = previous;
    return loaded;
  } catch (error) {
    closeGlobals(previous);
    window.close();
    throw error;
  }
}

function closeGlobals(previous) {
  if (previous.window === undefined) delete globalThis.window;
  else globalThis.window = previous.window;
  if (previous.document === undefined) delete globalThis.document;
  else globalThis.document = previous.document;
}

/** Close the JSDOM window and restore the previous Node globals. */
function closeApp(loaded) {
  if (!loaded) return;
  loaded.dom.window.close();
  closeGlobals(loaded[PREVIOUS] || {});
}

module.exports = { loadApp, closeApp };
'''


def seed_test_loader(project: Path) -> str | None:
    """Create the canonical DOM test loader if the project lacks one.

    Returns the loader path when created, else None. Like the browser
    starter, an existing loader (or a project that edits it) is left alone.
    """
    path = project / TEST_LOADER_PATH
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"Test loader needs a regular file at {TEST_LOADER_PATH}.")
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as file:
            file.write(TEST_LOADER_CONTENT)
    except FileExistsError:
        return None
    return TEST_LOADER_PATH
