"""Serve a single scripted Codex Responses turn over loopback."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread


@contextmanager
def responses(command):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            if self.path != "/v1/responses":
                self.send_error(404)
                return
            try:
                length = int(self.headers["Content-Length"])
                if not 0 < length <= 4 * 1024 * 1024:
                    raise ValueError("invalid fixture request size")
                request = json.loads(self.rfile.read(length))
                inputs = request["input"]
                tools = {tool["name"] for tool in request.get("tools", []) if "name" in tool}
                if not isinstance(inputs, list):
                    raise ValueError("fixture input must be a list")
            except (KeyError, TypeError, ValueError):
                self.send_error(400)
                return
            followup = any(
                isinstance(item, dict) and item.get("type") == "function_call_output"
                and item.get("call_id") == "call_buildctl_probe"
                for item in inputs
            )
            if followup:
                item = {
                    "id": "msg_buildctl_probe", "type": "message", "role": "assistant",
                    "content": [{"type": "output_text", "text": "Probe finished.", "annotations": []}],
                }
            else:
                if "exec_command" in tools:
                    name, arguments = "exec_command", {"cmd": command}
                elif "shell_command" in tools:
                    name, arguments = "shell_command", {"command": command}
                else:
                    self.send_error(422, "fixture requires a shell command tool")
                    return
                item = {
                    "id": "fc_buildctl_probe", "type": "function_call", "name": name,
                    "call_id": "call_buildctl_probe", "arguments": json.dumps(arguments),
                }
            item["status"] = "completed"
            response = {
                "id": "resp_buildctl_final" if followup else "resp_buildctl_probe",
                "object": "response", "status": "completed", "model": request.get("model"),
                "output": [item],
                "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            }
            events = [
                ("response.created", {"response": {**response, "status": "in_progress", "output": []}}),
                ("response.output_item.added", {"output_index": 0, "item": {**item, "status": "in_progress"}}),
            ]
            if followup:
                events.append(("response.output_text.delta", {
                    "item_id": item["id"], "output_index": 0, "content_index": 0, "delta": "Probe finished.",
                }))
            events.extend([
                ("response.output_item.done", {"output_index": 0, "item": item}),
                ("response.completed", {"response": response}),
            ])
            data = "".join(
                f"event: {kind}\ndata: {json.dumps(dict(payload, type=kind, sequence_number=index))}\n\n"
                for index, (kind, payload) in enumerate(events)
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1"
        finally:
            server.shutdown()
            thread.join()
