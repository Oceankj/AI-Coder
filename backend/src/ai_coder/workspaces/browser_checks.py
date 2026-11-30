"""Run structured stylesheet and computed-style checks in isolated headless Chrome."""

import asyncio
from datetime import datetime, timezone
from functools import partial
from typing import Annotated, NamedTuple
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ai_coder.models import format_timestamp
from ai_coder.structured_types import NonBlankText, nonempty_array, require_one_field
from ai_coder.workspaces.preview import PROJECT_CONTENT_POLICY, public_project_asset
from ai_coder.workspaces.service import validate_relative_path

BROWSER_CHECK_COMMAND = "Headless Chrome checks"
CHECK_ORIGIN = "http://workspace.test"
CHECK_TIMEOUT_SECONDS = 30


class BrowserObservation(NamedTuple):
    passed: bool
    message: str
    missing_selector: str | None = None


class ComputedStyleCheck(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    selector: NonBlankText = Field(description="CSS selector for an element on index.html.")
    property: NonBlankText = Field(description="CSS property in kebab-case, such as white-space.")
    allowedValues: list[NonBlankText] = Field(min_length=1, description="Accepted computed values. Allow equivalent layouts.")


class BrowserChecks(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra=partial(
        require_one_field, stylesheets=nonempty_array, computedStyles=nonempty_array,
    ))

    stylesheets: list[Annotated[str, Field(pattern=r"\.css$")]] = Field(
        default_factory=list, description="Local .css files index.html must load.",
    )
    computedStyles: list[ComputedStyleCheck] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_checks(self):
        if not (self.stylesheets or self.computedStyles):
            raise ValueError("Supply at least one browser check or omit browserChecks.")
        for path in self.stylesheets:
            validate_relative_path(path)
        return self


_OBSERVE_STYLES = """
({ stylesheets, computedStyles }) => {
  const loaded = new Set([...document.styleSheets].map(sheet => sheet.href));
  return {
    stylesheets: stylesheets.map(path => {
      const url = new URL("/" + path, location.href);
      return [...loaded].some(href => href && new URL(href).origin === url.origin &&
        new URL(href).pathname === url.pathname);
    }),
    computed: computedStyles.map(({ selector, property }) => {
      try {
        const element = document.querySelector(selector);
        return { value: element ? getComputedStyle(element).getPropertyValue(property).trim() : null };
      } catch {
        return { invalidSelector: true };
      }
    }),
  };
}
"""


async def run_browser_checks(storage, context, plans):
    started_at = format_timestamp(datetime.now(timezone.utc))
    passed = failed = 0
    timed_out = False
    missing_selectors = []
    try:
        async with asyncio.timeout(CHECK_TIMEOUT_SECONDS):
            observations = await _observe(storage.project_dir(context), plans)
        rows = []
        for ok, message, missing_selector in observations:
            passed += int(ok)
            failed += int(not ok)
            rows.append(f"{'ok' if ok else 'not ok'} - {message}")
            if missing_selector:
                missing_selectors.append(missing_selector)
        exit_code, log = int(bool(failed)), "\n".join(rows)
    except TimeoutError:
        exit_code, timed_out, log = None, True, "Headless Chrome checks timed out."
    except BrowserCheckUnavailable as error:
        exit_code, log = None, str(error)
    return storage.append_check_execution(
        context, command=BROWSER_CHECK_COMMAND, exit_code=exit_code, timed_out=timed_out,
        passed=passed, failed=failed, log=log, started_at=started_at,
        missing_selectors=list(dict.fromkeys(missing_selectors)),
    )


class BrowserCheckUnavailable(Exception):
    """Browser verification could not produce reliable test evidence."""


async def _observe(project, plans):
    try:
        from playwright.async_api import Error, async_playwright
    except ImportError:
        raise BrowserCheckUnavailable("Install the backend dependencies to enable headless checks.") from None

    async def serve(route):
        url = urlsplit(route.request.url)
        if f"{url.scheme}://{url.netloc}" != CHECK_ORIGIN or route.request.method not in {"GET", "HEAD"}:
            await route.abort()
            return
        try:
            name = unquote(url.path.removeprefix("/"), errors="strict") or "index.html"
            asset, media_type = public_project_asset(project, name)
        except (ValueError, OSError, RuntimeError):
            await route.fulfill(status=404, body="")
            return
        await route.fulfill(
            path=asset if route.request.method == "GET" else None, content_type=media_type,
            headers={"Content-Security-Policy": PROJECT_CONTENT_POLICY + "frame-ancestors 'none'"},
            body="" if route.request.method == "HEAD" else None,
        )

    async def reject_socket(socket):
        await socket.close()

    try:
        async with async_playwright() as playwright:
            try:
                browser = await playwright.chromium.launch(channel="chrome", headless=True, chromium_sandbox=True)
            except Error:
                try:
                    browser = await playwright.chromium.launch(headless=True, chromium_sandbox=True)
                except Error:
                    raise BrowserCheckUnavailable("Headless Chrome is unavailable. Install Chrome or Playwright Chromium.") from None
            async with browser:
                isolated = await browser.new_context(offline=True, service_workers="block", accept_downloads=False)
                await isolated.route("**/*", serve)
                await isolated.route_web_socket("**/*", reject_socket)
                page = await isolated.new_page()
                response = await page.goto(CHECK_ORIGIN, wait_until="load", timeout=CHECK_TIMEOUT_SECONDS * 1000)
                if response is None or not response.ok:
                    return [BrowserObservation(False, "Browser entry page index.html could not be loaded.")]
                return await _read_observations(page, plans)
    except Error:
        raise BrowserCheckUnavailable("Headless Chrome could not finish loading or inspect the workspace page.") from None


async def _read_observations(page, plans):
    results = []
    for plan in plans:
        observed = await page.evaluate(_OBSERVE_STYLES, plan.model_dump())
        for path, loaded in zip(plan.stylesheets, observed["stylesheets"], strict=True):
            results.append(BrowserObservation(loaded, f"Stylesheet {path} {'loaded' if loaded else 'did not load'}."))
        for check, result in zip(plan.computedStyles, observed["computed"], strict=True):
            if result.get("invalidSelector"):
                raise BrowserCheckUnavailable(f"Browser plan contains an invalid CSS selector: {check.selector!r}.")
            value = result["value"]
            if value is None:
                results.append(BrowserObservation(False, f"Selector {check.selector!r} matched no elements.", check.selector))
                continue
            expected = ", ".join(map(repr, check.allowedValues))
            results.append(BrowserObservation(
                value in check.allowedValues, f"{check.selector} {check.property}: expected {expected}, observed {value!r}.",
            ))
    return results
