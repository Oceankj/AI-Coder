"""The default files for a browser project without an existing entry page."""

from hashlib import sha256
from pathlib import Path

from ai_coder.workspaces.service import resolve_project_path


BROWSER_STARTER_FILES = {
    "styles.css": "/* Application styles. */\n",
    "app.js": "// Add application behavior in init; the starter page calls it with #app.\nexport function init(mount) {}\n",
    "index.html": """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>App</title>
  <link rel="stylesheet" href="./styles.css">
  <script type="module">
    import { init } from './app.js';
    init(document.getElementById('app'));
  </script>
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
TEST_HARNESS_CONTRACT_MARKER = "AI_CODER_TEST_HARNESS_CONTRACT"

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
let loadNumber = 0;
const PREVIOUS = Symbol("previousGlobals");
const OPTIONS = Symbol("loadOptions");
const CONTRACT_ERROR = "AI_CODER_TEST_HARNESS_CONTRACT";

/**
 * Load the app module into a fresh JSDOM document.
 *
 * @param {object} [options]
 * @param {string} [options.html] Page markup; defaults to a bare page with <main id="app">.
 * @param {string} [options.module] App module path, relative to the project root; defaults to "app.js".
 * @param {object} [options.storage] localStorage entries to seed before importing the app.
 * @returns {Promise<{dom, window, document, app}>} The JSDOM document, its window, and the imported module.
 */
async function loadApp({ html = DEFAULT_HTML, module: modulePath = "app.js", storage = {} } = {}) {
  const dom = new JSDOM(html, { url: "http://localhost/", pretendToBeVisual: true });
  const { window } = dom;
  for (const [key, value] of Object.entries(storage)) window.localStorage.setItem(key, value);
  const previous = {
    window: globalThis.window, document: globalThis.document,
    eventDescriptor: Object.getOwnPropertyDescriptor(globalThis, "Event"),
    storageDescriptor: Object.getOwnPropertyDescriptor(globalThis, "localStorage"),
  };
  globalThis.window = window;
  globalThis.document = window.document;
  Object.defineProperty(globalThis, "Event", { configurable: true, writable: true, value: window.Event });
  Object.defineProperty(globalThis, "localStorage", { configurable: true, writable: true, value: window.localStorage });
  try {
    const entry = path.resolve(modulePath);
    delete require.cache[entry];
    const url = pathToFileURL(entry);
    url.searchParams.set("load", String(++loadNumber));
    const module = await import(url.href);
    const app = new Proxy(module, {
      set() {
        throw new TypeError(`${CONTRACT_ERROR}: ES module exports cannot be replaced to spy on handlers; assert observable effects.`);
      },
    });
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
    loaded[OPTIONS] = { html, module: modulePath };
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
  if (previous.eventDescriptor) Object.defineProperty(globalThis, "Event", previous.eventDescriptor);
  else delete globalThis.Event;
  if (previous.storageDescriptor) Object.defineProperty(globalThis, "localStorage", previous.storageDescriptor);
  else delete globalThis.localStorage;
}

/** Close the JSDOM window and restore the previous Node globals. */
function closeApp(loaded) {
  if (!loaded || !loaded.dom || !loaded[PREVIOUS]) {
    throw new TypeError(`${CONTRACT_ERROR}: closeApp requires the complete object returned by loadApp.`);
  }
  loaded.dom.window.close();
  closeGlobals(loaded[PREVIOUS]);
}

/** Simulate a browser reload while retaining this page's localStorage. */
async function reloadApp(loaded) {
  const storage = {};
  const { localStorage } = loaded.window;
  for (let i = 0; i < localStorage.length; i++) {
    const key = localStorage.key(i);
    storage[key] = localStorage.getItem(key);
  }
  const options = loaded[OPTIONS];
  closeApp(loaded);
  return loadApp({ ...options, storage });
}

module.exports = { loadApp, closeApp, reloadApp };
'''


def seed_test_loader(project: Path) -> str | None:
    """Create the canonical DOM test loader if the project lacks one.

    Returns the path when created or upgraded. Preserve customized loaders.
    """
    path = project / TEST_LOADER_PATH
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"Test loader needs a regular file at {TEST_LOADER_PATH}.")
    path = resolve_project_path(project, TEST_LOADER_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("x", encoding="utf-8") as file:
            file.write(TEST_LOADER_CONTENT)
    except FileExistsError:
        # Upgrade only the byte-identical loader shipped in fdc8b39.
        if sha256(path.read_bytes()).hexdigest() != "472c3dc90d8d834c07064432b7b4068f0d584792029c6e94107b65de357da3ff":
            return None
        path.write_text(TEST_LOADER_CONTENT, encoding="utf-8")
    return TEST_LOADER_PATH
