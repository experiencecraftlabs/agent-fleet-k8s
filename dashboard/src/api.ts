export type Agent = { name: string; state: string; task_id?: string; model?: string; ts?: string; since?: string };

export type FleetInfo = { environment: string; min_agents: number; max_agents: number };

export type Task = {
  task_id: string;
  status: string;
  agent?: string;
  output?: string;
  input?: string;
  error?: string;
  attempt?: string;
  seconds?: string;
  tokens_in?: string;
  tokens_out?: string;
  tool_calls?: string;
  tools_available?: string;
  submitted_at?: string;
  model?: string;
  model_name?: string;
  cost_usd?: number | null;
  decision?: string;
  agrees?: boolean | null;
  interaction_id?: string;
};

export type ModelInfo = {
  id: string;
  name: string;
  route: string;
  input_per_m: number | null;
  output_per_m: number | null;
  plus: string;
  minus: string;
  configured: boolean;
};

export type AgentStat = {
  agent: string;
  reviews: number;
  failed: number;
  tokens: number;
  cost_usd: number;
  avg_seconds: number;
  avg_tokens: number;
  avg_tool_calls: number;
};

export type FleetEvent = {
  id: string;
  type: string;
  agent: string;
  task_id: string;
  ts: number;
  data: Record<string, unknown>;
};

export type TaskDetail = Task & {
  events: FleetEvent[];
  approval: Approval | null;
  got: string;
  expected: { disposition: string; misses: string[]; type: string; difficulty: string } | null;
  interaction_id?: string;
};

export type Approval = {
  approval_id: string;
  status: string;
  interaction_id?: string;
  disposition?: string;
  qa_score?: string;
  notes?: string;
  requested_at?: string;
};

export type Summary = {
  filed: number;
  rejected: number;
  tasks: Record<string, number>;
  tokens: number;
  cost_usd: number;
  queue: { waiting: number; in_flight: number };
  approvals_pending: number;
};

export type Score = {
  total: number;
  scored: number;
  correct: number;
  unfinished: number;
  failed: number;
  failure_reasons: Record<string, number>;
  run?: string;
  started?: number;
  model_name: string;
  cost_usd: number;
  avg_seconds: number;
  by_difficulty: Record<string, { correct: number; total: number }>;
  wrong?: { task_id: string; interaction_id: string; expected: string; got: string; difficulty: string }[];
};

export class Unauthorized extends Error {}

export function makeClient(key: string) {
  const headers = { Authorization: `Bearer ${key}`, "Content-Type": "application/json" };

  async function call<T>(path: string, init?: RequestInit): Promise<T> {
    const res = await fetch(path, { ...init, headers });
    if (res.status === 401) throw new Unauthorized();
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      throw new Error(body.detail ?? `Request failed (${res.status})`);
    }
    return res.json() as Promise<T>;
  }

  return {
    agents: () => call<Agent[]>("/api/agents"),
    tasks: () => call<Task[]>("/api/tasks"),
    task: (id: string) => call<TaskDetail>(`/api/tasks/${encodeURIComponent(id)}`),
    summary: () => call<Summary>("/api/summary"),
    approvals: () => call<Approval[]>("/api/approvals"),
    submit: (input: string) => call<{ task_id: string }>("/api/tasks", { method: "POST", body: JSON.stringify({ input }) }),
    generate: (type: string, outcome: string) =>
      call<{ interaction_id: string; type: string; transcript: string }>("/api/generate", {
        method: "POST",
        body: JSON.stringify({ type, outcome }),
      }),
    info: () => call<FleetInfo>("/api/info"),
    models: () => call<{ current: string; models: ModelInfo[] }>("/api/models"),
    chooseModel: (id: string) => call<{ current: string }>("/api/models/current", { method: "POST", body: JSON.stringify({ id }) }),
    agentStats: () => call<AgentStat[]>("/api/agents/stats"),
    runs: () => call<Score[]>("/api/dataset/runs"),
    crash: (name: string) => call<{ status: string }>(`/api/agents/${encodeURIComponent(name)}/crash`, { method: "POST" }),
    reset: () => call<{ removed: number }>("/api/reset", { method: "POST" }),
    dataset: () => call<{ calls: number }>("/api/dataset"),
    score: () => call<Score>("/api/dataset/score"),
    queueSet: () => call<{ run: string; queued: number }>("/api/dataset/queue", { method: "POST", body: JSON.stringify({ rounds: 1 }) }),
    decide: (id: string, decision: "approve" | "reject") =>
      call<Approval>(`/api/approvals/${encodeURIComponent(id)}/${decision}`, { method: "POST" }),

    /** Follows the live event stream until the signal aborts. */
    async follow(onEvent: (e: FleetEvent) => void, signal: AbortSignal): Promise<void> {
      const res = await fetch("/api/events/stream", { headers, signal });
      if (res.status === 401) throw new Unauthorized();
      if (!res.ok || !res.body) throw new Error(`Event stream failed (${res.status})`);
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) return;
        buffer += decoder.decode(value, { stream: true });
        let cut: number;
        while ((cut = buffer.indexOf("\n\n")) >= 0) {
          const frame = buffer.slice(0, cut);
          buffer = buffer.slice(cut + 2);
          const line = frame.split("\n").find((l) => l.startsWith("data: "));
          if (line) onEvent(JSON.parse(line.slice(6)) as FleetEvent);
        }
      }
    },
  };
}

export type Client = ReturnType<typeof makeClient>;
