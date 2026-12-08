import { ChatDetail, ChatSummary, FileNode, ArtifactItem, RunStatusResponse } from "./chat";

export type ModelTier = "default" | "reasoning" | "fast";

export interface CreateChatRequest {
  title?: string;
}

export type CreateChatResponse = ChatSummary;

export type ListChatsResponse = ChatSummary[] | { chats: ChatSummary[] };

export type GetChatResponse = ChatDetail;

export interface CreateRunRequest {
  prompt: string;
  model_tier?: ModelTier;
}

export interface CreateRunResponse {
  run_id: string;
  chat_id: string;
  temporal_workflow_id: string;
  status: string;
  model_name: string;
  stream_url: string;
  created_at: string;
}

export interface UserInputRequest {
  action: "approve" | "reject" | "message";
  approval_id?: string | null;
  message?: string | null;
}

export interface UserInputResponse {
  status?: string;
  run_id?: string;
  accepted?: boolean;
}

export interface CancelRunResponse {
  status?: string;
  run_id?: string;
}

export interface FileTreeResponse {
  files?: FileNode[];
  tree?: FileNode[];
  entries?: FileNode[];
  items?: FileNode[];
  root?: FileNode;
  source?: string;
}

export interface FileContentResponse {
  path: string;
  content: string;
  encoding?: string;
  size_bytes?: number;
  mime_type?: string | null;
  read_only?: boolean;
  source?: string;
}

export interface UpdateFileContentRequest {
  path: string;
  content: string;
}

export interface UpdateFileContentResponse {
  path: string;
  status?: string;
  size_bytes?: number;
}

export type RunArtifactsResponse = ArtifactItem[] | { artifacts: ArtifactItem[] };

export type GetRunStatusResponse = RunStatusResponse;
