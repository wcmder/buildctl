"""Readable stage transcripts from sanitized Codex and gateway events."""

import json

from .terminal import visible


def render(event, stream, started):
    def section(label, body=""):
        print(visible(f"[{label}]\n{body}").rstrip("\n"), file=stream)
        print(file=stream)

    if not isinstance(event, dict):
        section("EVENT", event)
        return
    phase = event.get("type")
    item = event.get("item")
    if not isinstance(item, dict):
        item = event
    kind = item.get("type")
    if kind == "command_execution" or "command" in item:
        key = str(item.get("id", item.get("command")))
        if phase == "item.started":
            started.add(key)
            section("COMMAND", item.get("command", ""))
            return
        if key not in started:
            section("COMMAND", item.get("command", ""))
        started.discard(key)
        output = item.get("aggregated_output", item.get("output"))
        if output:
            section("OUTPUT", output)
        if item.get("exit_code") is not None:
            section(f"EXIT CODE {item['exit_code']}")
        elif item.get("status"):
            section("STATUS", item["status"])
    elif kind == "file_change" and isinstance(item.get("changes"), list):
        if phase != "item.started":
            for change in item["changes"]:
                if isinstance(change, dict):
                    section(f"FILE {change.get('kind', 'change')}", change.get("path", ""))
            if item.get("status") == "failed":
                section("ERROR", "File change failed")
    elif kind in ("agent_message", "reasoning", "diagnostic"):
        section("AGENT" if kind == "agent_message" else kind.upper(), item.get("text", ""))
    elif phase in ("error", "turn.failed", "completion_error"):
        error = event.get("error", event.get("message", event))
        if isinstance(error, dict):
            error = error.get("message", error)
        if "phase" in event and "category" in event:
            error = f"Round {event.get('round')} • {event['phase']} ({event['category']})\n{error}"
        section("ERROR", error)
    elif phase not in ("turn.started", "thread.started"):
        section(str(kind or "event").upper(), json.dumps(item, ensure_ascii=False, indent=2))
