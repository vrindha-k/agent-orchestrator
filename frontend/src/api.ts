export type Event = {
  seq: number;
  kind: string;
  time: string;
  data: Record<string, unknown>;
};
export type Task = {
  id: string;
  agent: string;
  description: string;
  dependencies: string[];
  expected: string;
  retries: number;
  approval: boolean;
};
export type Workflow = {
  id: string;
  objective: string;
  status: string;
  created: string;
  options: Record<string, unknown>;
  result?: string | null;
  events?: Event[];
};
export type Agent = { description: string; tools: string[]; enabled: boolean };
export type Approval = {
  workflow?: string;
  workflow_id?: string;
  id?: string;
  data?: Record<string, unknown>;
  decision?: unknown;
  status?: string;
};
export type Memory = {
  id: string;
  content: string;
  category: string;
  created?: string;
  workflow?: string;
};
export const display = (s?: string) => (s ?? "pending").replaceAll("_", " ");
export const n = (x: unknown) => (typeof x === "number" ? x : 0);
export const when = (t: string) => new Date(t).toLocaleString();
export const isActive = (s: string) =>
  ["queued", "planning", "running", "retrying"].includes(s);
export async function request<T>(
  key: string,
  path: string,
  options: RequestInit = {},
): Promise<T> {
  const headers = new Headers(options.headers);
  headers.set("Authorization", "Bearer " + key);
  if (options.body && !(options.body instanceof FormData))
    headers.set("Content-Type", "application/json");
  const response = await fetch("/api" + path, { ...options, headers });
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(
      typeof error.detail === "string"
        ? error.detail
        : typeof error.error?.message === "string"
          ? error.error.message
          : "HTTP " + response.status,
    );
  }
  return response.status === 204 ? (undefined as T) : response.json();
}
export const json = (obj: unknown): RequestInit => ({
  method: "POST",
  body: JSON.stringify(obj),
});
export async function stream(
  key: string,
  id: string,
  signal: AbortSignal,
  onEvent: (event: Event) => void,
) {
  const response = await fetch("/api/workflows/" + id + "/stream", {
    signal,
    headers: { Authorization: "Bearer " + key },
  });
  if (!response.ok || !response.body) return;
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let pending = "";
  while (!signal.aborted) {
    const data = await reader.read();
    if (data.done) break;
    pending += data.value;
    const frames = pending.split(/\r?\n\r?\n/);
    pending = frames.pop() ?? "";
    for (const frame of frames) {
      const content = frame
        .split(/\r?\n/)
        .filter((x) => x.startsWith("data:"))
        .map((x) => x.slice(5).trim())
        .join("\n");
      if (content) {
        try {
          onEvent(JSON.parse(content) as Event);
        } catch {
          /* Skip heartbeat frames. */
        }
      }
    }
  }
}
