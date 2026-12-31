"""Public documentation tools for gateway research and independent validation."""

from contextlib import suppress
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from http.client import HTTPSConnection, HTTPException
from ipaddress import ip_address
import json
import os
import re
import ssl
import socket
from threading import Timer
from time import monotonic
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from .terminal import warn


def close_http(resource, label):
    """Keep cleanup failures from replacing a response or causing a retry."""
    try:
        resource.close()
    except (OSError, HTTPException) as error:
        warn(f"{label} close failed ({type(error).__name__}, errno={getattr(error, 'errno', None)})")
        return False
    return True


def tool(name, argument, description):
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": {argument: {"type": "string"}},
                       "required": [argument], "additionalProperties": False},
    }}


TOOLS = [
    tool("web_search", "query", "Search public web sources with generic public terms only. No private data."),
    tool("fetch_url", "url", "Read a public HTTPS documentation page. No credentials or private URLs."),
]


class PublicSourceError(ValueError):
    """A bounded diagnostic that may be returned to the model."""


class PublicConnection(HTTPSConnection):
    def connect(self):
        # Connect to the checked address while retaining the original TLS hostname.
        addresses = socket.getaddrinfo(self.host, 443, type=socket.SOCK_STREAM)
        for family, kind, protocol, _, address in addresses:
            ip = ip_address(address[0])
            if not ip.is_global or ip.is_multicast or getattr(ip, "ipv4_mapped", None):
                raise PublicSourceError("Only public web addresses are allowed")
        deadline = getattr(self, "deadline", None)
        for family, kind, protocol, _, address in addresses:
            with socket.socket(family, kind, protocol) as sock:
                sock.settimeout(min(self.timeout, remaining_time(deadline)) if deadline is not None else self.timeout)
                try:
                    sock.connect(address)
                except OSError:
                    continue
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                return
        raise PublicSourceError("Public web connection failed")


def remaining_time(deadline):
    seconds = deadline - monotonic()
    if seconds <= 0:
        raise TimeoutError("Web request timed out")
    return seconds


def interrupt_read(sock):
    with suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)


def retry_after(response):
    value = response.getheader("Retry-After")
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if re.fullmatch(r"[0-9]{1,10}", value):
        return f"Retry after {int(value)} seconds."
    try:
        when = parsedate_to_datetime(value)
    except (ValueError, TypeError, OverflowError):
        return ""
    return f"Retry at {when.isoformat()}." if when.tzinfo else ""


def read_url(url, deadline, *, brave_key=None):
    for _ in range(5):
        parts = urlsplit(url)
        if (parts.scheme != "https" or not parts.hostname or parts.username is not None
                or parts.port not in (None, 443) or "%" in parts.hostname or len(url) > 8192):
            raise PublicSourceError("Expected a public HTTPS URL on port 443 without credentials")
        connection = PublicConnection(parts.hostname, 443, timeout=min(remaining_time(deadline), 15))
        connection.deadline = deadline
        headers = {"User-Agent": "buildctl/0.1", "Accept-Encoding": "identity"}
        if brave_key:
            headers["X-Subscription-Token"] = brave_key
        watchdog = response = None
        try:
            connection.connect()
            seconds = remaining_time(deadline)
            sock = connection.sock
            sock.settimeout(min(seconds, 15))
            # Keep the socket even if HTTPConnection detaches a connection-close response.
            watchdog = Timer(seconds, interrupt_read, args=(sock,))
            watchdog.daemon = True
            watchdog.start()
            path = parts.path or "/"
            if parts.query:
                path += "?" + parts.query
            connection.request("GET", path, headers=headers)
            response = connection.getresponse()
            remaining_time(deadline)
            if not brave_key and response.status in (301, 302, 303, 307, 308):
                location = response.getheader("Location")
                if not location:
                    raise PublicSourceError("Missing redirect URL")
                url = urljoin(url, location)
                continue
            if response.status != 200:
                timing = retry_after(response)
                raise PublicSourceError(f"Public source returned HTTP {response.status} {timing}".rstrip())
            mime = response.headers.get_content_type()
            if not mime.startswith("text/") and mime not in ("application/json", "application/xhtml+xml"):
                raise PublicSourceError("Unsupported document format. Use an HTML or text source.")
            body = response.read(4 * 1024 * 1024 + 1)
            remaining_time(deadline)
            if len(body) > 4 * 1024 * 1024:
                raise PublicSourceError("Document exceeds 4 MiB")
            return url, mime, body.decode(response.headers.get_content_charset() or "utf-8", "replace")
        except (OSError, HTTPException) as error:
            if monotonic() >= deadline:
                raise TimeoutError("Web request timed out") from error
            raise
        finally:
            if watchdog is not None:
                watchdog.cancel()
            if response is not None:
                close_http(response, "Public response")
            close_http(connection, "Public connection")
    raise PublicSourceError("Too many web redirects")


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text = []
        self.results = []
        self.hidden = 0
        self.link = None

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self.hidden += 1
        if tag == "a":
            attrs = dict(attrs)
            if "result__a" in (attrs.get("class") or "").split():
                href = attrs.get("href") or ""
                url = parse_qs(urlsplit(href).query).get("uddg", [href])[0]
                self.link = {"title": "", "url": url}

    def handle_data(self, data):
        if not self.hidden:
            self.text.append(data)
            if self.link is not None:
                self.link["title"] += data

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript"):
            self.hidden = max(0, self.hidden - 1)
        if tag == "a" and self.link is not None:
            self.results.append(self.link)
            self.link = None


def search(query, deadline):
    key = os.environ.get("BUILDCTL_BRAVE_API_KEY")
    if key:
        url = "https://api.search.brave.com/res/v1/web/search?" + urlencode({"q": query, "count": 8})
        _, _, body = read_url(url, deadline, brave_key=key)
        items = json.loads(body).get("web", {}).get("results", [])
        return [{"title": item["title"], "url": item["url"]} for item in items[:8]]
    url = "https://html.duckduckgo.com/html/?" + urlencode({"q": query})
    _, _, body = read_url(url, deadline)
    page = Page()
    page.feed(body)
    if not page.results:
        raise PublicSourceError("Search returned no usable links. Try a known primary source with fetch_url.")
    return page.results[:8]


def lookup(name, value, timeout):
    deadline = monotonic() + timeout
    try:
        if name == "web_search":
            if not 1 <= len(value.strip()) <= 400:
                raise PublicSourceError("Use a search query of 1 to 400 characters")
            return {"results": search(value, deadline)}
        url, mime, body = read_url(value, deadline)
        if mime in ("text/html", "application/xhtml+xml"):
            page = Page()
            page.feed(body)
            body = " ".join(page.text)
        text = " ".join(body.split())
        return {"url": url, "text": text[:24000], "truncated": len(text) > 24000}
    except socket.gaierror:
        return {"error": "Public source DNS lookup failed"}
    except TimeoutError:
        return {"error": "Public web request timed out"}
    except ssl.SSLError:
        return {"error": "Public source TLS negotiation failed"}
    except HTTPException:
        return {"error": "Invalid or incomplete public HTTP response"}
    except OSError:
        return {"error": "Public source connection failed"}
    except (LookupError, TypeError, AttributeError, UnicodeError, json.JSONDecodeError):
        return {"error": "Unable to parse the public source response"}
    except PublicSourceError as error:
        return {"error": str(error)[:200]}
    except ValueError:
        return {"error": "Invalid public URL or response format"}
