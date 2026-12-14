"""Bound the model-facing conversation and validate the registered tool vocabulary."""
import json
import os
import re


def card_scope(card):
    body = card["body"]
    header = re.match(r"run_id: ([\w-]+)\r?\nticket_id: ([\w-]+)\r?\n", body)
    stage = re.search(r"^pipeline_stage: (investigation|rework|review)\r?$",
                      "\n".join(body.splitlines()[:8]), re.M)
    if not header or not stage:
        raise ValueError("missing card identity or pipeline stage")
    review = stage[1] == "review"
    profile = os.getenv("L2_REVIEWER_PROFILE", "l2-reviewer-primary") if review else os.getenv(
        "L2_INVESTIGATOR_PROFILE", "l2-jev-investigator")
    if card["assignee"] != profile:
        raise ValueError("card stage and assignee disagree")
    return {"run_id": header[1], "ticket_id": header[2]}, review


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate argument key")
    return obj


def arguments(raw, schema, scope):
    try:
        args = json.loads(raw, object_pairs_hook=unique_object)
        json.dumps(args, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise ValueError("Supply one JSON object with unique fields.") from None
    if not isinstance(args, dict):
        raise ValueError("Supply arguments as a JSON object.")
    props = schema["properties"]
    for key in schema.get("required", []):
        if key not in args:
            raise ValueError(f"Missing required field: {key}")
    for key, value in args.items():
        if key not in props:
            raise ValueError("Unexpected field. Allowed fields: " + ", ".join(props))
        spec = props[key]
        if spec["type"] == "string" and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{key} must be a nonempty string. Omit unused optional fields.")
        if spec["type"] == "integer" and (type(value) is not int or value < spec["minimum"]):
            raise ValueError(f"{key} must be a nonnegative integer.")
        if spec["type"] == "array" and (not isinstance(value, list)
                or not spec["minItems"] <= len(value) <= spec["maxItems"]
                or any(not isinstance(item, str) or not item.strip() for item in value)
                or len(set(value)) != len(value)):
            raise ValueError(f"{key} must be a bounded array of distinct nonempty strings.")
        if spec["type"] == "object" and not isinstance(value, dict):
            raise ValueError(f"{key} must be an object.")
        if "enum" in spec and value not in spec["enum"]:
            raise ValueError(f"{key} must be one of " + ", ".join(spec["enum"]))
        if key in scope and value != scope[key]:
            raise ValueError(f"{key} conflicts with this card. Omit it.")
    return args


def fit_history(messages, tools, cfg):
    """Keep the full instructions, card and latest exchange. Evict whole older turns only."""
    budget = cfg["context_length"] - cfg["max_tokens"]
    # Conservative estimate for mixed JSON and prose. Never slice evidence or a call/result pair.
    def cost(value):
        return 8 + len(json.dumps(value, ensure_ascii=False).encode("utf-8")) // 3

    remaining = budget - cost(tools) - sum(map(cost, messages[:2]))
    start = len(messages)
    while start > 2:
        index = start - 1
        while index > 2 and messages[index]["role"] != "assistant":
            index -= 1
        size = sum(map(cost, messages[index:start]))
        if size > remaining:
            if start == len(messages):
                raise ValueError("latest tool exchange exceeds model context")
            break
        remaining -= size
        start = index
    if remaining < 0:
        raise ValueError("card exceeds model context")
    return messages[:2] + messages[start:], start - 2
