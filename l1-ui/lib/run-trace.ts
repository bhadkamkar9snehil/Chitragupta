import type { RunTraceData, TraceRecord } from "./api";

type State = "OK" | "Failed" | "Blocked" | "Retry" | "Running" | "Incomplete" | "Recorded";
export type TraceStep = {
  id: string; name: string; kind: "Worker" | "Model" | "Tool" | "SQL" | "Decision" | "Run" | "System";
  start: number; end: number; state: State; events: TraceRecord[];
  action?: RunTraceData["actions"][number]; error?: string | null;
};
export function instant(text?: string | null) {
  if (!text) return 0;
  // SQL datetime columns hold IST, while the worker includes an explicit offset.
  return Date.parse(/[zZ]|[+-]\d\d:\d\d$/.test(text) ? text : text + "+05:30") || 0;
}
export function usage(event?: TraceRecord) {
  try { return (JSON.parse(event?.UsageJson || "{}") ?? {}) as Record<string, unknown>; }
  catch { return {}; }
}
export function tokens(event?: TraceRecord) {
  const u = usage(event);
  const input = Number(u.input_tokens ?? u.prompt_tokens) || 0;
  const output = Number(u.output_tokens ?? u.completion_tokens) || 0;
  return { input, output, total: Number(u.total_tokens) || input + output };
}
export const problem = (s: TraceStep) => ["Failed", "Blocked", "Retry", "Incomplete"].includes(s.state);
const label = (value: string) => value.replaceAll("_", " ").toLowerCase().replace(/^./, c => c.toUpperCase());
function status(value?: string | null, error?: string | null): State {
  if (error || /^(error|failed|failure|invalid|crashed|gave_up|timed_out|timeout|rejected)$/i.test(value ?? "")) return "Failed";
  if (/^blocked$/i.test(value ?? "")) return "Blocked";
  if (/^retry$/i.test(value ?? "")) return "Retry";
  if (/^(ok|done|completed|success|succeeded)$/i.test(value ?? "")) return "OK";
  return "Recorded";
}

export function timeline(data: RunTraceData): TraceStep[] {
  const { run } = data;
  const now = instant(data.sampledAt);
  const steps: TraceStep[] = [];
  const unfinished: State = run.IsActive ? "Running" : "Incomplete";
  const pending = new Map<string, TraceStep>();
  const seen = new Set<string>();
  const begin = instant(run.ClaimedOn);
  const finish = instant(run.CompletedOn);
  if (begin) steps.push({ id: "claim", name: "Ticket claimed", kind: "Run", state: "OK", start: begin, end: begin, events: [] });
  const starts = ["worker_start", "pre_api_request", "pre_tool_call"];
  const sorted = [...data.events].sort((a,b) => instant(a.EventOn) - instant(b.EventOn)
    || Number(starts.includes(b.EventType)) - Number(starts.includes(a.EventType)));
  for (const e of sorted) {
    if (seen.has(e.ID)) continue;
    seen.add(e.ID);
    const type = e.EventType;
    const at = instant(e.EventOn);
    const kind = type === "worker_start" || type === "worker_end" ? "Worker"
      : ["pre_api_request", "post_api_request", "api_request_error"].includes(type) ? "Model"
      : ["pre_tool_call", "post_tool_call"].includes(type) ? "Tool"
      : ["jev_system_one", "world_walk"].includes(type) ? "Decision" : "System";
    const key = kind === "Worker" ? e.TaskID || e.SessionID
      : kind === "Model" ? e.ApiRequestID : kind === "Tool" ? e.ToolCallID : null;
    const correlation = key && [kind, e.TaskID, e.SessionID, kind === "Worker" ? "" : e.TurnID, key].join("/");
    const start = starts.includes(type);
    const prior = !start && correlation ? pending.get(correlation) : undefined;
    const duration = Math.max(0, Number(e.DurationMs ?? usage(e).api_duration_ms) || 0);
    const name = kind === "Worker" ? label(String(usage(e).profile_name || "Worker session").replace(/^l2-(jev-)?/, "").replaceAll("-", " "))
      : kind === "Model" ? e.Model || "Model request"
      : kind === "Tool" ? label((e.ToolName || "Tool call").replace(/^(xstudio|kanban)_/, "")) : label(e.ToolName || type);
    let state = type === "api_request_error" ? "Failed" as const : status(e.Status, e.ErrorMessage);
    if (type === "post_tool_call" && e.ResultJson && state !== "Blocked") {
      try {
        const result = JSON.parse(e.ResultJson);
        if (result?.ok === false || result?.error) state = "Failed";
      } catch { /* Historical payloads may be partial. Keep the recorded status. */ }
    }
    if (type === "post_api_request" && state === "Recorded") state = "OK";
    if (prior && correlation) {
      prior.events.push(e);
      prior.end = Math.max(prior.start, at);
      prior.state = state;
      prior.error = e.ErrorMessage;
      pending.delete(correlation);
    } else {
      const step: TraceStep = { id: e.ID, name, kind, events: [e], state: start ? unfinished : state,
        start: start ? at : at - duration, end: start && run.IsActive ? Math.max(at, now) : at, error: e.ErrorMessage };
      if (start && correlation) pending.set(correlation, step);
      steps.push(step);
    }
  }
  for (const action of data.actions) {
    const start = instant(action.StartedOn);
    const end = instant(action.CompletedOn);
    const state = status(action.Status, action.ErrorMessage);
    steps.push({ id: "sql-" + action.ID, name: "#" + action.ActionNo + " " + (action.ObjectName || action.OperationName || action.ActionType),
      kind: "SQL", state: !end && state === "Recorded" ? unfinished : state, start, end: end || (run.IsActive ? now : start),
      events: [], action, error: action.ErrorMessage });
  }
  if (finish || run.ErrorMessage) steps.push({ id: "outcome", kind: "Run", name: label(run.ResponseType || run.ProcessStatus || "Run ended"),
    state: status(run.ProcessStatus, run.ErrorMessage), start: finish || steps.at(-1)?.end || now,
    end: finish || steps.at(-1)?.end || now, error: run.ErrorMessage, events: [] });
  return steps.sort((a,b) => a.start - b.start);
}
