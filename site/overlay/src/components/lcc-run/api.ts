export interface Chapter {
  id: string;
  dir: string;
  title: string;
  verified: boolean;
  prompts: string[];
  observe: string[];
}

export interface Run {
  sid: string;
  chapter: string;
  status: "starting" | "running" | "stopped" | "closed";
  created: number;
  last_active: number;
}

export interface Block {
  type: string;
  text?: string;
  name?: string;
  id?: string;
  input?: unknown;
  tool_use_id?: string;
  content?: unknown;
  is_error?: boolean;
  [k: string]: unknown;
}

export interface Message {
  role: "user" | "assistant";
  content: string | Block[];
}

export interface Tool {
  name: string;
  description?: string;
  input_schema?: unknown;
}

export interface LlmCall {
  type: "llm_call";
  seq: number;
  ts: number;
  model: string;
  status: number;
  latency_ms: number;
  request: { system?: unknown; tools?: Tool[]; messages: Message[]; max_tokens?: number };
  response?: { content: Block[]; stop_reason?: string } | null;
  usage?: { input_tokens?: number; output_tokens?: number } | null;
  error?: unknown;
}

export interface OtherEvent {
  type: "run_start" | "run_restart" | "run_end" | string;
  seq: number;
  ts: number;
  [k: string]: unknown;
}

export type GatewayEvent = LlmCall | OtherEvent;

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

export async function api<T>(path: string, init?: RequestInit): Promise<T> {
  const r = await fetch(path, {
    ...init,
    headers: { "Content-Type": "application/json", ...(init?.headers || {}) },
    credentials: "same-origin",
  });
  if (!r.ok) {
    let msg = r.statusText;
    try {
      const j = await r.json();
      msg = j.detail || msg;
    } catch {
      /* not json */
    }
    throw new ApiError(r.status, msg);
  }
  const ct = r.headers.get("content-type") || "";
  return (ct.includes("json") ? r.json() : r.text()) as Promise<T>;
}
