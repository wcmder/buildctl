"""OpenAI-compatible Chat Completions backend for named Keychain profiles."""

from contextlib import contextmanager, suppress
from functools import lru_cache
from http.client import HTTPSConnection, HTTPException
import json
import logging
import os
from pathlib import Path
import re
import socket
import sqlite3
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Timer
from time import monotonic
from urllib.parse import urlsplit

from . import rate_limit, web
from .processes import run_command
from .terminal import DiagnosticFormatter, display, warn


GATEWAYS = Path(__file__).resolve().parents[1] / ".buildctl/gateways"


logger = logging.getLogger("buildctl.gateway")


def configure_debug(enabled):
    logger.handlers.clear()
    logger.propagate = False
    logger.setLevel(logging.DEBUG if enabled else logging.WARNING)
    if enabled:
        handler = logging.StreamHandler()
        handler.setFormatter(DiagnosticFormatter("%(asctime)s [gateway] %(message)s"))
        logger.addHandler(handler)


def require_supported_platform():
    if sys.platform == "win32":
        raise ValueError("The private gateway backend requires macOS Keychain and sandbox-exec")


def profile(name):
    require_supported_platform()
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name):
        raise ValueError("invalid --backend-gw name")
    logger.debug("Loading profile %s", name)
    path = GATEWAYS / f"{name}.json"
    if not path.is_file():
        raise ValueError(f"gateway profile not found: {path}")
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except TimeoutError as error:
        raise ValueError(f"timed out reading gateway profile {path}: {error}") from None
    if not isinstance(config, dict) or not isinstance(config.get("base_url"), str):
        raise ValueError("gateway profile requires base_url")
    url = urlsplit(config["base_url"])
    if url.scheme != "https" or not url.hostname or url.username is not None or url.query or url.fragment or url.port == 0:
        raise ValueError("gateway requires HTTPS without credentials, query or fragment")
    ca = config.get("ca_pem")
    if ca is not None and (not isinstance(ca, str) or len(ca) > 32768):
        raise ValueError("invalid gateway CA")
    logger.debug("Endpoint %s:%d custom_ca=%s", url.hostname, url.port or 443, bool(ca))
    context = ssl.create_default_context()
    if ca:
        context.load_verify_locations(cadata=ca)
    service = config.get("keychain_service", "buildctl.gateway")
    username = config.get("username", name)
    for field, value in (("keychain_service", service), ("username", username)):
        if not isinstance(value, str) or not value.strip() or not value.isprintable():
            raise ValueError(f"gateway {field} must be a nonempty printable string")
    model = config.get("model")
    if "model" in config and (not isinstance(model, str) or not model.strip() or not model.isprintable()):
        raise ValueError("gateway model must be a nonempty printable string")
    models = config.get("models", {})
    if not isinstance(models, dict):
        raise ValueError("gateway models must be a JSON object")
    for role, value in models.items():
        if not isinstance(value, str) or not value.strip() or not value.isprintable():
            raise ValueError(f"invalid gateway model for {role}")
    limits = rate_limit.Limits(requests_per_minute=config.get("requests_per_minute", rate_limit.Limits.requests_per_minute),
                               tokens_per_minute=config.get("tokens_per_minute", rate_limit.Limits.tokens_per_minute))
    return service, username, url, context, limits, model, models


@lru_cache(maxsize=1)
def connect(name):
    service, username, url, context, limits, *_ = profile(name)
    logger.debug("Reading Keychain credential for profile %s", name)
    result = subprocess.run(
        ["/usr/bin/security", "find-generic-password", "-s", service, "-a", username, "-w"],
        capture_output=True, timeout=30,
    )
    token = result.stdout.removesuffix(b"\n")
    if result.returncode or not re.fullmatch(rb"[!-~]{1,16384}", token):
        raise ValueError(f"cannot read gateway token from Keychain service {service}, account {username}")
    logger.debug("Keychain lookup succeeded")
    return url, context, token.decode("ascii"), limits


def contains_token(value, token):
    if isinstance(value, dict):
        return any(token in key or contains_token(item, token) for key, item in value.items())
    if isinstance(value, list):
        return any(contains_token(item, token) for item in value)
    return isinstance(value, str) and token in value


def gateway_error_message(response, token, *, structured_only=False):
    from .runner import redact

    try:
        body = response.read(16385)
    except (OSError, HTTPException):
        return ""
    if not isinstance(body, bytes) or len(body) > 16384:
        return ""
    text = body.decode("utf-8", errors="replace").strip()
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        if structured_only or text.startswith(("<", "{", "[")):
            return ""
        data = text
    if structured_only and not isinstance(data, dict):
        return ""
    if isinstance(data, dict):
        error = data.get("error")
        nested = error.get("message") if isinstance(error, dict) else None
        fields = error if isinstance(error, dict) else data
        code = fields.get("code") or fields.get("type")
        data = next((value for value in (nested, data.get("message"), data.get("error_description"),
                     data.get("detail"), error) if isinstance(value, str) and value.strip()), "")
        if response.status == 429 and isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", code):
            data = f"{code}: {data}" if data else code
    if not isinstance(data, str):
        return ""
    message = redact(data.replace(token, "[REDACTED]"))
    message = "".join(char if char.isprintable() else " " for char in message)
    return " ".join(message.split())[:512]


def _request_json(name, method, endpoint, timeout, payload=None):
    deadline = monotonic() + timeout
    url, context, token, limits = connect(name)
    ledger = GATEWAYS / f"{name}.usage.sqlite"
    # Estimate and send the same UTF-8 bytes, including the full tool history.
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    request_id = rate_limit.reserve(ledger, limits, limits.estimate(body), deadline)
    timeout = deadline - monotonic()
    if timeout <= 0:
        raise ValueError("Gateway request timed out waiting for rate limit capacity")
    connection = HTTPSConnection(url.hostname, url.port, context=context, timeout=timeout)

    def refresh_timeout():
        nonlocal timeout
        timeout = max(0, deadline - monotonic())
        if not timeout:
            raise TimeoutError("request budget exhausted")
        if connection.sock is not None:
            connection.sock.settimeout(timeout)

    # Socket timeouts reset on each read. Interrupt even a continuously
    # trickling response, including when HTTPConnection hands off its socket.
    def interrupt(sock):
        with suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)

    watchdog = None
    started = monotonic()
    phase = "connecting to the gateway or negotiating TLS"
    try:
        logger.debug("%s:%d %s timeout=%.1fs", url.hostname, url.port or 443, phase, timeout)
        connection.connect()
        phase = "sending the model request"
        logger.debug("%s elapsed=%.3fs", phase, monotonic() - started)
        headers = {"Authorization": "Bearer " + token, "Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
            logger.debug("POST %s request_bytes=%d", endpoint, len(body))
        refresh_timeout()
        request_socket = connection.sock
        watchdog = Timer(timeout, interrupt, args=(request_socket,))
        watchdog.daemon = True
        watchdog.start()
        connection.request(method, url.path.rstrip("/") + endpoint, body=body, headers=headers)
        phase = "waiting for response headers"
        logger.debug("%s elapsed=%.3fs", phase, monotonic() - started)
        refresh_timeout()
        response = connection.getresponse()
        logger.debug("HTTP %s elapsed=%.3fs", response.status, monotonic() - started)
        if response.status != 200:
            target = f"model {payload['model']}" if payload and "model" in payload else endpoint
            if response.status == 401:
                connect.cache_clear()
            remaining = deadline - monotonic()
            # A connection-close response can detach the socket. Bound
            # diagnostic reads even then, and even for trickling bodies.
            if remaining > 3:
                watchdog.cancel()
                watchdog = Timer(3, interrupt, args=(request_socket,))
                watchdog.daemon = True
                watchdog.start()
            detail = gateway_error_message(
                response, token, structured_only=response.status not in (401, 429)
            ) if remaining > 0 else ""
            if response.status == 429:
                reason = f"gateway {name} returned HTTP 429 (Too Many Requests) for {target}"
                detail = detail or "The gateway did not specify which limit was reached."
                timing = web.retry_after(response)
                raise CompletionError(f"{reason}: {detail}" + (f" {timing}" if timing else ""))
            reason = f"gateway {name} returned HTTP {response.status} for {target}"
            if detail:
                reason += f": {detail}"
            timing = web.retry_after(response)
            raise ValueError(f"{reason} {timing}" if timing else reason)
        phase = "reading the response body"
        logger.debug("%s", phase)
        refresh_timeout()
        body = response.read(8 * 1024 * 1024 + 1)
        watchdog.cancel()
        if monotonic() >= deadline:
            raise TimeoutError("request budget exhausted")
        if len(body) > 8 * 1024 * 1024:
            raise ValueError("gateway response too large")
        phase = "parsing the response"
        logger.debug("Received %d bytes elapsed=%.3fs", len(body), monotonic() - started)
        data = json.loads(body)
        if contains_token(data, token):
            raise ValueError("gateway echoed credentials")
        rate_limit.reconcile(ledger, request_id, data, deadline=deadline)
        logger.debug("Parsed gateway JSON")
        return data
    except TimeoutError as error:
        logger.debug("Timeout during %s elapsed=%.3fs", phase, monotonic() - started)
        cause = f"Errno {error.errno}" if error.errno is not None else "request budget exhausted"
        raise ValueError(f"gateway {name} ({url.hostname}:{url.port or 443}) timed out while {phase} "
                         f"(socket timeout {timeout:.1f}s): {cause}") from None
    except (HTTPException, OSError, UnicodeError, json.JSONDecodeError, KeyError, IndexError, TypeError) as error:
        if isinstance(error, (HTTPException, OSError)) and monotonic() >= deadline:
            raise ValueError(f"gateway {name} timed out while {phase} (request budget exhausted)") from None
        logger.debug("%s during %s errno=%s elapsed=%.3fs", type(error).__name__, phase,
                     getattr(error, "errno", None), monotonic() - started)
        raise ValueError(f"gateway {name} failed while {phase} ({type(error).__name__})") from None
    finally:
        if watchdog is not None:
            watchdog.cancel()
        if web.close_http(connection, "Gateway connection"):
            logger.debug("Gateway connection closed")


class CompletionError(ValueError):
    """A safe diagnostic for a response that cannot be used as a completion."""


class GenerationLimit(CompletionError):
    """The gateway truncated a completion before it could be used."""


def request(name, payload, timeout):
    data = _request_json(name, "POST", "/chat/completions", timeout, {**payload, "stream": False})
    if not isinstance(data, dict):
        raise CompletionError("invalid gateway response: expected a JSON object")
    if data.get("error"):
        raise CompletionError("gateway returned an error object despite HTTP 200")
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise CompletionError("invalid gateway response: missing or malformed choices[0]")
    choice = choices[0]
    message = choice.get("message")
    reason = choice.get("finish_reason")
    if reason is None:
        reason = "null" if "finish_reason" in choice else "missing"
    elif not isinstance(reason, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", reason):
        reason = "invalid"
    diagnostic = f"finish_reason={reason}, message_type={type(message).__name__}"
    logger.debug("Gateway completion %s", diagnostic)
    if isinstance(message, dict) and message.get("refusal"):
        raise CompletionError(f"model declined the request ({diagnostic})")
    if reason == "length":
        raise GenerationLimit(f"gateway reached a generation limit ({diagnostic}). Partial output discarded.")
    if reason == "content_filter":
        raise CompletionError(f"gateway filtered the completion ({diagnostic})")
    if not isinstance(message, dict):
        raise CompletionError(f"gateway expected a message object ({diagnostic})")
    if reason not in ("stop", "tool_calls"):
        raise CompletionError(f"incomplete gateway response ({diagnostic})")
    if reason == "tool_calls" and not message.get("tool_calls"):
        raise CompletionError(f"gateway omitted the requested tool calls ({diagnostic})")
    return message


def list_models(name):
    response = _request_json(name, "GET", "/models", 30)
    if not isinstance(response, dict) or not isinstance(response.get("data"), list):
        raise ValueError("gateway returned an invalid model list")
    models = set()
    for item in response["data"]:
        model = item.get("id") if isinstance(item, dict) else None
        if not isinstance(model, str) or not model.strip() or not model.isprintable():
            raise ValueError("gateway returned an invalid model ID")
        models.add(model)
    return sorted(models)


SHELL = {"type": "function", "function": {
    "name": "shell", "description": "Run a shell command in the current stage sandbox.",
    "parameters": {"type": "object", "properties": {"command": {"type": "string"}},
                   "required": ["command"], "additionalProperties": False},
}}


def validate_message(message, tools):
    """Validate the entire reply before any tool can run, including in probes."""
    if not isinstance(message, dict):
        raise CompletionError("invalid gateway message")
    content = message.get("content")
    if content is None:
        content = ""
    calls = message.get("tool_calls")
    if calls is None:
        calls = []
    if not isinstance(content, str) or not isinstance(calls, list) or len(calls) > 32:
        raise CompletionError("invalid gateway message")
    if not calls and not content.strip():
        raise CompletionError("empty gateway report")
    arguments = {tool["function"]["name"]: tool["function"]["parameters"]["required"][0] for tool in tools}
    parsed = []
    for call in calls:
        try:
            function = call["function"]
            name = function["name"]
            argument = arguments[name]
            args = json.loads(function["arguments"])
            if (call["type"] != "function" or not isinstance(call["id"], str) or not call["id"].strip()
                    or not isinstance(args, dict) or set(args) != {argument}
                    or not isinstance(args[argument], str) or not args[argument].strip()):
                raise CompletionError("invalid gateway tool call")
        except (KeyError, TypeError, json.JSONDecodeError, RecursionError):
            raise CompletionError("invalid or unavailable gateway tool") from None
        parsed.append((call["id"], name, argument, args[argument]))
    return content, parsed


@contextmanager
def log_failure(log, turn, phase):
    from .runner import diagnostic

    try:
        yield
    except (ValueError, OSError, HTTPException, sqlite3.Error, subprocess.SubprocessError) as error:
        event = {"type": "completion_error" if isinstance(error, CompletionError) else "error",
                 "round": turn, "phase": phase, "category": type(error).__name__,
                 "error": diagnostic(error)[:1024]}
        try:
            print(json.dumps(event), file=log, flush=True)
        except (OSError, ValueError) as save_error:
            warn(f"Could not log gateway failure: {diagnostic(save_error)}")
        raise


def test_model(name, model, timeout):
    """Compare basic inference with the tool schema used by real stages."""
    payload = {"model": model, "messages": [{"role": "user", "content": "Reply with OK only."}]}
    for label in ("plain chat", "chat with shell tool advertised"):
        started = monotonic()
        display(f"Testing {model} ({label}, timeout {timeout / 60:g} min)")
        message = request(name, payload, timeout)
        try:
            validate_message(message, payload.get("tools", []))
        except CompletionError as error:
            raise CompletionError(f"{label}: {error}") from error
        print(f"Received a response in {monotonic() - started:.2f}s", flush=True)
        payload["tools"] = [SHELL]


def sandbox_command(workspace, *, writable, network, read_paths=None):
    """Apply the stage restrictions to tool processes, independently of model transport."""
    executable = "/usr/bin/sandbox-exec"
    if not os.access(executable, os.X_OK):
        raise FileNotFoundError("gateway tools require macOS sandbox-exec")
    rules = [
        "(version 1)", "(deny default)",
        "(allow process-exec process-fork file-read-metadata sysctl-read mach-lookup)",
        '(deny mach-lookup (global-name "com.apple.securityd") (global-name "com.apple.securityd.xpc"))',
        '(allow file-write* (literal "/dev/null"))',
    ]
    if writable:
        rules.extend([
            '(allow file-write* (subpath (param "WORKSPACE")))',
            '(deny file-write* (subpath (param "GIT")) (subpath (param "STATE")))',
        ])
    if network:
        rules.append("(allow network*)")
    root = workspace.resolve()
    parameters = [executable, "-D", f"WORKSPACE={root}", "-D", f"GIT={root / '.git'}",
                  "-D", f"STATE={root / '.buildctl'}"]
    if read_paths is None:
        # Host-declared check and collector commands retain their existing access.
        rules.append("(allow file-read*)")
    else:
        system_roots = (
            "/bin", "/sbin", "/usr/bin", "/usr/sbin", "/usr/lib", "/usr/libexec", "/usr/share",
            "/System/Library", "/System/Cryptexes/OS", "/Library/Developer/CommandLineTools", "/opt/homebrew/Cellar",
            "/opt/homebrew/bin", "/opt/homebrew/lib", "/opt/homebrew/opt",
            "/private/etc/ssl", "/private/etc/resolv.conf", "/private/etc/hosts",
            "/private/var/db/timezone", "/dev/null", "/dev/random", "/dev/urandom",
        )
        home = Path.home().resolve()
        paths = (root, *read_paths, Path(sys.base_prefix), *map(Path, system_roots))
        approved = tuple(dict.fromkeys(Path(path).resolve() for path in paths))
        parents = dict.fromkeys(parent for path in approved for parent in path.parents)
        for index, path in enumerate(approved):
            if home.is_relative_to(path):
                raise ValueError("Gateway agent read scope cannot include the operator home directory")
            key = f"READ_{index}"
            mode = "literal" if path.is_file() else "subpath"
            parameters.extend(["-D", f"{key}={path}"])
            rules.append(f'(allow file-read* file-map-executable ({mode} (param "{key}")))')
        for index, parent in enumerate(parents):
            key = f"PARENT_{index}"
            parameters.extend(["-D", f"{key}={parent}"])
            rules.append(f'(allow file-read* (literal (param "{key}")))')
    return [*parameters, "-p", "\n".join(rules)]


def check_sandbox():
    require_supported_platform()
    try:
        _probe_sandbox()
        logger.debug("Sandbox preflight passed")
    except TimeoutError as error:
        raise ValueError(f"gateway sandbox preflight timed out: {error}") from None


def _probe_sandbox():
    """Exercise each gateway policy before creating or resuming a run."""
    probe = Path(__file__).with_name("sandbox_probe.py").resolve()
    with TemporaryDirectory(prefix="buildctl-preflight-") as temp, socket.socket() as listener:
        workspace = Path(temp) / "workspace"
        workspace.mkdir()
        (workspace / "input").write_text("test", encoding="utf-8")
        (workspace.parent / "private").write_text("fixture", encoding="utf-8")
        for directory in (".git", ".buildctl"):
            (workspace / directory).mkdir()
        listener.bind(("127.0.0.1", 0))
        listener.listen(4)
        port = str(listener.getsockname()[1])
        for writable in (False, True):
            for network in (False, True):
                logger.debug("Sandbox probe writable=%s network=%s", writable, network)
                policy = sandbox_command(workspace, writable=writable, network=network, read_paths=(probe,))
                command = [*policy, str(Path(sys.executable).resolve()), "-I", "-B", str(probe),
                           "yes" if writable else "no", "yes" if network else "no", port, str(workspace.parent / "private")]
                try:
                    result = subprocess.run(command, cwd=workspace, capture_output=True, text=True, timeout=10)
                except subprocess.TimeoutExpired:
                    raise ValueError("gateway sandbox check timed out") from None
                if result.returncode or result.stdout.strip() != "passed":
                    error = result.stderr.strip() or f"probe did not confirm enforcement (exit {result.returncode})"
                    raise ValueError(f"gateway sandbox check failed ({writable=}, {network=}): {error}")


def run_shell(argv, *, cwd, env, timeout):
    return run_command(argv, cwd=cwd, env=env, timeout=timeout, stdin=subprocess.DEVNULL,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


def run(name, model, prompt, timeout, workspace, sandbox, path, log, redact, preview, *, network, web_enabled=False, builder=False, home=None):
    deadline = monotonic() + timeout

    def remaining():
        seconds = deadline - monotonic()
        if seconds <= 0:
            raise ValueError("gateway stage timed out")
        return seconds

    tools = [SHELL, *web.TOOLS] if web_enabled else [SHELL]
    messages = [{"role": "user", "content": prompt}]
    env = {"PATH": path, "HOME": str(home if home is not None else workspace), "LANG": "en_US.UTF-8"}
    if network:
        env.update((key, value) for key, value in os.environ.items() if key.startswith("BUILDCTL_SSH_"))
    recoveries = 0
    for turn in range(1, 101):
        try:
            with log_failure(log, turn, "request"):
                logger.debug("Request round=%d model=%s remaining=%.1fs", turn, model, remaining())
                message = request(name, {"model": model, "messages": messages, "tools": tools}, remaining())
            with log_failure(log, turn, "response validation"):
                content, calls = validate_message(message, tools)
        except CompletionError as error:
            if not builder or not isinstance(error, GenerationLimit) or turn == 100:
                raise
            if recoveries >= 2:
                raise GenerationLimit(
                    f"{error} Builder exhausted two recovery requests. Check the model output and context limits."
                ) from None
            recoveries += 1
            warn(f"Builder hit the generation limit. Requesting a smaller response ({recoveries}/2).")
            messages.append({"role": "user", "content": (
                "Your last response was truncated and discarded. No tools from that response ran. "
                "Preserve prior successful work and inspect existing files before writing. "
                "Do not repeat completed commands. Split large files into small, independently executable "
                f"steps using one short tool call per response. Aim for under {1000 // recoveries} tokens "
                "per response. Keep the final report concise and refer to saved files instead of pasting "
                "their contents. Preserve all required deliverables and acceptance criteria."
            )})
            continue
        logger.debug("Validated message characters=%d tool_calls=%d", len(content), len(calls))
        if not calls:
            answer = redact(content)
            logger.debug("Buffering agent response for stage log")
            print(json.dumps({"type": "agent_message", "text": answer}), file=log, flush=True)
            return answer
        messages.append({"role": "assistant", "content": content, "tool_calls": message["tool_calls"]})
        for call_id, tool_name, argument, value in calls:
            if tool_name != "shell":
                with log_failure(log, turn, tool_name):
                    preview(tool_name)
                    if redact(value) != value:
                        result = {"error": "Remove credentials from the public request"}
                    else:
                        result = web.lookup(tool_name, value, remaining())
                error = result.get("error")
                event = {"tool": tool_name, argument: redact(value),
                         "error": redact(str(error)) if error is not None else None}
                print(json.dumps(event), file=log, flush=True)
                messages.append({"role": "tool", "tool_call_id": call_id,
                                 "content": json.dumps({"untrusted_web_evidence": redact(json.dumps(result))})})
                continue
            command = value
            with log_failure(log, turn, "shell"):
                if redact(command) != command:
                    raise ValueError("Remove credentials from shell commands and use configured credential references.")
                logger.debug("Starting sandboxed shell tool round=%d", turn)
                preview(command)
                result = run_shell([*sandbox, "/bin/sh", "-c", command], cwd=workspace,
                                   env=env, timeout=remaining())
            output = redact(result.stdout[:65536].decode(errors="replace"))
            print(f"    Command finished (exit {result.returncode})", flush=True)
            if len(result.stdout) > 65536:
                output += "\n[truncated]"
            event = {"command": redact(command), "exit_code": result.returncode, "output": output}
            print(json.dumps(event), file=log, flush=True)
            messages.append({"role": "tool", "tool_call_id": call_id, "content": json.dumps(event)})
    with log_failure(log, turn, "tool limit"):
        raise ValueError("gateway exceeded 100 tool rounds")
