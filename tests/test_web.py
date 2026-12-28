import io
import json
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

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
        with patch.object(web.PublicConnection, "request") as request, \
                patch.object(web.PublicConnection, "getresponse") as response:
            response.return_value.status = 302
            response.return_value.getheader.return_value = "http://localhost/"
            self.assertIn("error", web.lookup("fetch_url", "https://example.org/", 5))
            request.assert_called_once()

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
