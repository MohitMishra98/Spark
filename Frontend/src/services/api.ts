import {
  ArtifactItem,
  ChatDetail,
  ChatSummary,
  FileNode,
  RunStatusResponse,
} from "../types/chat";
import {
  CancelRunResponse,
  CreateChatRequest,
  CreateRunRequest,
  CreateRunResponse,
  FileContentResponse,
  FileTreeResponse,
  ListChatsResponse,
  RunArtifactsResponse,
  UpdateFileContentRequest,
  UpdateFileContentResponse,
  UserInputRequest,
  UserInputResponse,
} from "../types/api";
import { getAccessToken, refreshAccessToken } from "./auth";

export class ApiError extends Error {
  status: number;
  detail: string;

  constructor(status: number, detail: string) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
  }
}

async function apiFetch<T>(
  path: string,
  options: RequestInit = {},
  retryOn401 = true
): Promise<T> {
  const headers = new Headers(options.headers ?? {});
  if (!headers.has("Content-Type") && options.body && typeof options.body === "string") {
    headers.set("Content-Type", "application/json");
  }
  const token = getAccessToken();
  if (token && !headers.has("Authorization")) {
    headers.set("Authorization", `Bearer ${token}`);
  }

  const response = await fetch(path, {
    ...options,
    headers,
    credentials: "include",
  });

  if (response.status === 401 && retryOn401) {
    const refreshed = await refreshAccessToken();
    if (refreshed) {
      return apiFetch<T>(path, options, false);
    }
  }

  if (!response.ok) {
    let detail = `HTTP ${response.status}`;
    try {
      const errBody = (await response.json()) as { detail?: string; message?: string; error?: string };
      detail = errBody.detail ?? errBody.message ?? errBody.error ?? detail;
    } catch {
      const text = await response.text().catch(() => "");
      if (text) detail = text;
    }
    throw new ApiError(response.status, detail);
  }

  if (response.status === 204) {
    return undefined as T;
  }

  const text = await response.text();
  if (!text) {
    return undefined as T;
  }
  return JSON.parse(text) as T;
}

export async function listChats(): Promise<ChatSummary[]> {
  const res = await apiFetch<ListChatsResponse>("/api/chats");
  return Array.isArray(res) ? res : res.chats ?? [];
}

export async function createChat(payload: CreateChatRequest = {}): Promise<ChatSummary> {
  return apiFetch<ChatSummary>("/api/chats", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function getChat(chatId: string): Promise<ChatDetail> {
  return apiFetch<ChatDetail>(`/api/chats/${encodeURIComponent(chatId)}`);
}

export async function deleteChat(chatId: string): Promise<void> {
  await apiFetch<void>(`/api/chats/${encodeURIComponent(chatId)}`, {
    method: "DELETE",
  });
}

export async function createRun(
  chatId: string,
  payload: CreateRunRequest
): Promise<CreateRunResponse> {
  return apiFetch<CreateRunResponse>(`/api/chats/${encodeURIComponent(chatId)}/runs`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function getRunStatus(runId: string): Promise<RunStatusResponse> {
  return apiFetch<RunStatusResponse>(`/api/runs/${encodeURIComponent(runId)}`);
}

export async function sendRunInput(
  runId: string,
  payload: UserInputRequest
): Promise<UserInputResponse> {
  return apiFetch<UserInputResponse>(`/api/runs/${encodeURIComponent(runId)}/input`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function cancelRun(runId: string): Promise<CancelRunResponse> {
  return apiFetch<CancelRunResponse>(`/api/runs/${encodeURIComponent(runId)}/cancel`, {
    method: "POST",
  });
}

export function normalizeFileTree(raw: FileTreeResponse | FileNode[]): FileNode[] {
  if (Array.isArray(raw)) return raw;
  if (raw.files) return raw.files;
  if (raw.tree) return raw.tree;
  if (raw.entries) return raw.entries;
  if (raw.items) return raw.items;
  if (raw.root?.children) return raw.root.children;
  if (raw.root) return [raw.root];
  return [];
}

export async function getChatFiles(chatId: string, path = "."): Promise<FileNode[]> {
  const params = new URLSearchParams({ path });
  const res = await apiFetch<FileTreeResponse | FileNode[]>(
    `/api/chats/${encodeURIComponent(chatId)}/files?${params.toString()}`
  );
  return normalizeFileTree(res);
}

export async function getFileContent(
  chatId: string,
  filePath: string
): Promise<FileContentResponse> {
  const params = new URLSearchParams({ path: filePath });
  return apiFetch<FileContentResponse>(
    `/api/chats/${encodeURIComponent(chatId)}/files/content?${params.toString()}`
  );
}

export async function saveFileContent(
  chatId: string,
  payload: UpdateFileContentRequest
): Promise<UpdateFileContentResponse> {
  const params = new URLSearchParams({ path: payload.path });
  return apiFetch<UpdateFileContentResponse>(
    `/api/chats/${encodeURIComponent(chatId)}/files/content?${params.toString()}`,
    {
      method: "PUT",
      body: JSON.stringify({ content: payload.content }),
    }
  );
}

export async function getRunArtifacts(runId: string): Promise<ArtifactItem[]> {
  const res = await apiFetch<RunArtifactsResponse>(
    `/api/runs/${encodeURIComponent(runId)}/artifacts`
  );
  return Array.isArray(res) ? res : res.artifacts ?? [];
}
