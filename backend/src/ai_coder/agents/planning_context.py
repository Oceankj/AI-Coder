"""Build compact, read-only file evidence for an existing project's Planner."""

import posixpath
import re
from collections import defaultdict
from html.parser import HTMLParser
from pathlib import PurePosixPath
from typing import NotRequired, TypedDict
from urllib.parse import unquote, urlsplit

from ai_coder.mcp.tools.files import FileTools
from ai_coder.workspaces.checks import static_module_references

MAX_SAMPLED_FILES = 8
MAX_SAMPLE_CHARS = 1400
MAX_SCANNED_FILES = 128
MAX_SCAN_CHARS = 2_000_000
MODULE_SUFFIXES = {".js", ".mjs", ".cjs"}
TEXT_SUFFIXES = MODULE_SUFFIXES | {".html", ".htm", ".css", ".md", ".json", ".ts", ".jsx", ".tsx"}
ENTRY_FILES = {"README.md", "index.html", "app.js", "package.json"}
CODE_EVIDENCE = re.compile(
    r"\b(?:import|export|getElementById|querySelector|textContent|innerHTML)\b|\b(?:id|src|href)\s*="
)


class FileSnippet(TypedDict):
    startLine: int
    content: str


class PlannerFile(TypedDict):
    path: str
    referencedBy: NotRequired[list[str]]
    snippets: NotRequired[list[FileSnippet]]


class _HtmlReferences(HTMLParser):
    def __init__(self):
        super().__init__()
        self.paths = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "script" and values.get("src"):
            self.paths.append(values["src"])
        if tag == "link" and "stylesheet" in (values.get("rel") or "").lower().split() and values.get("href"):
            self.paths.append(values["href"])


async def planner_files(files: FileTools, paths: list[str], request: str) -> list[PlannerFile]:
    """Keep every inventoried path, with snippets and incoming references on selected files."""
    terms = set(re.findall(r"[^\W_]{3,}", request.casefold()))

    def priority(name):
        matches = terms.intersection(re.findall(r"[^\W_]+", name.casefold()))
        return -len(matches), name not in ENTRY_FILES, name

    candidates = []
    for name in paths:
        path = PurePosixPath(name)
        if any(part.startswith(".") for part in path.parts) or path.name in {"package-lock.json", "npm-shrinkwrap.json"}:
            continue
        if path.suffix.lower() in TEXT_SUFFIXES:
            candidates.append(name)
    candidates.sort(key=priority)

    sources = {}
    remaining = MAX_SCAN_CHARS
    for name in candidates[:MAX_SCANNED_FILES]:
        try:
            source = files.read_file(name)
        except (OSError, ValueError):
            continue
        if len(source) > remaining:
            continue
        sources[name] = source
        remaining -= len(source)

    local_paths = set(paths)
    raw_references = await static_module_references(files.scope.project_dir.resolve(), {
        name: source for name, source in sources.items() if PurePosixPath(name).suffix.lower() in MODULE_SUFFIXES
    })
    for name, source in sources.items():
        if PurePosixPath(name).suffix.lower() in {".html", ".htm"}:
            parser = _HtmlReferences()
            parser.feed(source)
            raw_references[name] = parser.paths

    incoming = defaultdict(set)
    neighbors = set()
    anchors = set(list(sources)[:MAX_SAMPLED_FILES // 2])
    for owner, refs in raw_references.items():
        for ref in refs:
            target = _resolve_reference(owner, ref)
            if target in local_paths and target != owner:
                incoming[target].add(owner)
                if owner in anchors or target in anchors:
                    neighbors.update((owner, target))

    selected = sorted(sources, key=lambda name: (name not in anchors, name not in neighbors, priority(name)))
    evidence = set(selected[:MAX_SAMPLED_FILES])
    result = []
    for path in paths:
        item: PlannerFile = {"path": path}
        if path in evidence:
            if refs := incoming[path]:
                item["referencedBy"] = sorted(refs, key=priority)[:MAX_SAMPLED_FILES]
            if snippets := _snippets(sources[path], terms):
                item["snippets"] = snippets
        result.append(item)
    return result


def _resolve_reference(owner: str, reference: str) -> str | None:
    try:
        url = urlsplit(reference)
    except ValueError:
        return None
    if url.scheme or url.netloc or not url.path:
        return None
    path = unquote(url.path)
    base = "" if path.startswith("/") else posixpath.dirname(owner)
    return posixpath.normpath(posixpath.join(base, path.lstrip("/")))


def _snippets(source: str, terms: set[str]) -> list[FileSnippet]:
    if not source:
        return []
    if len(source) <= MAX_SAMPLE_CHARS:
        return [{"startLine": 1, "content": source}]

    lines = source.splitlines(keepends=True)

    def priority(index):
        line = lines[index]
        matches = terms.intersection(re.findall(r"[^\W_]+", line.casefold()))
        return -len(matches), not CODE_EVIDENCE.search(line), index

    remaining = MAX_SAMPLE_CHARS
    snippets: list[FileSnippet] = []
    covered = set()
    for index in sorted(range(len(lines)), key=priority):
        window = range(max(0, index - 1), min(len(lines), index + 3))
        if covered.intersection(window):
            continue
        content = "".join(lines[i] for i in window)
        if len(content) > remaining:
            window = range(index, index + 1)
            content = lines[index][:remaining]
        if content.strip():
            snippets.append({"startLine": window.start + 1, "content": content})
            covered.update(window)
            remaining -= len(content)
        if not remaining or len(snippets) == 4:
            break
    return sorted(snippets, key=lambda snippet: snippet["startLine"])
