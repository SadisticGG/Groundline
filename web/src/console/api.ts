import { refusal } from "../shared/follow";

export type Operator = { id: string; login: string; name: string; role: "agent" | "approver" };
export type State = "bot" | "waiting" | "human";
export type Conversation = {
  id: string;
  customer_id: string | null;
  channel: "api" | "web" | "telegram";
  state: State;
  operator_id: string | null;
  operator: string | null;
  replying: boolean;
  created_at: string;
};
export type Summary = Conversation & {
  last_text: string;
  last_role: Message["role"];
  last_at: string;
  pending_actions: number;
};
export type Citation = {
  number: number;
  kind: "document" | "tool";
  title: string;
  heading: string;
  quote: string;
};
export type Message = {
  id: number;
  role: "customer" | "assistant" | "operator";
  author: string | null;
  text: string;
  citations: Citation[];
  action_id: string | null;
  created_at: string;
};
export type ActionStatus =
  | "pending"
  | "approved"
  | "rejected"
  | "running"
  | "done"
  | "failed"
  | "unknown";
export type Action = {
  id: string;
  tool: string;
  arguments: Record<string, unknown>;
  preview: Record<string, unknown> | null;
  result: Record<string, unknown> | null;
  status: ActionStatus;
  error: string | null;
  created_at: string;
  events: { at: string; event: string; actor: string; detail: Record<string, unknown> }[];
};
export type Inbox = { version: string; conversations: Summary[] };
export type Thread = {
  version: string;
  conversation: Conversation;
  messages: Message[];
  actions: Action[];
};

export function get(path: string, signal?: AbortSignal): Promise<Response> {
  return fetch(`/v1/console${path}`, { signal: signal ?? null });
}

export async function change(path: string, body: object = {}, method = "POST"): Promise<Response> {
  const response = await fetch(`/v1/console${path}`, {
    method,
    headers: { "Content-Type": "application/json", "X-Groundline": "console" },
    body: JSON.stringify(body),
  });
  if (!response.ok) throw await refusal(response);
  return response;
}
