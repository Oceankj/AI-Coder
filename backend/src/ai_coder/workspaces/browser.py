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


def has_unimplemented_browser_entry(project: Path) -> bool:
    entry = project / "app.js"
    return (not entry.is_symlink() and entry.is_file()
            and entry.read_bytes() == BROWSER_STARTER_FILES["app.js"].encode("utf-8"))
