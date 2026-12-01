// Author: Ching Kao
// Student ID: 85768427
import { test, expect } from "@playwright/test";
import { setupServer } from "msw/node";
import { http, HttpResponse, delay } from "msw";
import { unzipSync, strFromU8 } from "fflate";
import { createHandlers } from "../src/mocks/handlers";
import { createApiClient } from "../src/api/client";
const base = "http://canvas-api.test/api";
const server = setupServer();
const api = createApiClient(base);
test.beforeAll(() => server.listen({ onUnhandledRequest: "error" }));
test.beforeEach(() =>
  server.resetHandlers(
    ...createHandlers({
      fixtures: {
        "Alpha 混音": {
          "docs/hello world.md": "# Hello",
          "index.html": "<h1>Alpha</h1>",
        },
        beta: { "README.md": "# Beta" },
      },
      baseUrl: base,
      latencyMs: 0,
    }),
  ),
);
test.afterAll(() => server.close());

test("chat mocks require a real backend instead of retaining keys or inventing replies", async () => {
  expect(await api.aiCallRecords()).toEqual([]);
  expect(await api.chatConfig()).toMatchObject({ configured: false });
  await expect(api.chatConfig("codex")).rejects.toMatchObject({
    status: 503, code: "CHAT_REQUIRES_BACKEND",
  });
  await expect(api.configureChat("test-only-key")).rejects.toMatchObject({
    status: 503, code: "CHAT_REQUIRES_BACKEND",
  });
  await expect(api.chat([{ role: "user", content: "Hello" }])).rejects.toMatchObject({
    status: 503, code: "CHAT_REQUIRES_BACKEND",
  });
  expect(await api.chatConfig()).toMatchObject({ configured: false });
});

test("workspace creation persists through the read routes", async () => {
  const before = await api.listWorkspaces();
  const workspace = await api.createWorkspace("New project");
  expect((await api.listWorkspaces()).length).toBe(before.length + 1);
  expect(await api.getWorkspace(workspace.id)).toMatchObject(workspace);
  expect(await api.listRuns(workspace.id)).toEqual([]);
});

test("file content, metadata, and downloaded archive agree", async () => {
  const [workspace] = await api.listWorkspaces();
  const [run] = await api.listRuns(workspace.id);
  const context = { workspaceId: workspace.id, runId: run.id };
  const files = await api.listFiles(workspace.id);
  const file = await api.readFile(workspace.id, "docs/hello world.md");
  expect(file).toMatchObject({
    path: "docs/hello world.md",
    content: "# Hello",
    encoding: "utf-8",
    size: 7,
  });
  expect(files.find((item) => item.path === file.path)?.size).toBe(file.size);
  const { blob: zip, filename } = await api.download(context);
  expect(filename).toBe("Alpha 混音.zip");
  expect(zip.type).toBe("application/zip");
  const unpacked = unzipSync(new Uint8Array(await zip.arrayBuffer()));
  expect(strFromU8(unpacked[file.path])).toBe(file.content);
});

test("rejects missing workspaces, traversal, missing files, and invalid input", async () => {
  const [a] = await api.listWorkspaces();
  const [run] = await api.listRuns(a.id);
  const context = { workspaceId: a.id, runId: run.id };
  await expect(
    api.listFiles("missing-workspace"),
  ).rejects.toMatchObject({ status: 404 });
  for (const path of [
    "../secret",
    "/etc/passwd",
    "C:/secret",
    "docs/../secret",
    "docs\\secret",
  ]) {
    await expect(api.readFile(a.id, path)).rejects.toMatchObject({
      status: 400,
      code: "INVALID_PATH",
    });
  }
  await expect(api.readFile(a.id, "missing.md")).rejects.toMatchObject({
    status: 404,
  });
  await expect(api.createWorkspace("  ")).rejects.toMatchObject({
    status: 400,
  });
  await expect(api.getEvents(context, -1)).rejects.toMatchObject({
    status: 400,
  });
});

test("client propagates aborts, server errors, and invalid backend responses", async () => {
  server.use(
    http.get(`${base}/workspaces`, async () => {
      await delay(100);
      return HttpResponse.json([]);
    }),
  );
  const controller = new AbortController();
  const pending = api.listWorkspaces(controller.signal);
  controller.abort();
  await expect(pending).rejects.toMatchObject({ name: "AbortError" });
  server.use(
    http.get(`${base}/workspaces`, () =>
      HttpResponse.json(
        { error: { code: "UNAVAILABLE", message: "Try later" } },
        { status: 503 },
      ),
    ),
  );
  await expect(api.listWorkspaces()).rejects.toMatchObject({
    status: 503,
    message: "Try later",
  });
  server.use(
    http.get(`${base}/workspaces`, () =>
      HttpResponse.html("<html>Vite fallback</html>"),
    ),
  );
  await expect(api.listWorkspaces()).rejects.toMatchObject({
    code: "INVALID_RESPONSE",
  });
});
