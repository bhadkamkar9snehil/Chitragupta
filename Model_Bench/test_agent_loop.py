"""Offline worker journeys with real plugin guards and no live ticket or inference calls."""
import io
import json
import os
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import Mock

import pytest

import agent_loop as worker
import l2_pipeline_runtime as runtime
import model_transport as transport
from worker_contract import card_scope, fit_history


def call(name, args, ident="c1"):
    return {"id": ident, "type": "function", "function": {
        "name": name, "arguments": args if isinstance(args, str) else json.dumps(args)}}


def turn(*calls):
    return ({"role": "assistant", "content": "", "tool_calls": list(calls)},
            list(calls), "tool_calls", {})


def card(stage="investigation"):
    return {"id": "offline-" + stage, "title": "Test", "skills": [],
            "assignee": "l2-reviewer-primary" if stage == "review" else "l2-jev-investigator",
            "body": f"run_id: run-1\nticket_id: ticket-1\nreview_cycle: 0\npipeline_stage: {stage}\n"}


@pytest.fixture
def journey(monkeypatch):
    monkeypatch.setenv("L2_CALLTRACE", "0")
    monkeypatch.setenv("HERMES_KANBAN_TASK", "")
    monkeypatch.setenv("HERMES_PROFILE", "")
    monkeypatch.setattr(worker, "PLUGINS", ("xstudio_l2_tools_plugin",))
    finish = Mock(return_value=True)
    monkeypatch.setattr(worker.cards, "finish", finish)
    monkeypatch.setattr(worker.cards, "comment", Mock(side_effect=AssertionError))
    def run(stage, *turns):
        task = card(stage)
        monkeypatch.setattr(worker.cards, "get_card", lambda _: task)
        chat = Mock(side_effect=turns)
        monkeypatch.setattr(worker, "chat", chat)
        assert worker.run(task["id"]) == 0
        assert finish.call_count == 1
        return finish.call_args.kwargs, chat
    return run


def proposal(**fields):
    return call("xstudio_submit_proposal", {
        "summary": "The work order and the movement history agree on quantity. " * 4,
        "response_type": "RESOLUTION", "claim_status": "VERIFIED", "action_id": "a",
        "additional_action_ids": ["b", "c"], **fields})


@pytest.mark.parametrize("stage", ["investigation", "rework"])
def test_proposal_completes_once_without_extra_inference(journey, stage):
    done, chat = journey(stage, turn(proposal()))
    assert done["status"] == "done"
    assert chat.call_count == 1
    assert "kanban_complete" not in [t["function"]["name"] for t in chat.call_args.args[2]]
    claims = done["metadata"]["claims"]
    assert [ref["action_id"] for ref in claims[0]["evidence"]] == ["a", "b", "c"]
    actions = [{"ID": key, "RunID": "run-1", "TicketID": "ticket-1", "Status": "SUCCESS"} for key in "abc"]
    def valid():
        return runtime.validate_claims_contract(claims, run_id="run-1", ticket_id="ticket-1", actions=actions)[0]
    assert valid()
    for change in ({"RunID": "other"}, {"TicketID": "other"}, {"Status": "FAILED"}, {"Status": None}):
        original = actions[1]
        actions[1] = {**original, **change}
        assert not valid()
        actions[1] = original
    actions.pop()
    assert not valid()


def test_bad_citations_repair_before_completion(journey):
    done, chat = journey("investigation", turn(proposal(additional_action_ids=["a"])), turn(proposal()))
    assert done["status"] == "done"
    assert "distinct" in chat.call_args.args[1][-1]["content"]


@pytest.mark.parametrize("invalid", [
    call("kanban_complete", "{"), call("kanban_complete", "[]"),
    call("kanban_complete", '{"summary":"yes","summary":"no"}'),
    call("kanban_complete", {"summary": "ok", "metadata": {"review_decision": "APPROVED"}}),
    call("kanban_complete", {}), call("kanban_block", {"reason": " "}),
    call("xstudio_get_ticket_context", {"ticket_id": "other"}),
    call("xstudio_read_table", {"table": 1}), call("xstudio_read_table", {"table": "x", "database": "bad"}),
    call("xstudio_save_ledger", {"ledger": {}}), proposal(),
])
def test_reviewer_recovers_from_invalid_call_without_mutation(journey, invalid):
    done, chat = journey("review", turn(invalid), turn(call("kanban_complete", {"summary": "Rows agree."}, "c2")))
    assert done["metadata"]["review_decision"] == "APPROVED"
    assert done["metadata"]["ticket_id"] == "ticket-1"
    assert json.loads(chat.call_args.args[1][-1]["content"])["code"] == "invalid_arguments"
    names = {t["function"]["name"] for t in chat.call_args.args[2]}
    assert not names.intersection({"xstudio_submit_proposal", "xstudio_save_ledger"})


def test_mixed_batch_never_approves_early(journey):
    done, chat = journey("review", turn(call("kanban_complete", {"summary": "approve"}),
                                        call("kanban_comment", {"text": "x"}, "c2")),
                         turn(call("kanban_block", {"reason": "Missing source."}, "c3")))
    assert done["status"] == "blocked"
    assert [m["tool_call_id"] for m in chat.call_args.args[1][-2:]] == ["c1", "c2"]
    worker.cards.comment.assert_not_called()


def test_guard_failure_blocks_dispatch():
    ctx = worker.Context()
    handler = Mock()
    ctx.register_tool("kanban_show", worker._KANBAN_SCHEMAS["kanban_show"], handler)
    ctx.register_hook("pre_tool_call", Mock(side_effect=RuntimeError("private detail")))
    result = worker._execute(ctx, call("kanban_show", {}), {})
    assert "unavailable" in result and "private detail" not in result
    handler.assert_not_called()


def test_stage_must_match_assignee():
    with pytest.raises(ValueError):
        card_scope({**card(), "assignee": "l2-reviewer-primary"})


def test_history_eviction_never_orphans_results():
    fixed = [{"role": "system", "content": "rules"}, {"role": "user", "content": "frozen proposal"}]
    old = [{"role": "assistant", "tool_calls": [call("read", {})]},
           {"role": "tool", "tool_call_id": "c1", "content": "x" * 3000}]
    new = [{"role": "assistant", "tool_calls": [call("read", {}, "c2")]},
           {"role": "tool", "tool_call_id": "c2", "content": "evidence"}]
    cfg = {"max_tokens": 100, "context_length": 500}
    assert fit_history(fixed + old + new, [], cfg) == (fixed + new, 2)
    with pytest.raises(ValueError):
        fit_history(fixed + old, [], cfg)


@pytest.mark.parametrize("protocol", ["lmstudio", "chat", "responses", "anthropic"])
def test_http_probe_and_continuation(protocol, monkeypatch):
    seen = []
    class Endpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.path, self.headers.get("Authorization") or self.headers.get("x-api-key"), body))
            ping = call("l2_health", {"operation": "ping"})
            if protocol == "anthropic":
                reply = {"stop_reason": "tool_use", "content": [
                    {"type": "tool_use", "id": "c1", "name": "l2_health", "input": {"operation": "ping"}}]}
            elif protocol == "responses":
                reply = {"status": "completed", "output": [
                    {"type": "reasoning", "encrypted_content": "opaque", "summary": []},
                    {"type": "function_call", "call_id": "c1", **ping["function"]}]}
            else:
                reply = {"choices": [{"message": {"tool_calls": [ping]}, "finish_reason": "tool_calls"}]}
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(reply).encode())
    server = HTTPServer(("127.0.0.1", 0), Endpoint)
    # shutdown() waits for the next poll. The default costs half a second per protocol.
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    monkeypatch.setenv("TEST_WORKER_TOKEN", "fixture")
    cfg = {"protocol": protocol, "model": "example", "base_url": f"http://127.0.0.1:{server.server_port}/v1",
           "api_key_env": "TEST_WORKER_TOKEN", "max_tokens": 1500, "request_timeout": 3, "reasoning_effort": None}
    try:
        transport.probe(cfg)
        msg, calls, _, _ = transport.chat(cfg, [], [])
        transport.chat(cfg, [msg, {"role": "tool", "tool_call_id": calls[0]["id"], "content": "{}"}], [])
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    path, auth, body = seen[-1]
    assert auth == ("fixture" if protocol == "anthropic" else "Bearer fixture")
    if protocol == "anthropic":
        assert path == "/v1/messages"
        assert seen[0][2]["tools"][0]["input_schema"]["type"] == "object"
        assert body["messages"][-1]["content"][0]["tool_use_id"] == "c1"
    elif protocol == "responses":
        assert path == "/v1/responses" and body["store"] is False
        assert body["input"][0]["encrypted_content"] == "opaque"
        assert body["input"][-1] == {"type": "function_call_output", "call_id": "c1", "output": "{}"}
        assert seen[0][2]["tools"][0]["name"] == "l2_health"
    else:
        assert path == "/v1/chat/completions"
        assert body["messages"][-1]["tool_call_id"] == "c1"
        assert ("max_tokens" in body) == (protocol == "lmstudio")


def test_bad_responses_never_execute_partial_calls():
    c = call("kanban_complete", {})
    for reply in ({}, {"choices": []}, {"choices": [{"message": {"tool_calls": [c, c]}}]},
                  {"choices": [{"message": {"tool_calls": [c]}, "finish_reason": "length"}]}):
        with pytest.raises(ValueError):
            transport.parse_turn(reply, "chat")
    with pytest.raises(ValueError):
        transport.parse_turn({"status": "incomplete", "output": []}, "responses")


def test_retry_transient_only_and_hide_error_body(monkeypatch):
    def failure(status):
        return urllib.error.HTTPError("local", status, "error", {}, io.BytesIO(b"private ticket"))
    send = Mock(side_effect=[failure(429), failure(503), failure(401)])
    monkeypatch.setattr(transport._opener, "open", send)
    monkeypatch.setattr(transport.time, "sleep", Mock())
    retries = []
    with pytest.raises(ValueError, match="^model HTTP 401$"):
        transport.chat({"base_url": "https://example.org/v1", "protocol": "chat", "model": "m",
                        "max_tokens": 10, "request_timeout": 3}, [], [],
                       on_retry=lambda *args: retries.append(args))
    assert retries == [(1, 429, 1), (2, 503, 2)]
    assert send.call_count == 3


def test_dependency_probe_exercises_each_distinct_profile(monkeypatch):
    import Model_Bench.agent_loop as engine_worker
    profiles = {"defaults": {**worker.load_config()["defaults"], "model": "shared",
                             "protocol": "chat", "base_url": "https://example.org/v1"},
                "profiles": {runtime.REVIEWER_PROFILE: {"protocol": "responses", "api_key_env": "REVIEW"}}}
    monkeypatch.setattr(engine_worker, "load_config", lambda: profiles)
    sql = Mock(return_value=Mock(returncode=0, stdout='{"ok":true}'))
    monkeypatch.setattr(runtime.subprocess, "run", sql)
    ping = Mock()
    monkeypatch.setattr(engine_worker, "probe", ping)
    runtime.check_worker_dependencies()
    assert [c.args[0]["protocol"] for c in ping.call_args_list] == ["chat", "responses"]
    profiles["profiles"].clear()
    ping.reset_mock()
    runtime.check_worker_dependencies()
    assert ping.call_count == 1
    ping.side_effect = ValueError("bad envelope")
    with pytest.raises(RuntimeError, match="WORKER_DEPENDENCY_UNAVAILABLE"):
        runtime.check_worker_dependencies()


def test_audit_trail_pages_are_lossless_and_ticket_scoped():
    import xstudio_l2_tool_bridge as bridge
    client = Mock()
    rows = [{"n": i, "text": "a" * 380} for i in range(40)]
    client.get_run_actions.return_value = [
        {"RunID": "r", "TicketID": "t", "ID": str(i), "Status": "SUCCESS", "AfterJson": json.dumps(rows)}
        for i in range(42)]
    def collect(key, **params):
        records = []
        offset = 0
        while offset is not None:
            raw = bridge._get_run_actions({"run_id": "r", "ticket_id": "t", "offset": offset, **params}, client)
            page = bridge._bounded_response(raw)
            assert len(json.dumps(page)) <= bridge.MAX_RESPONSE_CHARS
            assert page["ok"] and not page.get("truncated")
            records.extend(page[key])
            offset = page["next_offset"]
        return records
    assert [a["ID"] for a in collect("actions")] == list(map(str, range(42)))
    assert collect("rows", action_id="37") == rows
    with pytest.raises(ValueError):
        bridge._get_run_actions({"run_id": "r", "ticket_id": "other", "action_id": "37"}, client)
    with pytest.raises(ValueError):
        bridge._get_run_actions({"run_id": "r", "offset": -1}, client)


def test_local_override_never_diverts_a_hosted_profile(monkeypatch):
    monkeypatch.setenv("LMSTUDIO_BASE_URL", "http://localhost:1234/v1")
    config = {"defaults": {**worker.load_config()["defaults"], "model": "local"}, "profiles": {"review": {
        "model": "remote", "protocol": "responses", "base_url": "https://example.org/v1"}}}
    monkeypatch.setattr(worker, "load_config", lambda: config)
    assert worker.profile_config("review")["base_url"] == "https://example.org/v1"
    assert worker.profile_config("writer")["base_url"] == "http://localhost:1234/v1"
    del config["profiles"]["review"]["base_url"]
    with pytest.raises(ValueError):
        worker.profile_config("review")


def test_probe_cli_never_opens_board(monkeypatch, capsys):
    monkeypatch.setattr(worker.sys, "argv", ["agent_loop.py", "--probe", "l2-reviewer-primary"])
    monkeypatch.setattr(worker.cards, "get_card", Mock(side_effect=AssertionError))
    monkeypatch.setattr(worker, "probe", Mock())
    assert worker.main() == 0
    assert json.loads(capsys.readouterr().out)["ok"]
    monkeypatch.setattr(worker, "probe", Mock(side_effect=ValueError("bad response")))
    assert worker.main() == 1
    assert not json.loads(capsys.readouterr().out)["ok"]
