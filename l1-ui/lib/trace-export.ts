import type { RunTraceData } from "./api";
import { tokens, usage, type TraceStep } from "./run-trace";

// OTLP/HTTP JSON snapshot, deliberately metadata-only. Payloads remain in the console.
export function traceExport(data: RunTraceData, steps: TraceStep[]) {
  const randomId = (bytes: number) => Array.from(crypto.getRandomValues(new Uint8Array(bytes)), n => n.toString(16).padStart(2, "0")).join("");
  const hex = data.run.ID.replaceAll("-", "").toLowerCase();
  const traceId = /^[a-f0-9]{32}$/.test(hex) && !/^0+$/.test(hex) ? hex : randomId(16);
  const nanos = (ms: number) => String(Math.round(ms)) + "000000";
  const attributes = (values: Record<string, unknown>) => Object.entries(values)
    .filter(([,v]) => v !== null && v !== undefined && v !== "")
    .map(([key,v]) => ({ key, value: typeof v === "number" ? { intValue: String(v) } : { stringValue: String(v) } }));
  const root = randomId(8);
  const workers = new Map<string, string>();
  const turns = new Map<string, { id: string; parent: string; start: number; end: number; turn: string }>();
  const spans: object[] = [];
  const start = Math.min(...steps.map(s => s.start));
  const end = Math.max(...steps.map(s => s.end));
  spans.push({ traceId, spanId: root, name: "investigate ticket", kind: 1,
    startTimeUnixNano: nanos(start), endTimeUnixNano: nanos(end),
    attributes: attributes({ "chitragupta.run.id": data.run.ID, "chitragupta.run.status": data.run.ProcessStatus }),
    status: { code: data.run.ErrorMessage ? 2 : 0 } });
  for (const s of steps) {
    const task = s.events[0]?.TaskID;
    if (s.kind === "Worker" && task) workers.set(task, randomId(8));
  }
  for (const s of steps) {
    const event = s.events.at(-1);
    const task = event?.TaskID;
    const turn = event?.TurnID;
    const worker = task ? workers.get(task) : undefined;
    let parentSpanId = s.kind === "Worker" ? root : worker || root;
    if (task && turn && s.kind !== "Worker") {
      const key = task + "/" + turn;
      const group = turns.get(key) ?? { id: randomId(8), parent: parentSpanId, start: s.start, end: s.end, turn };
      group.start = Math.min(group.start, s.start);
      group.end = Math.max(group.end, s.end);
      turns.set(key, group);
      parentSpanId = group.id;
    }
    const u = usage(event);
    const count = tokens(event);
    const op = s.kind === "Worker" ? "invoke_agent" : s.kind === "Model" ? "chat" : s.kind === "Tool" ? "execute_tool" : undefined;
    const details = {
      "gen_ai.operation.name": op, "gen_ai.request.model": event?.Model,
      "gen_ai.agent.name": u.profile_name, "gen_ai.tool.name": s.kind === "Tool" ? event?.ToolName : undefined,
      "gen_ai.tool.call.id": event?.ToolCallID, "chitragupta.protocol": event?.Provider,
      "gen_ai.usage.input_tokens": count.input || undefined, "gen_ai.usage.output_tokens": count.output || undefined,
      "chitragupta.status": s.state, "chitragupta.task.id": task, "chitragupta.step.id": s.id,
      "chitragupta.request.id": event?.ApiRequestID, "chitragupta.action.id": s.action?.ID,
    };
    spans.push({ traceId, spanId: s.kind === "Worker" && worker ? worker : randomId(8), parentSpanId,
      name: op ? op + " " + s.name : s.name, kind: s.kind === "Model" || s.kind === "SQL" ? 3 : 1,
      startTimeUnixNano: nanos(s.start), endTimeUnixNano: nanos(s.end),
      status: { code: s.state === "Failed" || s.state === "Blocked" ? 2 : s.state === "OK" ? 1 : 0 },
      attributes: attributes(details) });
  }
  for (const group of turns.values()) spans.push({ traceId, spanId: group.id, parentSpanId: group.parent,
    name: "Turn " + group.turn, kind: 1, startTimeUnixNano: nanos(group.start), endTimeUnixNano: nanos(group.end) });
  return { resourceSpans: [{ resource: { attributes: attributes({ "service.name": "chitragupta.l2" }) },
    scopeSpans: [{ scope: { name: "chitragupta.console" }, spans }] }] };
}
