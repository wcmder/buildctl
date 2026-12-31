from http.client import HTTPConnection
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from threading import Timer
import unittest
from unittest.mock import patch

from buildctl import cli, gateway, prompts, rate_limit, runner


class GatewayTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = root
        self.enterContext(patch.object(gateway, "GATEWAYS", root / ".buildctl/gateways"))
        # These fixtures simulate the private backend. Platform admission is
        # covered separately in test_platform.py.
        self.enterContext(patch.object(gateway, "require_supported_platform"))
        self.profile = root / ".buildctl/gateways/office.json"
        self.profile.parent.mkdir(parents=True)
        self.profile.write_text('{"base_url":"https://example.invalid/v1"}')
        gateway.connect.cache_clear()
        self.addCleanup(gateway.connect.cache_clear)

    def test_gateway_estimates_and_sends_one_utf8_encoding(self):
        url = gateway.urlsplit("https://example.invalid/v1")
        payload = {"model": "private", "messages": [{"content": "東京 🌍"}]}
        limits = rate_limit.Limits()
        with patch.object(gateway, "connect", return_value=(url, None, "fixture-token", limits)), \
                patch.object(gateway, "HTTPSConnection") as https, \
                patch.object(rate_limit, "reserve", return_value="request") as reserve, \
                patch.object(json, "dumps", wraps=json.dumps) as encode:
            response = https.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = b"{}"
            gateway._request_json("office", "POST", "/chat/completions", 30, payload)
            self.assertEqual(encode.call_count, 1)
        body = https.return_value.request.call_args.kwargs["body"]
        self.assertEqual(body, json.dumps(payload, ensure_ascii=False).encode())
        self.assertEqual(reserve.call_args.args[2], (len(body) + 2) // 3 + 8192)
        self.assertEqual(limits.estimate(None), 0)

    def test_private_workflow(self):
        self.profile.write_text('{"base_url":"https://example.invalid/v1","model":"private","models":{"planner":"reasoning","summarizer":"fast"}}')
        manifest = self.root / "project.toml"
        manifest.write_text('[models]\nresearcher="project-model"\n')
        token = "fixture-gateway-token"
        real_run = subprocess.run
        def keychain(argv, **kwargs):
            if argv[0] == "/usr/bin/security":
                self.assertEqual(argv[2:], ["-s", "buildctl.gateway", "-a", "office", "-w"])
                return subprocess.CompletedProcess(argv, 0, (token + "\n").encode())
            self.assertNotIn(token, str((argv, kwargs)))
            return real_run(argv, **kwargs)

        result = 'PASS\n{"design":{"status":"PASS","evidence":"source"}}\nRecommendation'
        summary = json.dumps(dict.fromkeys(prompts.SUMMARY_FIELDS, "done"))
        responses = [{"finish_reason": "tool_calls", "message": {"tool_calls": [
            {"id": "tool1", "type": "function", "function": {"name": "shell",
             "arguments": json.dumps({"command": "pwd"})}}]}}]
        responses.extend({"finish_reason": "stop", "message": {"content": text}}
                         for text in ["sources", 'READY\n["design"]', "draft", result, result, "GOAL_SATISFIED\nComplete advice\nreview.md", summary])
        argv = ["buildctl", "--state-dir", str(self.root), "run", "--solution-only",
                "--backend-gw", "office", "--project", str(manifest), "--goal", "design", "--non-interactive"]
        with patch.object(sys, "argv", argv), patch.object(subprocess, "run", keychain), \
                patch("buildctl.runner.codex_executable", side_effect=AssertionError("Codex unavailable")), \
                patch.object(gateway, "check_sandbox") as preflight, \
                patch.object(gateway, "sandbox_command", return_value=[]), \
                patch.object(gateway, "run_shell", return_value=subprocess.CompletedProcess([], 0, b"fixture cwd")), \
                patch.object(gateway, "HTTPSConnection") as https:
            connection = https.return_value
            response = connection.getresponse.return_value
            response.status = 200
            response.read.side_effect = [json.dumps({"choices": [choice]}).encode() for choice in responses]
            self.assertEqual(cli.main(), 0)
            preflight.assert_called_once_with()
            self.assertEqual(connection.request.call_count, 8)
            expected = ["private", "private", "reasoning", "private", "private", "private", "private", "fast"]
            for request, model in zip(connection.request.call_args_list, expected, strict=True):
                self.assertEqual(request.args, ("POST", "/v1/chat/completions"))
                self.assertEqual(request.kwargs["headers"]["Authorization"], "Bearer " + token)
                self.assertEqual(json.loads(request.kwargs["body"])["model"], model)
            run = next((self.root / "runs").iterdir())
            self.assertEqual(json.loads((run / "staging/run.json").read_text())["backend_gw"], "office")
            self.assertIn("Recommendation", (run / "solution.md").read_text())
            for file in run.rglob("*"):
                if file.is_file():
                    self.assertNotIn(token.encode(), file.read_bytes())

    def test_reject_unsafe_profiles(self):
        with self.assertRaises(ValueError):
            gateway.profile("../office")
        self.profile.write_text('{"base_url":"http://example.invalid"}')
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            gateway.profile("office")

    def test_no_fallback_on_auth_error(self):
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, b"")):
            with self.assertRaisesRegex(ValueError, "Keychain"):
                gateway.connect("office")

    def test_missing_workspace_profile(self):
        with self.assertRaisesRegex(ValueError, r"\.buildctl[/\\]gateways[/\\]missing\.json"):
            gateway.profile("missing")

    def test_custom_keychain_lookup(self):
        config = {"base_url": "https://example.invalid/v1", "keychain_service": "company.llm",
                  "username": "user@example.org"}
        self.profile.write_text(json.dumps(config))
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"fixture")) as lookup:
            gateway.connect("office")
        self.assertEqual(lookup.call_args.args[0][2:], ["-s", "company.llm", "-a", "user@example.org", "-w"])

    def test_invalid_keychain_fields(self):
        for field in ("keychain_service", "username", "model"):
            for value in (None, " ", 42, "bad\nvalue"):
                self.profile.write_text(json.dumps({"base_url": "https://example.invalid", field: value}))
                with self.assertRaisesRegex(ValueError, field):
                    gateway.profile("office")

    def test_checks_and_collectors_without_codex(self):
        checks = [{"name": "local", "argv": [sys.executable, "-c", "print(1)"]}]
        with patch.object(runner, "codex_executable", side_effect=AssertionError("Codex unavailable")), \
                patch.object(gateway, "sandbox_command", return_value=[]) as sandbox:
            self.assertTrue(runner.verify(self.root, self.root, self.root, checks,
                                          attempt=1, offline=True, backend_gw="office"))
            sandbox.assert_called_once_with(self.root, writable=True, network=False)
            runner.collect_evidence(self.root, self.root, self.root, checks,
                                    attempt=1, offline=False, backend_gw="office")
            sandbox.assert_called_with(self.root, writable=False, network=False)
            index = json.loads((self.root / "evidence/before/index.json").read_text())
            self.assertEqual(index[0]["status"], "complete")

    def test_gateway_model_precedence(self):
        project = {"models": {"planner": "project", "builder": "build"}}
        roles = {"planner": "gateway"}
        selected = cli.resolve_models(project, gateway_models=roles)
        self.assertEqual(selected["planner"], "gateway")
        self.assertEqual(selected["builder"], "build")
        selected = cli.resolve_models(project, "global", ["reviewer=custom"], roles)
        self.assertEqual(selected["planner"], "global")
        self.assertEqual(selected["reviewer"], "custom")
        full = dict.fromkeys(cli.AGENT_ROLES.values(), "private")
        self.assertEqual(cli.resolve_models(project, gateway_models=full), full)
        with self.assertRaisesRegex(ValueError, "unknown gateway role"):
            cli.resolve_models(project, gateway_models={"plan": "invalid"})

    def test_unrestricted_sandbox_stops_before_run_creation(self):
        argv = ["buildctl", "--state-dir", str(self.root), "run", "--solution-only",
                "--backend-gw", "office", "--model", "private", "--goal", "test", "--non-interactive"]
        with patch.object(sys, "argv", argv), patch.object(gateway, "sandbox_command", return_value=[]), \
                patch.object(gateway, "connect") as connect:
            self.assertEqual(cli.main(), 1)
            connect.assert_not_called()
        self.assertFalse((self.root / "runs").exists())

    def test_gateway_interrupts_slow_body_on_detached_socket(self):
        url = gateway.urlsplit("https://example.invalid/v1")
        client, peer = socket.socketpair()
        with client, peer, patch.object(gateway, "HTTPSConnection") as https, \
                patch.object(gateway, "connect", return_value=(url, None, "fixture-token", rate_limit.Limits())):
            connection = HTTPConnection("example.invalid")
            https.return_value = connection
            connection.connect = lambda: setattr(connection, "sock", client)
            # HTTP/1.0 detaches the socket. A second chunk resets the socket
            # inactivity timeout but must not extend the request deadline.
            peer.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: 100\r\n\r\n{")
            chunk = Timer(0.1, peer.sendall, args=(b" ",))
            chunk.start()
            try:
                with self.assertRaisesRegex(ValueError, "response body.*budget exhausted"):
                    gateway.request("office", {}, 0.4)
            finally:
                chunk.cancel()
                chunk.join()

    def test_http_phases_share_one_timeout(self):
        url = gateway.urlsplit("https://example.invalid/v1")
        with patch.object(gateway, "monotonic", return_value=0) as clock, \
                patch.object(rate_limit.time, "monotonic", clock), \
                patch.object(gateway, "connect", return_value=(url, None, "fixture-token", rate_limit.Limits())), \
                patch.object(gateway, "HTTPSConnection") as https:
            connection = https.return_value
            connection.connect.side_effect = lambda: setattr(clock, "return_value", 5)
            connection.request.side_effect = lambda *a, **kw: setattr(clock, "return_value", 12)
            response = unittest.mock.Mock(status=200)

            def receive_headers():
                clock.return_value = 30
                return response

            connection.getresponse.side_effect = receive_headers
            with self.assertRaisesRegex(ValueError, "response body.*budget exhausted"):
                gateway.request("office", {}, 30)
            self.assertEqual([c.args[0] for c in connection.sock.settimeout.call_args_list], [25, 18])
            response.read.assert_not_called()
            connection.close.assert_called_once()

    def test_timeout_reports_gateway_phase(self):
        url = gateway.urlsplit("https://example.invalid/v1")
        for method, phase in (("connect", "negotiating TLS"), ("request", "sending"),
                              ("getresponse", "response headers"), ("read", "response body")):
            with self.subTest(method=method), patch.object(gateway, "HTTPSConnection") as https, \
                    patch.object(gateway, "connect", return_value=(url, None, "fixture-secret", rate_limit.Limits())):
                connection = https.return_value
                response = connection.getresponse.return_value
                response.status = 200
                target = response if method == "read" else connection
                getattr(target, method).side_effect = TimeoutError(60, "Operation timed out")
                with self.assertRaisesRegex(ValueError, phase) as caught:
                    gateway.request("office", {}, 30)
                self.assertNotIn("fixture-secret", str(caught.exception))
                self.assertIn("Errno 60", str(caught.exception))
                connection.close.assert_called_once()

    def test_debug_reports_timeout_without_payload(self):
        stream = io.StringIO()
        url = gateway.urlsplit("https://example.invalid/v1")
        self.addCleanup(gateway.configure_debug, False)
        with patch.object(sys, "stderr", stream), patch.object(gateway, "HTTPSConnection") as https, \
                patch.object(gateway, "connect", return_value=(url, None, "fixture-token", rate_limit.Limits())):
            gateway.configure_debug(True)
            https.return_value.getresponse.side_effect = TimeoutError(60, "Operation timed out")
            with self.assertRaisesRegex(ValueError, "timed out"):
                gateway.request("office", {"messages": ["fixture-prompt"]}, 30)
        diagnostics = stream.getvalue()
        self.assertIn("waiting for response headers", diagnostics)
        self.assertIn("elapsed=", diagnostics)
        self.assertNotIn("fixture-token", diagnostics)
        self.assertNotIn("fixture-prompt", diagnostics)

    def test_model_listing(self):
        url = gateway.urlsplit("https://example.invalid/v1/")
        with patch.object(gateway, "connect", return_value=(url, None, "fixture-secret", rate_limit.Limits())), \
                patch.object(gateway, "HTTPSConnection") as https:
            connection = https.return_value
            response = connection.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"data":[{"id":"z"},{"id":"a"},{"id":"a"}]}'
            for flags, expected in [([], "a\nz\n"), (["--json", "--debug"], '["a", "z"]\n')]:
                argv = ["buildctl", "gateway", "models", "office", *flags]
                with patch.object(sys, "argv", argv), patch.object(sys, "stdout", io.StringIO()) as output, \
                        patch.object(sys, "stderr", io.StringIO()) as errors:
                    self.assertEqual(cli.main(), 0)
                    self.assertEqual(output.getvalue(), expected)
                    self.assertNotIn("fixture-secret", errors.getvalue())
                self.assertEqual(connection.request.call_args.args, ("GET", "/v1/models"))
                self.assertIsNone(connection.request.call_args.kwargs["body"])
                self.assertEqual(connection.request.call_args.kwargs["headers"]["Authorization"],
                                 "Bearer fixture-secret")
            gateway.configure_debug(False)
            response.status = 401
            with self.assertRaisesRegex(ValueError, "HTTP 401"):
                gateway.list_models("office")
            response.status = 200
            response.read.return_value = b'{"data":[{"id":null}]}'
            with self.assertRaisesRegex(ValueError, "invalid model ID"):
                gateway.list_models("office")

    def test_chat_probe_uses_researcher_without_executing_tools(self):
        self.profile.write_text(json.dumps({"base_url": "https://example.invalid/v1",
                                            "model": "base", "models": {"researcher": "private"}}))
        replies = [{"choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}]},
                   {"choices": [{"message": {"tool_calls": [
                       {"id": "ignored", "type": "function", "function": {
                           "name": "shell", "arguments": '{"command":"pwd"}'}}]}, "finish_reason": "tool_calls"}]}]
        with patch.object(sys, "argv", ["buildctl", "gateway", "test", "office"]), \
                patch.object(gateway, "_request_json", side_effect=replies) as send, \
                patch.object(subprocess, "run") as shell:
            self.assertEqual(cli.main(), 0)
            shell.assert_not_called()
            first, second = send.call_args_list
            self.assertEqual(first.args[:4], ("office", "POST", "/chat/completions", 60))
            self.assertEqual(first.args[4]["model"], "private")
            self.assertFalse(first.args[4]["stream"])
            self.assertNotIn("tools", first.args[4])
            self.assertEqual(second.args[4]["tools"], [gateway.SHELL])

    def test_close_timeout_preserves_completed_response(self):
        url = gateway.urlsplit("https://example.invalid/v1")
        with patch.object(gateway, "connect", return_value=(url, None, "fixture-token", rate_limit.Limits())), \
                patch.object(gateway, "HTTPSConnection") as https:
            connection = https.return_value
            connection.close.side_effect = TimeoutError(60, "Operation timed out")
            response = connection.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"choices":[{"message":{"content":"done"},"finish_reason":"stop"}]}'
            self.assertEqual(gateway.request("office", {}, 30)["content"], "done")
            connection.request.assert_called_once()
            response.status = 503
            with self.assertRaisesRegex(ValueError, "HTTP 503"):
                gateway.request("office", {}, 30)

    def test_stage_log_close_timeout_does_not_replay_request(self):
        from contextlib import contextmanager
        original = runner.NamedTemporaryFile
        report = "a" * 20845
        for failures in (1, 2):
            saves = []

            @contextmanager
            def temporary(**kwargs):
                with original(**kwargs) as output:
                    yield output
                saves.append(output.name)
                if 1 < len(saves) <= 1 + failures:
                    raise TimeoutError(60, "Operation timed out")

            with patch.object(runner, "NamedTemporaryFile", temporary), \
                    patch.object(gateway, "sandbox_command", return_value=[]), \
                    patch.object(gateway, "request", return_value={"content": report}) as request, \
                    patch.object(sys, "stderr", io.StringIO()) as errors:
                result = runner.agent(self.root, self.root, "research", "test", "private", 10,
                                      attempt=1, standalone=True, backend_gw="office")
            request.assert_called_once()
            self.assertEqual(result, report)
            self.assertEqual((self.root / "research.md").read_text(), report)
            if failures == 1:
                self.assertEqual((self.root / "research.log").read_text(), f"[AGENT]\n{report}\n\n")
                self.assertEqual(json.loads((self.root / "research.jsonl").read_text())["text"], report)
            else:
                self.assertIn("Could not save", errors.getvalue())
                self.assertFalse((self.root / "research.log").exists())

    def test_validator_429_reports_sanitized_details_without_retry(self):
        url = gateway.urlsplit("https://example.invalid/v1")
        with patch.object(gateway, "connect", return_value=(url, None, "fixture-token", rate_limit.Limits())) as connect, \
                patch.object(gateway, "sandbox_command", return_value=[]), \
                patch.object(gateway, "HTTPSConnection") as https:
            connection = https.return_value
            response = connection.getresponse.return_value
            response.status = 429
            response.getheader.return_value = "12"
            response.read.return_value = b'{"error":{"code":"concurrency_limit","message":"Busy fixture-token"}}'
            with self.assertRaisesRegex(gateway.CompletionError, "HTTP 429.*private.*concurrency_limit.*Retry after 12 seconds") as error:
                runner.agent(self.root, self.root, "validate", "goal", "private", 10,
                             attempt=1, standalone=True, backend_gw="office")
            connection.request.assert_called_once()
            connect.cache_clear.assert_not_called()
        log = (self.root / "validate.log").read_text()
        self.assertIn("concurrency_limit", log)
        self.assertNotIn("fixture-token", str(error.exception) + log)
        self.assertFalse((self.root / "validate.md").exists())

    def test_429_missing_details_and_retry_date(self):
        url = gateway.urlsplit("https://example.invalid/v1")
        with patch.object(gateway, "connect", return_value=(url, None, "fixture-token", rate_limit.Limits())), \
                patch.object(gateway, "HTTPSConnection") as https:
            response = https.return_value.getresponse.return_value
            response.status = 429
            response.read.return_value = b"<html>proxy page</html>"
            response.getheader.return_value = "Wed, 21 Oct 2026 07:28:00 GMT"
            with self.assertRaisesRegex(ValueError, "HTTP 429.*did not specify.*Retry at 2026-10-21T07:28:00"):
                gateway.request("office", {}, 10)
            response.getheader.return_value = "invalid"
            response.read.side_effect = TimeoutError()
            with self.assertRaisesRegex(ValueError, "HTTP 429.*did not specify"):
                gateway.request("office", {}, 10)

    def test_unauthorized_detached_socket_limits_error_read(self):
        url = gateway.urlsplit("https://example.invalid/v1")
        client, peer = socket.socketpair()
        with client, peer, patch.object(gateway, "HTTPSConnection") as https, \
                patch.object(gateway, "connect", return_value=(url, None, "fixture-token", rate_limit.Limits())), \
                patch.object(gateway, "Timer", side_effect=lambda delay, *args, **kwargs:
                             Timer(0.05 if delay == 3 else delay, *args, **kwargs)) as timers:
            connection = HTTPConnection("example.invalid")
            https.return_value = connection
            connection.connect = lambda: setattr(connection, "sock", client)
            peer.sendall(b"HTTP/1.0 401 Unauthorized\r\nContent-Length: 100\r\n\r\n{")
            with self.assertRaisesRegex(ValueError, "HTTP 401"):
                gateway.request("office", {}, 5)
            self.assertEqual(timers.call_args.args[0], 3)
            https.assert_called_once()

    def test_unauthorized_stops_before_another_lookup_or_request(self):
        tokens = [subprocess.CompletedProcess([], 0, token) for token in (b"initial", b"replacement")]
        with patch.object(subprocess, "run", side_effect=tokens) as lookup, \
                patch.object(gateway, "HTTPSConnection") as https:
            connection = https.return_value
            connection.getresponse.return_value.status = 401
            connection.getresponse.return_value.read.return_value = b'{"error":{"message":"API key locked"}}'
            with self.assertRaisesRegex(ValueError, "HTTP 401 for model review-model: API key locked"):
                gateway.request("office", {"model": "review-model"}, 30)
            lookup.assert_called_once()
            connection.request.assert_called_once()
            connection.close.assert_called_once()

    def test_unauthorized_message_filters_credentials(self):
        response = unittest.mock.Mock()
        response.read.return_value = b'{"error":"unauthorized","error_description":"Locked fixture-token Bearer other-secret"}'
        detail = gateway.gateway_error_message(response, "fixture-token")
        self.assertIn("Locked", detail)
        self.assertNotIn("fixture-token", detail)
        self.assertNotIn("other-secret", detail)
        response.read.return_value = b"Account locked"
        self.assertEqual(gateway.gateway_error_message(response, "fixture-token"), "Account locked")
        response.read.side_effect = TimeoutError()
        self.assertEqual(gateway.gateway_error_message(response, "fixture-token"), "")

    def test_incomplete_completion_diagnostics(self):
        for reason, message, expected in [
            ("length", {"content": "partial"}, "generation limit"),
            ("content_filter", None, "filtered"),
            ("stop", None, "expected a message object"),
            ("stop", {"refusal": "private details"}, "declined"),
            ("tool_calls", {}, "omitted"),
            (None, {}, "finish_reason=null"),
            ("unrecognized", {}, "finish_reason=unrecognized"),
        ]:
            data = {"choices": [{"message": message, "finish_reason": reason}]}
            with self.subTest(reason=reason), patch.object(gateway, "_request_json", return_value=data):
                with self.assertRaisesRegex(gateway.CompletionError, expected):
                    gateway.request("office", {}, 30)

    def test_builder_recovers_without_replaying_or_running_partial_commands(self):
        def tool(command, reason):
            call = {"id": "one", "type": "function", "function": {
                "name": "shell", "arguments": json.dumps({"command": command})}}
            return {"choices": [{"finish_reason": reason, "message": {"tool_calls": [call]}}]}

        responses = [tool("echo completed", "tool_calls"), tool("echo discarded", "length"),
                     {"choices": [{"finish_reason": "stop", "message": {"content": "complete report"}}]}]
        with patch.object(gateway, "_request_json", side_effect=responses) as send, \
                patch.object(gateway, "sandbox_command", return_value=[]), \
                patch.object(gateway, "run_shell", return_value=subprocess.CompletedProcess([], 0, b"completed")) as cmd:
            result = runner.agent(self.root, self.root, "build", "goal", "private", 10,
                                  attempt=1, standalone=True, backend_gw="office")
        self.assertEqual(result, "complete report")
        self.assertEqual(send.call_count, 3)
        cmd.assert_called_once()
        self.assertEqual(cmd.call_args.args[0][-1], "echo completed")
        messages = send.call_args.args[-1]["messages"]
        self.assertEqual([m["role"] for m in messages], ["user", "assistant", "tool", "user"])
        self.assertNotIn("echo discarded", json.dumps(messages))
        self.assertNotIn("echo discarded", (self.root / "build.log").read_text())

    def test_recovery_color_only_on_terminal(self):
        for tty, no_color in ((True, ""), (False, ""), (True, "1"), (False, "1")):
            stream = io.StringIO()
            stream.isatty = lambda: tty
            with self.subTest(tty=tty, no_color=no_color), patch.object(sys, "stderr", stream), \
                    patch.dict(os.environ, {"NO_COLOR": no_color}):
                gateway.warn("Retrying request (1/2).")
            expected = "[WARNING] Retrying request (1/2)."
            self.assertEqual(stream.getvalue(), (f"\033[31m{expected}\033[0m" if tty and not no_color else expected) + "\n")

    def test_builder_always_uses_offline_shell(self):
        with patch.object(gateway, "sandbox_command", return_value=[]) as sandbox, \
                patch.object(gateway, "run", return_value="done") as run:
            runner.agent(self.root, self.root, "build", "goal", "private", 10,
                         attempt=1, allow_network=True, backend_gw="office")
        sandbox.assert_called_once()
        self.assertEqual(sandbox.call_args.args, (self.root,))
        self.assertTrue(sandbox.call_args.kwargs["writable"])
        self.assertFalse(sandbox.call_args.kwargs["network"])
        self.assertIn(self.root, sandbox.call_args.kwargs["read_paths"])
        self.assertNotEqual(run.call_args.kwargs["home"], Path.home())
        self.assertFalse(run.call_args.kwargs["web_enabled"])

    def test_builder_generation_recovery_is_bounded(self):
        data = {"choices": [{"finish_reason": "length", "message": {"content": "partial draft"}}]}
        with patch.object(gateway, "_request_json", return_value=data) as send, \
                patch.object(gateway, "sandbox_command", return_value=[]):
            with self.assertRaisesRegex(gateway.GenerationLimit, "exhausted two"):
                runner.agent(self.root, self.root, "build", "goal", "private", 10,
                             attempt=1, standalone=True, backend_gw="office")
        self.assertEqual(send.call_count, 3)
        self.assertNotIn("partial draft", (self.root / "build.log").read_text())
        self.assertFalse((self.root / "build.md").exists())

    def test_failed_validator_logs_metadata_only(self):
        data = {"choices": [{"finish_reason": "length", "message": {"content": "private partial answer"}}]}
        with patch.object(gateway, "_request_json", return_value=data) as send, \
                patch.object(gateway, "sandbox_command", return_value=[]):
            with self.assertRaisesRegex(gateway.CompletionError, "finish_reason=length"):
                runner.agent(self.root, self.root, "validate", "private prompt", "private", 10,
                             attempt=2, standalone=True, backend_gw="office")
        send.assert_called_once()
        log = (self.root / "validate.log").read_text()
        self.assertIn("finish_reason=length", log)
        self.assertNotIn("private", log)
        self.assertFalse((self.root / "validate.md").exists())

    def test_sensitive_shell_arguments_are_rejected_before_execution(self):
        call = {"type": "function", "id": "1", "function": {
            "name": "shell", "arguments": json.dumps({"command": "example --password fake-secret"})}}
        with patch.object(gateway, "request", return_value={"tool_calls": [call]}), \
                patch.object(gateway, "run_shell") as shell:
            with self.assertRaisesRegex(ValueError, "Remove credentials"):
                gateway.run("office", "model", "test", 10, self.root, [], "", io.StringIO(),
                            runner.redact, str, network=False)
            shell.assert_not_called()

    def test_stage_transport_failure_is_logged_once(self):
        with patch.object(gateway, "request", side_effect=ValueError("connection failed password=dummy")) as send, \
                patch.object(gateway, "sandbox_command", return_value=[]), self.assertRaises(ValueError):
            runner.agent(self.root, self.root, "research", "private prompt", "fixture", 10,
                         attempt=1, standalone=True, backend_gw="office")
        send.assert_called_once()
        raw = (self.root / "research.jsonl").read_text()
        log = (self.root / "research.log").read_text()
        event = json.loads(raw)
        self.assertEqual((event["round"], event["phase"], event["category"]), (1, "request", "ValueError"))
        self.assertIn("[ERROR]", log)
        self.assertIn("connection failed", log)
        self.assertNotIn("dummy", log + raw)
        self.assertNotIn("private prompt", log + raw)

    def test_probe_and_stage_reject_invalid_messages(self):
        for message in ({"content": "  "}, {"content": []}, {"tool_calls": [{"id": "bad"}]},
                        {"tool_calls": "bad"}, {"content": "ok", "tool_calls": {}}):
            with self.subTest(message=message), patch.object(gateway, "request", return_value=message), \
                    patch.object(gateway, "run_shell") as shell:
                with self.assertRaises(ValueError):
                    gateway.test_model("office", "fixture", 10)
                with self.assertRaises(ValueError):
                    gateway.run("office", "fixture", "goal", 10, self.root, [], "", io.StringIO(),
                                runner.redact, str, network=False)
                shell.assert_not_called()

    def test_service_unavailable_reports_safe_reason_without_replay(self):
        url = gateway.urlsplit("https://example.invalid/v1")
        with patch.object(gateway, "connect", return_value=(url, None, "fixture-token", rate_limit.Limits())), \
                patch.object(gateway, "HTTPSConnection") as https:
            response = https.return_value.getresponse.return_value
            response.status = 503
            response.getheader.return_value = "5"
            response.read.return_value = b'{"error":{"message":"Busy fixture-token password=dummy"},"body":"private"}'
            with self.assertRaisesRegex(ValueError, "HTTP 503.*Busy.*Retry after 5 seconds") as caught:
                gateway.request("office", {"model": "fixture"}, 10)
            for secret in ("fixture-token", "dummy", "private"):
                self.assertNotIn(secret, str(caught.exception))
            https.return_value.request.assert_called_once()

    def test_invalid_second_call_rejects_entire_batch(self):
        valid = {"id": "one", "type": "function", "function": {"name": "shell", "arguments": '{"command":"pwd"}'}}
        reply = {"tool_calls": [valid, {"id": "bad"}]}
        with patch.object(gateway, "request", side_effect=[{"content": "OK"}, reply, reply]), \
                patch.object(gateway, "run_shell") as shell:
            with self.assertRaisesRegex(ValueError, "chat with shell tool advertised"):
                gateway.test_model("office", "fixture", 10)
            with self.assertRaises(ValueError):
                gateway.run("office", "fixture", "goal", 10, self.root, [], "", io.StringIO(),
                            runner.redact, str, network=False)
            shell.assert_not_called()

    def test_http_error_drops_unstructured_and_oversized_bodies(self):
        response = unittest.mock.Mock(status=502)
        for body in (b"private response", b'"private string"', b"<html>private</html>",
                     json.dumps({"message": "x"*17000}).encode()):
            response.read.return_value = body
            self.assertEqual(gateway.gateway_error_message(response, "fixture-token", structured_only=True), "")
        response.read.return_value = json.dumps({"message": "x"*600}).encode()
        self.assertEqual(len(gateway.gateway_error_message(response, "fixture-token", structured_only=True)), 512)

    def test_close_error_preserves_result_and_primary_failure(self):
        url = gateway.urlsplit("https://example.invalid/v1")
        with patch.object(gateway, "connect", return_value=(url, None, "fixture-token", rate_limit.Limits())), \
                patch.object(gateway, "HTTPSConnection") as https, patch.object(sys, "stderr", io.StringIO()) as stderr:
            client = https.return_value
            client.close.side_effect = OSError(5, "private text")
            response = client.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"data":[]}'
            self.assertEqual(gateway.list_models("office"), [])
            response.status = 503
            with self.assertRaisesRegex(ValueError, "HTTP 503"):
                gateway.list_models("office")
            self.assertEqual(client.request.call_count, 2)
            self.assertIn("close", stderr.getvalue())
            self.assertNotIn("private text", stderr.getvalue())
