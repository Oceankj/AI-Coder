"""Execute JavaScript browser tests through a scoped Playwright Page API."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

from ai_coder.workspaces.preview import WorkspacePreviews

if TYPE_CHECKING:
    from playwright.async_api import Page

    from ai_coder.agents.tester import TestFile

BROWSER_TEST_SUFFIX = ".browser.test.mjs"
MAX_DOWNLOAD_BYTES = 1024 * 1024
STEP_TIMEOUT_MS = 3000

# Test source runs on a separate, offline Chromium page. Only this binding can
# reach the project page, and it accepts data and a fixed set of operations.
LOAD_TESTS = """source => {
    const cases = [];
    const test = (title, run) => {
        if (typeof title !== 'string' || !/^\\[[^\\]\\r\\n]+\\] +\\S/.test(title) || typeof run !== 'function') {
            throw new Error("Expected test('[criterion ID] description', function).");
        }
        cases.push({ title, run });
    };
    const equal = (a, b) => {
        if (Object.is(a, b)) return true;
        if (a === null || b === null || typeof a !== 'object' || typeof b !== 'object') return false;
        if (Array.isArray(a) !== Array.isArray(b)) return false;
        if (Array.isArray(a) && a.length !== b.length) return false;
        const keys = Object.keys(a);
        return keys.length === Object.keys(b).length && keys.every(key => Object.hasOwn(b, key) && equal(a[key], b[key]));
    };
    const assertEqual = (actual, expected) => {
        if (!equal(actual, expected)) {
            throw new Error('Expected ' + JSON.stringify(expected) + ', received ' + JSON.stringify(actual));
        }
    };
    const call = globalThis.testPageCall;
    new Function('test', 'assertEqual', '"use strict";\\n' + source)(test, assertEqual);
    if (!cases.length) throw new Error('The file registered no tests.');
    const page = Object.freeze({
        reload: () => call('reload'),
        downloadJSON: selector => call('downloadJSON', selector),
        locator: selector => ({
            click: () => call('click', selector),
            check: () => call('check', selector),
            fill: value => call('fill', selector, value),
            selectOption: value => call('selectOption', selector, value),
            textContent: () => call('textContent', selector),
            evaluateAll: (fn, arg = null) => call('evaluateAll', selector, fn.toString(), arg),
        }),
    });
    globalThis.runTest = async index => {
        try {
            await cases[index].run({ page });
            return null;
        } catch (error) {
            return String(error?.message ?? error).slice(0, 1000);
        }
    };
    return cases.map(({ title }) => title);
}"""


class BrowserCheckResult(BaseModel):
    criterion_id: str | None = Field(default=None, alias="criterionId")
    path: str
    outcome: Literal["passed", "failed", "not_run"]
    reason: str | None = None


async def run_browser_tests(
    project: Path, tests: list[TestFile], timeout_seconds: float,
) -> list[BrowserCheckResult]:
    try:
        from playwright.async_api import Error, async_playwright
    except ImportError:
        return [BrowserCheckResult(path=file.path, outcome="not_run", reason="Playwright is not installed.") for file in tests]

    previews = WorkspacePreviews(())
    results: list[BrowserCheckResult] = []
    pending = iter(tests)
    file = next(pending, None)
    try:
        url = previews.url_for(project.parent)
        if url is None:
            return [
                BrowserCheckResult(path=file.path, outcome="failed", reason="The project did not deliver a root index.html.")
                for file in tests
            ]
        async with asyncio.timeout(timeout_seconds), async_playwright() as playwright:
            chromium = playwright.chromium
            channel = "chromium" if Path(chromium.executable_path).is_file() else "chrome"
            browser = await chromium.launch(
                channel=channel, chromium_sandbox=True,
                args=["--force-webrtc-ip-handling-policy=disable_non_proxied_udp"],
            )
            try:
                while file is not None:
                    await _run_file(browser, url, file, results)
                    file = next(pending, None)
            finally:
                await browser.close()
    except TimeoutError:
        remaining = [file, *pending] if file is not None else []
        results.extend(BrowserCheckResult(path=item.path, outcome="failed", reason="Browser tests exceeded the check timeout.")
                       for item in remaining)
    except (Error, OSError):
        remaining = [file, *pending] if file is not None else []
        results.extend(BrowserCheckResult(path=item.path, outcome="not_run", reason="Could not start or finish the browser check.")
                       for item in remaining)
    finally:
        await asyncio.to_thread(previews.close)
    return results


async def _run_file(browser, url: str, file: TestFile, results: list[BrowserCheckResult]) -> None:
    from playwright.async_api import Error

    from ai_coder.agents.tester import TEST_TITLE

    controller = await browser.new_context(offline=True, service_workers="block")
    try:
        await controller.route("**/*", lambda route: route.abort())
        await controller.route_web_socket("**/*", lambda socket: socket.close())
        script = await controller.new_page()
        controller_url = "http://browser-test.invalid/"
        await script.route(
            controller_url,
            lambda route: route.fulfill(
                content_type="text/html",
                headers={"Content-Security-Policy": "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-eval'"},
                body="<!doctype html>",
            ),
            times=1,
        )
        await script.goto(controller_url)
        page = None

        async def call(source, operation, *args):
            if source["frame"] != script.main_frame or page is None:
                raise ValueError("No active browser test page.")
            return await _call_page(page, operation, *args)

        await script.expose_binding("testPageCall", call)
        try:
            titles = await script.evaluate(LOAD_TESTS, file.content)
            if [title[1:title.index("]")] for title in titles] != TEST_TITLE.findall(file.content):
                results.append(BrowserCheckResult(
                    path=file.path, outcome="failed", reason="The browser file did not register its declared tests.",
                ))
                return
        except Error as error:
            reason = str(error).splitlines()[0][:500]
            results.append(BrowserCheckResult(path=file.path, outcome="failed", reason=f"Browser test could not load: {reason}"))
            return

        for index, title in enumerate(titles):
            criterion = title[1:title.index("]")]
            context = await browser.new_context(accept_downloads=True, service_workers="block")
            try:
                async def project_requests_only(route):
                    if route.request.url.startswith(url) and route.request.method in {"GET", "HEAD"}:
                        await route.continue_()
                    else:
                        await route.abort()

                await context.route("**/*", project_requests_only)
                await context.route_web_socket("**/*", lambda socket: socket.close())
                page = await context.new_page()
                page.set_default_timeout(STEP_TIMEOUT_MS)
                await page.goto(url, timeout=STEP_TIMEOUT_MS)
                reason = await script.evaluate("index => globalThis.runTest(index)", index)
                results.append(BrowserCheckResult(
                    criterionId=criterion, path=file.path, outcome="passed" if reason is None else "failed", reason=reason,
                ))
            except Error as error:
                results.append(BrowserCheckResult(
                    criterionId=criterion, path=file.path, outcome="failed", reason=str(error).splitlines()[0][:500],
                ))
            finally:
                page = None
                await context.close()
    finally:
        await controller.close()


async def _call_page(page: Page, operation: str, selector: str | None = None, value=None, arg=None):
    if operation == "reload":
        await page.reload(timeout=STEP_TIMEOUT_MS)
        return None

    locator = page.locator(f"css={selector}")
    match operation:
        case "click":
            await locator.click()
        case "check":
            await locator.check()
        case "fill":
            await locator.fill(value)
        case "selectOption":
            return await locator.select_option(value)
        case "textContent":
            return await locator.text_content()
        case "evaluateAll":
            return await locator.evaluate_all(value, arg)
        case "downloadJSON":
            async with page.expect_download(timeout=STEP_TIMEOUT_MS) as event:
                await locator.click()
            download = await event.value
            path = await download.path()
            if path is None or path.stat().st_size > MAX_DOWNLOAD_BYTES:
                raise ValueError("The downloaded file is missing or larger than 1 MiB.")
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except (UnicodeError, ValueError):
                raise ValueError("The downloaded file did not contain valid JSON.") from None
            return {"filename": download.suggested_filename, "value": value}
        case _:
            raise ValueError("Unsupported browser test operation.")
