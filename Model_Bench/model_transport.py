"""Stateless tool calling for LM Studio, Chat Completions, Responses and Messages."""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from functools import lru_cache


class NoRedirect(urllib.request.HTTPRedirectHandler):
    # Never forward credentials or ticket content to a redirect target.
    def redirect_request(self, *args):
        return None


_opener = urllib.request.build_opener(NoRedirect)


@lru_cache(maxsize=32)
def local_effort(base_url, model):
    url = base_url.rstrip("/").removesuffix("/v1") + "/api/v1/models"
    try:
        with _opener.open(url, timeout=8) as stream:
            data = json.load(stream)
        for item in data.get("models", data.get("data", [])) if isinstance(data, dict) else data:
            if model in (item.get("key"), item.get("id"), item.get("model_key")):
                options = ((item.get("capabilities") or {}).get("reasoning") or {}).get("allowed_options", [])
                if {"none", "off"}.intersection(str(v).lower() for v in options):
                    return "none"
    except (OSError, AttributeError, TypeError, ValueError):
        pass
    return None


def request_body(cfg, messages, tools):
    protocol = cfg.get("protocol", "lmstudio")
    body = {"model": cfg["model"]}
    effort = cfg.get("reasoning_effort")
    if protocol == "lmstudio" and "reasoning_effort" not in cfg:
        effort = local_effort(cfg["base_url"], cfg["model"])
    if protocol == "anthropic":
        history = []
        for msg in messages:
            if msg["role"] == "system":
                body["system"] = msg["content"]
            elif msg["role"] == "tool":
                if history[-1]["role"] != "user":
                    history.append({"role": "user", "content": []})
                result = json.loads(msg["content"])
                history[-1]["content"].append({"type": "tool_result", "tool_use_id": msg["tool_call_id"],
                    "content": msg["content"], "is_error": result.get("ok") is False or bool(result.get("error"))})
            elif "output_items" in msg:
                history.append({"role": "assistant", "content": msg["output_items"]})
            else:
                history.append(msg)
        body.update(messages=history, max_tokens=cfg["max_tokens"],
                    tools=[{"name": fn["name"], "description": fn["description"], "input_schema": fn["parameters"]}
                           for fn in (t["function"] for t in tools)])
        return "/messages", body
    if protocol == "responses":
        items = []
        for msg in messages:
            if msg["role"] == "tool":
                items.append({"type": "function_call_output", "call_id": msg["tool_call_id"],
                              "output": msg["content"]})
            elif "output_items" in msg:
                items.extend(msg["output_items"])
            else:
                items.append(msg)
        body.update(input=items, store=False, include=["reasoning.encrypted_content"],
                    max_output_tokens=cfg["max_tokens"], parallel_tool_calls=False,
                    tools=[{"type": "function", **t["function"], "strict": False} for t in tools])
        if effort:
            body["reasoning"] = {"effort": effort}
        return "/responses", body
    if protocol not in ("lmstudio", "chat"):
        raise ValueError("unknown model protocol")
    body.update(messages=messages, tools=tools)
    body["max_tokens" if protocol == "lmstudio" else "max_completion_tokens"] = cfg["max_tokens"]
    if effort:
        body["reasoning_effort"] = effort
    return "/chat/completions", body


def parse_turn(data, protocol):
    try:
        if protocol == "anthropic":
            finish = data["stop_reason"]
            output = data["content"]
            if finish not in ("end_turn", "tool_use", "stop_sequence") or not isinstance(output, list):
                raise ValueError("incomplete Messages response")
            calls = [{"type": "function", "id": item["id"],
                      "function": {"name": item["name"], "arguments": json.dumps(item["input"])}}
                     for item in output if item["type"] == "tool_use"]
            if (finish == "tool_use") != bool(calls):
                raise ValueError("inconsistent Messages tool response")
            msg = {"role": "assistant", "content": "", "output_items": output}
        elif protocol == "responses":
            if data.get("status") != "completed":
                raise ValueError("incomplete model response")
            output = data["output"]
            if not isinstance(output, list) or not output:
                raise ValueError("missing model output")
            calls = [{"type": "function", "id": item["call_id"],
                      "function": {"name": item["name"], "arguments": item["arguments"]}}
                     for item in output if item["type"] == "function_call"]
            msg = {"role": "assistant", "content": "", "output_items": output}
            finish = "tool_calls" if calls else "stop"
        else:
            choice = data["choices"][0]
            finish = choice.get("finish_reason")
            if finish not in (None, "stop", "tool_calls"):
                raise ValueError("incomplete or rejected chat response")
            raw = choice["message"]
            calls = raw.get("tool_calls")
            if calls is None:
                calls = []
            msg = {"role": "assistant", "content": raw.get("content") or ""}
            if calls:
                msg["tool_calls"] = calls
            if isinstance(raw.get("reasoning_content"), str):
                msg["reasoning_content"] = raw["reasoning_content"]
        if not isinstance(msg["content"], str) or not isinstance(calls, list):
            raise ValueError("invalid model message")
        seen = set()
        for call in calls:
            ident = call["id"]
            if (not isinstance(ident, str) or not ident.strip() or ident in seen
                    or call.get("type", "function") != "function"
                    or not isinstance(call["function"]["name"], str)
                    or not isinstance(call["function"]["arguments"], str)):
                raise ValueError("invalid or duplicate tool call")
            seen.add(ident)
        return msg, calls, finish, data.get("usage")
    except (IndexError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError("invalid model response envelope") from exc


def chat(cfg, messages, tools, *, on_retry=None):
    endpoint, body = request_body(cfg, messages, tools)
    base = cfg["base_url"].rstrip("/")
    url = urllib.parse.urlsplit(base)
    if url.scheme not in ("http", "https") or not url.hostname or url.username or url.query or url.fragment:
        raise ValueError("invalid model base URL")
    headers = {"Content-Type": "application/json"}
    if cfg.get("protocol") == "anthropic":
        headers["anthropic-version"] = "2023-06-01"
    if cfg.get("api_key_env"):
        token = os.environ.get(cfg["api_key_env"])
        if not token:
            raise ValueError("model API key environment variable is empty")
        if url.scheme != "https" and url.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("authenticated model endpoints require HTTPS or loopback")
        if cfg.get("protocol") == "anthropic":
            headers["x-api-key"] = token
        else:
            headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(base + endpoint, data=json.dumps(body).encode(), headers=headers)
    for attempt in range(3):
        try:
            with _opener.open(req, timeout=cfg["request_timeout"]) as stream:
                return parse_turn(json.load(stream), cfg.get("protocol", "lmstudio"))
        except urllib.error.HTTPError as exc:
            exc.close()
            if attempt == 2 or exc.code not in (429, 502, 503, 504):
                raise ValueError(f"model HTTP {exc.code}") from None
            delay = exc.headers.get("Retry-After", "")
            if delay.isdigit() and int(delay) > 10:
                raise ValueError(f"model HTTP {exc.code}: retry deferred") from None
            wait = int(delay) if delay.isdigit() else 2 ** attempt
            if on_retry:
                on_retry(attempt + 1, exc.code, wait)
            time.sleep(wait)


def probe(cfg):
    tools = [{"type": "function", "function": {"name": "l2_health",
              "description": "Synthetic health probe", "parameters": {"type": "object",
              "properties": {"operation": {"type": "string", "enum": ["ping"]}},
              "required": ["operation"], "additionalProperties": False}}}]
    _, calls, _, _ = chat({**cfg, "max_tokens": min(2048, cfg["max_tokens"]),
                            "request_timeout": min(25, cfg["request_timeout"])},
                           [{"role": "user", "content": "Call l2_health exactly once with operation ping."}], tools)
    if (len(calls) != 1 or calls[0]["function"]["name"] != "l2_health"
            or json.loads(calls[0]["function"]["arguments"]) != {"operation": "ping"}):
        raise ValueError("model failed tool-call probe")
