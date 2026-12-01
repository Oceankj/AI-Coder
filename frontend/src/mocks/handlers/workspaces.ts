// Author: Ching Kao
// Student ID: 85768427
import { http, HttpResponse, delay } from "msw";
import { apiError, notFound, type HandlerOptions } from "./shared";

export function createWorkspaceHandlers({ store, baseUrl, latencyMs }: HandlerOptions) {
  return [
    http.get(`${baseUrl}/workspaces`, async () => {
      await delay(latencyMs);
      return HttpResponse.json(
        [...store.values()].map(({ detail: { id, name } }) => ({ id, name })),
      );
    }),
    http.post(`${baseUrl}/workspaces`, async ({ request }) => {
      const body = (await request.json().catch(() => null)) as {
        name?: unknown;
      } | null;
      if (typeof body?.name !== "string" || !body.name.trim())
        return apiError(400, "INVALID_INPUT", "name must be a nonempty string.");
      const id = crypto.randomUUID();
      const name = body.name.trim();
      store.set(id, {
        detail: {
          id,
          name,
          rootPath: `workspaces/${id}`,
          createdAt: new Date().toISOString(),
        },
        runs: [],
        files: {},
      });
      return HttpResponse.json({ id, name }, { status: 201 });
    }),
    http.get(`${baseUrl}/workspaces/:workspaceId`, async ({ params }) => {
      await delay(latencyMs);
      const workspace = store.get(String(params.workspaceId));
      return workspace ? HttpResponse.json(workspace.detail) : notFound();
    }),
    http.delete(`${baseUrl}/workspaces/:workspaceId`, ({ params }) => {
      const id = String(params.workspaceId);
      const workspace = store.get(id);
      if (!workspace) return notFound();
      if (workspace.runs.some(({ detail }) => detail.status === "queued" || detail.status === "running"))
        return apiError(409, "WORKSPACE_BUSY", "Stop generation before removing this workspace.");
      store.delete(id);
      return new HttpResponse(null, { status: 204 });
    }),
  ];
}
