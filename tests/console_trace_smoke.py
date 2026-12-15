"""Offline Playwright test against the exported console. No database, browser profile or model required."""
import json
import mimetypes
import os
from pathlib import Path
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright, expect

web = Path(__file__).resolve().parents[1] / "l1-ui" / "out"
rid = "12ba5e10-8400-47dd-ba2a-11d52e530007"
def at(second):
    return f"2026-12-14T13:10:{second:06.3f}"

run = dict(ID=rid, TicketID="t1", TicketNo="Ticket_417", AttemptNo=1, IsActive=False,
           ClaimedOn=at(0), CompletedOn=at(24), ProcessStatus="COMPLETED", ResponseType="RESOLUTION",
           BriefDetails="Check the recorded quantity for heat 1604007", Seconds=24, Route="DIRECT", Events=[],
           SqlActions=1, JevCalls=1, SqlActionList=[])
events = []
def add(time, kind, **kw):
    events.append(dict(ID=str(len(events)+1), EventOn=at(time), EventType=kind, **kw))

task = dict(TaskID="t_019283", SessionID="t_019283")
model = dict(**task, Model="qwen/qwen3.5-9b", Provider="lmstudio", TurnID="1", ApiRequestID="req-1")
tool = dict(**task, ToolName="xstudio_read_table", TurnID="1", ToolCallID="call-1")
add(1, "jev_system_one", ToolName="ticket_triage", Status="ok", DurationMs=805, ResultJson='{"decision":"investigate"}')
add(3, "world_walk", ToolName="WORLD_WALK_TRAIL", Status="ok", DurationMs=1500)
add(4, "worker_start", **task, UsageJson='{"profile_name":"l2-jev-investigator"}')
add(5, "pre_api_request", **model, ArgsJson='{"messages":2,"max_tokens":8192}')
add(6, "model_retry", **task, TurnID="1", Status="retry", ResultJson='{"http_status":429,"delay_ms":1000}')
add(12, "post_api_request", **model, Status="ok", UsageJson='{"prompt_tokens":7817,"completion_tokens":213,"finish_reason":"tool_calls"}')
add(13, "pre_tool_call", **tool, ArgsJson='{"table":"HeatLedger"}')
add(14, "post_tool_call", **tool, Status="blocked", ResultJson='{"error":"Table not in the approved evidence list."}')
add(15, "pre_tool_call", **{**tool,"TurnID":"2"}, ArgsJson='{"table":"HeatSummary"}')
add(17, "post_tool_call", **{**tool,"TurnID":"2"}, Status="ok", ResultJson='{"rows":[{"heat":"1604007","quantity":15}]}')
add(19, "post_tool_call", **task, TurnID="3", ToolName="xstudio_submit_proposal", Status="ok", DurationMs=270)
add(20, "worker_end", **task, Status="done")
add(22, "jev_system_one", ToolName="review", Status="ok", DurationMs=1190)
trace = dict(run=run, events=events, sampledAt=at(25), actions=[dict(ID="act-1", ActionNo=1,
             ObjectName="HeatSummary", Status="SUCCESS", StartedOn=at(15.2), CompletedOn=at(16.9),
             SqlText="SELECT Quantity FROM HeatSummary", RowsAffected=1)])
def route(request):
    path = urlsplit(request.request.url).path
    if path == "/":
        return request.fulfill(path=web/"index.html", content_type="text/html")
    if path.endswith("/users/demo"):
        return request.fulfill(json={"ID":"demo","Name":"Asha","FullName":"Asha Shah"})
    if path.endswith(("/tickets", "/sessions", "/conversations")):
        return request.fulfill(json=[])
    if path.startswith("/api/l1/"):
        if path.endswith("/trace"):
            return request.fulfill(json=trace)
        if path.endswith("/"+rid):
            return request.fulfill(json=run)
        if path.endswith("/runs"):
            return request.fulfill(json=[run])
        if path.endswith("/config"):
            return request.fulfill(json={"widget":{"name":"Helpdesk","accent":"#4ceea8"}})
        return request.fulfill(status=503)
    file = (web/("admin.html" if path == "/admin" else path.lstrip("/"))).resolve()
    if file.is_relative_to(web) and file.is_file():
        return request.fulfill(path=file, content_type=mimetypes.guess_type(file)[0] or "application/octet-stream")
    return request.fulfill(status=404)

with sync_playwright() as p:
    browser = p.chromium.launch()
    page = browser.new_page(timezone_id="America/New_York")
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.route("**/*", route)
    visits = []
    page.on("request", lambda req: visits.append(urlsplit(req.url).path))
    page.set_default_timeout(7000)
    page.goto("http://localhost/admin#/runs/"+rid+"/trace")
    panel = page.get_by_role("region", name="Agent trace")
    expect(panel).to_be_visible()
    expect(panel.get_by_text("8,030 tokens", exact=True)).to_be_visible()
    assert not any(path.endswith("/overview") for path in visits)
    assert rid not in panel.inner_text()
    for width, height in [(1600,950),(768,1024),(375,812)]:
        page.set_viewport_size({"width": width, "height": height})
        panel.get_by_role("searchbox").fill("qwen")
        panel.locator("button.trace-row").first.click()
        expect(panel.get_by_text("13:10:05.000", exact=True).locator("visible=true")).to_be_visible()
        panel.get_by_role("searchbox").fill("")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert panel.evaluate("e => e.scrollWidth <= e.clientWidth+1")
        page.get_by_role("tabpanel", name="Trace").evaluate("e => e.scrollTop = 0")
        if folder := os.environ.get("TRACE_SCREENSHOTS"):
            page.screenshot(path=Path(folder)/f"trace-{width}.png")
        panel.get_by_role("button", name="Close step inspector").click()
        panel.get_by_role("button", name="Problems", exact=True).click()
        expect(panel.locator("button.trace-row")).to_have_count(2)
        panel.get_by_role("button", name="All", exact=True).click()
    with page.expect_download() as download:
        panel.get_by_text("Export OTLP").click()
    exported = download.value.path().read_text()
    assert "HeatLedger" not in exported and "SELECT Quantity" not in exported
    spans = json.loads(exported)["resourceSpans"][0]["scopeSpans"][0]["spans"]
    ids = {span["spanId"] for span in spans}
    assert len(ids) == len(spans) and all(s["parentSpanId"] in ids for s in spans[1:])
    for i in range(605):
        add(23, "post_tool_call", **task, ToolName="audit_"+str(i), Status="ok", DurationMs=1)
    panel.get_by_role("button", name="Refresh trace").click()
    panel.get_by_role("searchbox").fill("audit_604")
    expect(panel.locator("button.trace-row")).to_have_count(1)
    # A metadata-only snapshot from the real API can be supplied for historical replay.
    if history := os.environ.get("TRACE_HISTORY"):
        trace["events"] = json.loads(Path(history).read_text(encoding="utf-8"))
        trace["actions"] = []
        run["ClaimedOn"] = trace["events"][0]["EventOn"]
        run["CompletedOn"] = trace["events"][-1]["EventOn"]
        panel.get_by_role("searchbox").fill("")
        panel.get_by_role("button", name="Refresh trace").click()
        expected = sum(e["EventType"] == "post_api_request" for e in trace["events"])
        panel.get_by_role("button", name="Model", exact=True).click()
        expect(panel.locator("button.trace-row")).to_have_count(expected, timeout=15000)
        panel.get_by_role("button", name="Tool", exact=True).click()
        expected_tools = sum(e["EventType"] == "post_tool_call" for e in trace["events"])
        expect(panel.locator("button.trace-row")).to_have_count(expected_tools)
        print("Historical replay:", expected, "model calls and", expected_tools, "paired tool calls")
    # Live snapshot, pause, resume, then a completed run. A reload must retain the trace route.
    trace["events"] = []
    run.update(IsActive=True, CompletedOn=None, ResponseType=None, ProcessStatus="RUNNING")
    page.set_viewport_size({"width": 1600, "height": 950})
    page.reload()
    panel.get_by_role("button", name="Pause").click()
    expect(panel.get_by_role("button", name="Follow")).to_be_visible()
    trace["events"].append(dict(ID="waiting", EventType="pre_api_request", EventOn=at(6),
                                 ApiRequestID="req-live", Model="Live test", **task))
    panel.get_by_role("button", name="Follow").click()
    expect(panel.get_by_text("Live test", exact=True)).to_be_visible()
    run.update(IsActive=False, CompletedOn=at(25), ProcessStatus="COMPLETED")
    trace["events"].append(dict(ID="failed", EventType="api_request_error", EventOn=at(8),
                                 ApiRequestID="req-live", ErrorMessage="HTTP 503", **task))
    expect(panel.get_by_text("Failed", exact=True)).to_be_visible(timeout=10000)
    expect(panel.get_by_role("button", name="Pause")).to_have_count(0)
    panel.get_by_text("Live test", exact=True).click()
    expect(panel.get_by_text("HTTP 503", exact=True).locator("visible=true")).to_be_visible()
    page.get_by_role("navigation", name="Suite").get_by_role("button", name="Tickets", exact=True).click()
    expect(page.get_by_role("region", name="Tickets")).to_be_visible()
    page.go_back()
    expect(panel).to_be_visible()
    page.goto("http://localhost/?user=demo")
    expect(page.get_by_role("heading", name="Asha", exact=False)).to_be_visible()
    if folder := os.environ.get("TRACE_SCREENSHOTS"):
        page.screenshot(path=Path(folder)/"requester-home.png")
    nav = page.get_by_role("navigation", name="Helpdesk")
    nav.get_by_role("button", name="Messages", exact=True).click()
    expect(page.locator("textarea").first).to_be_visible()
    nav.get_by_role("button", name="Tickets", exact=True).click()
    expect(page.get_by_role("heading", name="Tickets", exact=False).first).to_be_visible()
    assert not errors, errors
    browser.close()
    print("Trace inspector, IST, problems, export and >600 events passed at 1600, 768 and 375 px.")
