import io
import json
from pathlib import Path
import socket
import tempfile
from threading import Event, Thread
from time import monotonic
import unittest
from unittest.mock import Mock, patch

from buildctl import gateway, runner, web


class WebTools(unittest.TestCase):
    def test_role_and_mode_access(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(gateway, "sandbox_command", return_value=[]):
            for stage in ("research", "plan", "build", "execute", "validate", "review", "summary"):
                for offline in (True, False):
                    with patch.object(gateway, "request", return_value={"content": "done"}) as request:
                        runner.agent(Path(tmp), Path(tmp), stage, "test", "model", 10, attempt=1,
                                     standalone=True, offline=offline, backend_gw="office")
                        names = {tool["function"]["name"] for tool in request.call_args.args[1]["tools"]}
                        expected = {"shell"}
                        if not offline and stage in ("research", "validate"):
                            expected.update(("web_search", "fetch_url"))
                        self.assertEqual(names, expected)

    def test_gateway_dispatch_and_denial(self):
        call = {"type": "function", "id": "1", "function": {
            "name": "web_search", "arguments": json.dumps({"query": "AWS VPN"})}}
        with patch.object(gateway, "request", side_effect=[
                {"tool_calls": [call]}, {"tool_calls": [call]}, {"content": "done"}]) as request, \
                patch.object(web, "lookup", return_value={"results": [{"title": "source"}]}) as lookup:
            args = ("office", "private", "test", 20, Path.cwd(), [], "", io.StringIO(), str, str)
            with self.assertRaisesRegex(ValueError, "unavailable"):
                gateway.run(*args, network=False)
            lookup.assert_not_called()
            gateway.run(*args, network=False, web_enabled=True)
            lookup.assert_called_once()
            self.assertIn("source", request.call_args.args[1]["messages"][-1]["content"])

    def test_public_urls_only(self):
        for url in ("http://example.org", "https://127.0.0.1/", "https://[::1]/",
                    "https://user:pass@example.org", "https://example.org:8080"):
            self.assertIn("error", web.lookup("fetch_url", url, 5))
        with patch.object(socket, "getaddrinfo", return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 443))]):
            self.assertIn("error", web.lookup("fetch_url", "https://example.org", 5))

    def test_redirect_rechecks_address(self):
        def connect(connection):
            connection.sock = Mock()

        with patch.object(web.PublicConnection, "connect", connect), \
                patch.object(web.PublicConnection, "request") as request, \
                patch.object(web.PublicConnection, "getresponse") as response:
            response.return_value.status = 302
            response.return_value.getheader.return_value = "http://localhost/"
            self.assertIn("error", web.lookup("fetch_url", "https://example.org/", 5))
            request.assert_called_once()

    def test_trickling_response_cannot_exceed_deadline(self):
        finished = Event()
        client, server = socket.socketpair()
        with client, server:
            def serve():
                try:
                    server.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
                                   b"Connection: close\r\n\r\n")
                    for _ in range(100):
                        if finished.wait(0.01):
                            break
                        server.sendall(b"x")
                    server.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

            def connect(connection):
                connection.sock = client

            worker = Thread(target=serve)
            worker.start()
            started = monotonic()
            try:
                with patch.object(web.PublicConnection, "connect", connect):
                    with self.assertRaisesRegex(TimeoutError, "Web request timed out"):
                        web.read_url("https://example.org/", started + 0.2)
                self.assertLess(monotonic() - started, 1.5)
            finally:
                finished.set()
                worker.join(timeout=1)

    def test_extract_public_text(self):
        html = "<script>ignored()</script><p>Documentation &amp; examples</p>"
        with patch.object(web, "read_url", return_value=("https://example.org", "text/html", html)):
            result = web.lookup("fetch_url", "https://example.org", 5)
            self.assertEqual(result["text"], "Documentation & examples")

    def test_search_providers(self):
        page = '<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.org">Docs</a>'
        with patch.dict(web.os.environ, {"BUILDCTL_BRAVE_API_KEY": ""}), \
                patch.object(web, "read_url", return_value=("", "text/html", page)):
            self.assertEqual(web.lookup("web_search", "example", 5)["results"][0]["url"], "https://example.org")
        body = '{"web":{"results":[{"title":"Docs","url":"https://example.org"}]}}'
        with patch.dict(web.os.environ, {"BUILDCTL_BRAVE_API_KEY": "fixture"}), \
                patch.object(web, "read_url", return_value=("", "application/json", body)) as read:
            self.assertEqual(web.lookup("web_search", "example", 5)["results"][0]["title"], "Docs")
            self.assertEqual(read.call_args.kwargs["brave_key"], "fixture")

    def test_lookup_distinguishes_safe_failure_categories(self):
        for error, label in ((socket.gaierror("private"), "DNS"), (TimeoutError("private"), "timed out"),
                             (web.HTTPException("private"), "HTTP"), (ConnectionError("private"), "connection"),
                             (json.JSONDecodeError("private", "", 0), "parse")):
            with self.subTest(label=label), patch.object(web, "read_url", side_effect=error):
                message = web.lookup("fetch_url", "https://example.invalid", 5)["error"]
                self.assertIn(label, message)
                self.assertNotIn("private", message)
                self.assertLessEqual(len(message), 200)

    def test_http_retry_hint_omits_body_and_malformed_url_text(self):
        with patch.object(web, "PublicConnection") as client:
            response = client.return_value.getresponse.return_value
            response.status = 503
            response.getheader.return_value = "12"
            message = web.lookup("fetch_url", "https://example.invalid/", 5)["error"]
            self.assertIn("HTTP 503", message)
            self.assertIn("Retry after 12 seconds", message)
            response.read.assert_not_called()
        result = web.lookup("fetch_url", "https://example.invalid:private-value/", 5)
        self.assertNotIn("private-value", result["error"])

    def test_both_close_failures_preserve_http_status(self):
        with patch.object(web, "PublicConnection") as client, patch("sys.stderr", io.StringIO()) as err:
            response = client.return_value.getresponse.return_value
            response.status = 503
            response.close.side_effect = OSError("private")
            client.return_value.close.side_effect = OSError("private")
            message = web.lookup("fetch_url", "https://example.invalid/", 5)["error"]
            self.assertIn("HTTP 503", message)
            client.return_value.close.assert_called_once()
            self.assertIn("close", err.getvalue())
            self.assertNotIn("private", err.getvalue())
