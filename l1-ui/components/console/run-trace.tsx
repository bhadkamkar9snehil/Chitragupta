"use client";

import { Fragment, useEffect, useMemo, useState } from "react";
import { Activity, Bot, CheckCircle2, CircleAlert, Copy, Database, Download, GitBranch, Pause, Play, RefreshCw, Wrench, X } from "lucide-react";
import { toast } from "sonner";
import { ops, type RunTraceData } from "@/lib/api";
import { instant, problem, timeline, tokens, usage, type TraceStep } from "@/lib/run-trace";
import { traceExport } from "@/lib/trace-export";
import { cn } from "@/lib/utils";
import { Button } from "@/components/ui/button";
import { SearchInput, Skeleton } from "@/components/ui/primitives";
import { ms } from "@/components/ui/viz";
import { Json } from "./live";

const icons = { Run: Activity, Tool: Wrench, Model: Bot, Worker: Bot, Decision: GitBranch, System: Activity, SQL: Database };
const clock = new Intl.DateTimeFormat("en-GB", { timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit", second: "2-digit", fractionalSecondDigits: 3 });
const elapsed = (s: TraceStep) => Math.max(0, s.end - s.start);
const eventOf = (s: TraceStep) => s.events.at(-1);
const number = (n: number) => n.toLocaleString("en-IN");

function download(data: RunTraceData, steps: TraceStep[]) {
  const href = URL.createObjectURL(new Blob([JSON.stringify(traceExport(data, steps), null, 2)], { type: "application/json" }));
  const a = document.createElement("a");
  a.href = href;
  a.download = "trace-" + data.run.ID + ".otlp.json";
  a.click();
  setTimeout(() => URL.revokeObjectURL(href), 1000);
}

function Inspector({ step, close }: { step: TraceStep; close: () => void }) {
  const e = eventOf(step);
  const u = usage(e);
  const t = tokens(e);
  const sql = step.action;
  const args = step.events.find(v => v.ArgsJson)?.ArgsJson;
  const pairs = [
    ["Started · IST", clock.format(step.start)], ["Duration", ms(elapsed(step))],
    ["Turn", e?.TurnID], ["Provider", e?.Provider],
    ["Input tokens", t.input || null], ["Output tokens", t.output || null],
    ["First token", typeof u.ttft_ms === "number" ? ms(u.ttft_ms) : null],
    ["Finish reason", u.finish_reason], ["Messages removed", u.history_messages_dropped],
    ["Database", sql?.DatabaseName], ["Rows", sql?.RowsAffected],
  ].filter(([,v]) => v != null && v !== "");
  return <aside aria-label="Step inspector" className="trace-inspector min-w-0 space-y-4 bg-surface p-4 text-xs">
    <div className="flex items-start justify-between gap-2">
      <div className="min-w-0">
        <div className="mb-1 flex gap-2 text-muted-foreground">{step.kind}<span className={problem(step) ? "text-destructive" : "text-signal"}>{step.state}</span></div>
        <h3 className="break-all text-sm font-semibold">{step.name}</h3>
      </div>
      <Button size="icon-sm" variant="ghost" aria-label="Close step inspector" onClick={close}><X /></Button>
    </div>
    {step.error && <p className="break-words rounded-lg bg-destructive-soft p-3 text-destructive">{step.error}</p>}
    {(step.events.some(v => v.Truncated) || sql?.Truncated) && <p className="text-warning">Payload shortened. Check the source audit record for the remaining data.</p>}
    {sql?.Purpose && <p className="leading-relaxed">{sql.Purpose}</p>}
    <dl className="space-y-2">{pairs.map(([k,v]) => <div key={String(k)} className="flex justify-between gap-4">
      <dt className="shrink-0 text-muted-foreground">{String(k)}</dt><dd className="min-w-0 break-all text-right font-mono">{String(v)}</dd>
    </div>)}</dl>
    {(args || e?.ResultJson || sql?.SqlText) && <details>
      <summary className="cursor-pointer font-medium">{sql ? "SQL query" : "Inputs and results"}</summary>
      {args && <Json label="Input" text={args} />}
      {e?.ResultJson && <Json label="Result" text={e.ResultJson} />}
      {sql?.SqlText && <pre className="scrollbar-thin overflow-auto whitespace-pre-wrap break-all rounded-lg border bg-background p-3">{sql.SqlText}</pre>}
    </details>}
    <details className="border-t pt-3">
      <summary className="cursor-pointer font-medium">Technical details and IDs</summary>
      <pre className="mt-2 whitespace-pre-wrap break-all font-mono text-2xs">{JSON.stringify(sql ?? (step.events.length ? step.events : step), null, 2)}</pre>
    </details>
  </aside>;
}

export function RunTrace({ id, active }: { id: string; active: boolean }) {
  const [data, setData] = useState<RunTraceData>();
  const [error, setError] = useState("");
  const [follow, setFollow] = useState(active);
  const [revision, setRevision] = useState(0);
  const [picked, setPicked] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState("All");
  const [busy, setBusy] = useState(true);
  useEffect(() => {
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    async function load() {
      try {
        const result = await ops.trace(id);
        if (stopped) return;
        setData(result);
        setError("");
        if (!result.run.IsActive && !result.events.some(e => e.Pending)) {
          setFollow(false);
          return;
        }
      } catch (exc) {
        if (!stopped) setError(exc instanceof Error ? exc.message : "Unable to load trace.");
      } finally {
        if (!stopped) setBusy(false);
      }
      if (follow && !stopped) timer = setTimeout(load, 4000);
    }
    void load();
    return () => { stopped = true; clearTimeout(timer); };
  }, [id, follow, revision]);

  const steps = useMemo(() => data ? timeline(data) : [], [data]);
  const issues = steps.filter(problem);
  const categories = ["All", "Problems", ...new Set(steps.map(s => s.kind))];
  const matches = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return needle ? steps.filter(s => JSON.stringify(s).toLowerCase().includes(needle)) : steps;
  }, [steps, query]);
  const visible = matches.filter(s => filter === "All" || (filter === "Problems" ? problem(s) : filter === s.kind));
  const selected = visible.find(s => s.id === picked);
  const total = steps.filter(s => s.kind === "Model").reduce((sum,s) => sum + tokens(eventOf(s)).total, 0);
  const pending = data?.events.filter(e => e.Pending).length ?? 0;
  const start = steps[0]?.start ?? 0;
  const range = Math.max(1, ...steps.map(s => s.end - start));
  const refresh = () => { setBusy(true); setRevision(v => v + 1); };
  const detail = selected && <Inspector key={selected.id} step={selected} close={() => setPicked(null)} />;
  const copy = async () => {
    try { await navigator.clipboard.writeText(id); toast.success("Run ID copied"); }
    catch { toast.error("Clipboard unavailable. Select the run ID to copy it."); }
  };
  if (busy && !data) return <div className="space-y-3 p-4" role="status" aria-label="Loading trace"><Skeleton className="h-16" /><Skeleton className="h-64" /></div>;
  return <section aria-label="Agent trace" className="trace-root min-w-0">
    <div className="flex flex-wrap items-center justify-between gap-3 border-b bg-surface px-4 py-3">
      <div className="min-w-0">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm font-semibold tabular-nums">
          <span>{number(steps.length)} steps</span>
          {steps.length > 0 && <span>{ms(range)}</span>}
          <span>{total ? number(total) + " tokens" : "Tokens unavailable"}</span>
          {issues.length > 0 && <button className="inline-flex items-center gap-1 text-destructive hover:underline" onClick={() => { setQuery(""); setFilter("Problems"); setPicked(issues[0].id); }}><CircleAlert className="size-4" />{issues.length} {issues.length === 1 ? "problem" : "problems"}</button>}
        </div>
        <div className="mt-1 flex items-center gap-1 text-xs text-muted-foreground">
          <button type="button" className="inline-flex items-center gap-1.5 py-1 hover:text-foreground" aria-label="Copy run ID" onClick={copy}><Copy className="size-3.5" />Copy reference</button>
        </div>
      </div>
      <div className="flex flex-wrap items-center gap-1.5">
        {data && <span className="mr-1 text-xs tabular-nums text-muted-foreground">{pending ? pending + " pending sync" : "Updated " + clock.format(instant(data.sampledAt)).slice(0,8) + " IST"}</span>}
        {(data?.run.IsActive || pending > 0) && <Button size="sm" variant="outline" onClick={() => setFollow(!follow)}>{follow ? <Pause /> : <Play />}{follow ? "Pause" : "Follow"}</Button>}
        <Button size="icon-sm" variant="outline" aria-label="Refresh trace" disabled={busy} onClick={refresh}><RefreshCw /></Button>
        <Button size="sm" variant="outline" disabled={!steps.length} onClick={() => data && download(data, steps)}><Download />Export OTLP</Button>
      </div>
    </div>
    {error && <p role="alert" className="bg-destructive-soft px-4 py-3 text-sm text-destructive">{error} {data && "Showing the last successful snapshot."}</p>}
    {data?.warning && <p role="status" className="border-b px-4 py-2 text-xs text-warning">{data.warning}</p>}
    {data && <div className="trace-layout" data-open={!!selected}>
      <div className="min-w-0">
        <div className="space-y-2 border-b bg-surface p-3">
          <SearchInput aria-label="Search trace" placeholder="Search steps and results" value={query} onChange={e => setQuery(e.target.value)} />
          <div className="flex flex-wrap gap-1" role="group" aria-label="Filter steps">
            {categories.map(kind => <button key={kind} aria-pressed={filter === kind} onClick={() => setFilter(kind)}
              className={cn("rounded-md px-2 py-1.5 text-xs text-muted-foreground hover:bg-surface-2", filter === kind && "bg-surface-3 font-semibold text-foreground")}>{kind}</button>)}
          </div>
        </div>
        <div className="trace-row trace-axis bg-canvas text-2xs text-muted-foreground">
          <span>Steps · {visible.length}</span><span className="trace-track flex justify-between tabular-nums"><span>0 s</span><span>{ms(range)}</span></span><span className="text-right">Duration</span>
        </div>
        {!visible.length && <div className="p-6 text-center text-sm text-muted-foreground">{steps.length ? "No matching steps." : "No events recorded for this run."}</div>}
        {visible.map(s => {
          const event = eventOf(s);
          const Icon = icons[s.kind];
          const left = Math.min(99, 100 * (s.start - start) / range);
          const color = problem(s) ? "text-destructive" : s.state === "Running" ? "text-info" : "text-signal";
          const subtitle = [event?.TurnID && s.kind !== "Worker" ? "Turn " + event.TurnID : s.kind,
            s.kind === "Model" && tokens(event).total ? number(tokens(event).total) + " tokens" : event?.Provider,
            s.action?.RowsAffected != null ? s.action.RowsAffected + (s.action.RowsAffected === 1 ? " row" : " rows") : null,
            event?.Pending ? "Pending sync" : null].filter(Boolean).join(" · ");
          return <Fragment key={s.id}>
            <button type="button" className={cn("trace-row w-full border-b text-left hover:bg-surface-2 focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring", selected === s ? "bg-signal-soft" : "bg-surface")}
              aria-expanded={selected === s} title={clock.format(s.start) + " IST · " + s.name + " · " + s.state + " · " + ms(elapsed(s))}
              onClick={event => {
                const row = event.currentTarget;
                setPicked(selected === s ? null : s.id);
                if (selected !== s) requestAnimationFrame(() => {
                  if (row.nextElementSibling?.classList.contains("trace-inline") && row.nextElementSibling.clientHeight)
                    row.scrollIntoView({ block: "start" });
                });
              }}>
              <span className={cn("flex min-w-0 items-center gap-2", event?.TurnID && s.kind !== "Worker" && "pl-3")}>
                <Icon className="size-4 shrink-0 text-muted-foreground" aria-hidden />
                <span className="min-w-0"><span className="block truncate text-sm font-medium">{s.name}</span>
                  <span className="block truncate text-xs text-muted-foreground">{subtitle}</span></span>
              </span>
              <svg className={cn("trace-track h-5 w-full", color)} viewBox="0 0 100 20" preserveAspectRatio="none" aria-hidden>
                <path d="M0 10H100" stroke="var(--border)" />
                <rect x={left} y="6" width={Math.min(100-left, Math.max(0.9, elapsed(s) * 100 / range))} height="8" rx="0.7" fill="currentColor" />
              </svg>
              <span className="text-right"><span className="block font-mono text-xs tabular-nums">{elapsed(s) ? ms(elapsed(s)) : "—"}</span>
                <span className={cn("inline-flex items-center gap-1 text-2xs", color)}>{s.state === "OK" && <CheckCircle2 className="size-3" aria-hidden />}{s.state}</span></span>
            </button>
            {selected === s && <div className="trace-inline">{detail}</div>}
          </Fragment>;
        })}
      </div>
      {selected && <div className="trace-side">{detail}</div>}
    </div>}
  </section>;
}
