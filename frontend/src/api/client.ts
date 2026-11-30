// Author: Ching Kao
// Student ID: 85768427
import type {
  WorkspaceSummary,
  WorkspaceDetail,
  RunContext,
  RunSummary,
  RunDetail,
  RunEvents,
  TaskHandoff,
  ArtifactFile,
  FileContent,
  ApiErrorBody,
  ChatConfig,
  ChatProvider,
  GroqModel,
  ChatMessage,
  ChatReply,
  AICallRecord,
} from "../types";

export class ApiError extends Error {
  constructor(
    public status: number,
    public code: string,
    message: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}
/** No fixtures or mock branches: the same requests work against MSW and HTTP. */
export function createApiClient(baseUrl = "/api") {
  const base = baseUrl.replace(/\/$/, "");
  const workspacePath = (id: string) => `/workspaces/${encodeURIComponent(id)}`;
  const runPath = (context: RunContext) =>
    `${workspacePath(context.workspaceId)}/runs/${encodeURIComponent(context.runId)}`;
  async function request(path: string, {
    signal, body, method = body === undefined ? "GET" : "POST",
  }: { signal?: AbortSignal; body?: unknown; method?: "DELETE" | "GET" | "POST" } = {}) {
    const response = await fetch(`${base}${path}`, {
      signal,
      method,
      headers:
        body === undefined
          ? { Accept: "application/json" }
          : { Accept: "application/json", "Content-Type": "application/json" },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    });
    if (!response.ok) {
      const error = (await response
        .json()
        .catch(() => null)) as ApiErrorBody | null;
      throw new ApiError(
        response.status,
        error?.error?.code ?? "HTTP_ERROR",
        error?.error?.message ?? `API request failed (${response.status})`,
      );
    }
    return response;
  }
  async function json<T>(
    path: string,
    signal?: AbortSignal,
    body?: unknown,
  ): Promise<T> {
    const response = await request(path, { signal, body });
    if (!response.headers.get("content-type")?.includes("application/json"))
      throw new ApiError(
        response.status,
        "INVALID_RESPONSE",
        "The API did not return JSON. Check the backend URL and /api routes.",
      );
    return response.json() as Promise<T>;
  }
  return {
    aiCallRecords: (signal?: AbortSignal) => json<AICallRecord[]>("/llm/records", signal),
    chatConfig: (provider: ChatProvider = "gemini") => json<ChatConfig>(`/chat/config?provider=${provider}`),
    configureChat: (apiKey: string, provider?: Exclude<ChatProvider, "codex">) => json<ChatConfig>("/chat/config", undefined, { apiKey, provider }),
    setGroqModel: (model: GroqModel) => json<ChatConfig>("/chat/model", undefined, { model }),
    chat: (messages: ChatMessage[], signal?: AbortSignal, context?: Partial<RunContext> & { provider?: ChatProvider }) =>
      json<ChatReply>("/chat", signal, { messages, ...context }),
    listWorkspaces: (signal?: AbortSignal) =>
      json<WorkspaceSummary[]>("/workspaces", signal),
    createWorkspace: (name: string, signal?: AbortSignal) =>
      json<WorkspaceSummary>("/workspaces", signal, { name }),
    removeWorkspace: async (id: string) => {
      await request(workspacePath(id), { method: "DELETE" });
    },
    getWorkspace: (id: string, signal?: AbortSignal) =>
      json<WorkspaceDetail>(workspacePath(id), signal),
    listRuns: (id: string, signal?: AbortSignal) =>
      json<RunSummary[]>(`${workspacePath(id)}/runs`, signal),
    getRun: (context: RunContext, signal?: AbortSignal) =>
      json<RunDetail>(runPath(context), signal),
    stopRun: (context: RunContext) => json<RunDetail>(`${runPath(context)}/stop`, undefined, {}),
    getEvents: (context: RunContext, after = 0, signal?: AbortSignal) =>
      json<RunEvents>(`${runPath(context)}/events?after=${after}`, signal),
    listTaskHandoffs: (context: RunContext, signal?: AbortSignal) =>
      json<TaskHandoff[]>(`${runPath(context)}/tasks`, signal),
    listFiles: (workspaceId: string, signal?: AbortSignal) =>
      json<ArtifactFile[]>(`${workspacePath(workspaceId)}/files`, signal),
    getWorkspacePreview: (workspaceId: string, signal?: AbortSignal) =>
      json<{ url: string | null }>(`${workspacePath(workspaceId)}/preview`, signal),
    readFile: (workspaceId: string, path: string, signal?: AbortSignal) =>
      json<FileContent>(
        `${workspacePath(workspaceId)}/file?${new URLSearchParams({ path })}`,
        signal,
      ),
    download: async (context: RunContext, signal?: AbortSignal) => {
      const response = await request(`${runPath(context)}/download`, { signal });
      const disposition = response.headers.get("Content-Disposition") ?? "";
      const encodedName = /;\s*filename\*=utf-8''([^;]+)/i.exec(disposition)?.[1];
      const filename = encodedName
        ? decodeURIComponent(encodedName)
        : /;\s*filename="([^"]+)"/i.exec(disposition)?.[1];
      return { blob: await response.blob(), filename };
    },
  };
}
export const api = createApiClient(
  import.meta.env?.VITE_API_BASE_URL || "/api",
);
