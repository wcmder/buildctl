"""Render local Markdown destinations without changing surrounding text."""

import os
from pathlib import Path
import re
from urllib.parse import quote, unquote


# Tokenize before rewriting so literal brackets and code never start a destination.
_START = re.compile(
    r"(?P<block>^ {0,3}(?P<fence>`{3,}|~{3,})[^\n]*\n|^(?: {4}|\t)[^\n]*)"
    r"|(?P<escaped>\\[^\n])|(?P<ticks>`+)"
    r"|(?P<reference>^ {0,3}\[[^\]\n]+\]:[ \t]*)"
    r"|(?P<open>\[)|(?P<close>\](?:\([ \t]*)?)|(?P<blank>\n[ \t]*\n)", re.MULTILINE)
_END = re.compile(r"""(?:\s+(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\((?:\\.|[^)\\])*\)))?\s*\)""")
_WINDOWS_DRIVE = re.compile(r"^[a-zA-Z]:[/\\]")
_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


def _destination(text, start, inline):
    if text.startswith("<", start):
        end = text.find(">", start + 1)
        return (start + 1, end) if end >= 0 else (start, start)
    depth = 0
    end = start
    while end < len(text):
        char = text[end]
        if char == "\\" and end + 1 < len(text):
            end += 2
            continue
        if char.isspace():
            # Some agent paths contain unescaped spaces. Keep an optional title separate.
            if not inline or char in "\n\r" or text[end:].lstrip().startswith(('"', "'", "(", ")")):
                break
        if char == "(":
            depth += 1
        elif char == ")":
            if depth == 0:
                break
            depth -= 1
        end += 1
    return start, end


def _destinations(text):
    cursor = 0
    depth = 0
    while match := _START.search(text, cursor):
        cursor = match.end()
        if fence := match["fence"]:
            closing = re.compile(r"^ {0,3}" + fence[0] + "{" + str(len(fence)) + r",}[ \t]*\r?$", re.M)
            end = closing.search(text, cursor)
            cursor = end.end() if end else len(text)
            depth = 0
        elif match["block"] or match["blank"]:
            depth = 0
        elif ticks := match["ticks"]:
            end = re.compile(r"(?<!`)" + ticks + r"(?!`)").search(text, cursor)
            if end and "\n\n" not in text[cursor:end.start()]:
                cursor = end.end()
        elif match["open"]:
            depth += 1
        elif match["reference"]:
            start, end = _destination(text, cursor, False)
            if end > start:
                yield start, end
                cursor = end
        elif match["close"] and depth:
            depth -= 1
            if match["close"] == "]":
                continue
            start, end = _destination(text, cursor, True)
            suffix = end + int(start != cursor)
            closing = _END.match(text, suffix)
            if end > start and closing:
                yield start, end
                cursor = closing.end()


def _mapped(path, mapping):
    for parent in (path, *path.parents):
        if parent in mapping:
            return mapping[parent] / path.relative_to(parent)
    return path


def _external(url):
    return url.startswith(("#", "?", "//")) or (
        _SCHEME.match(url) and not (os.name == "nt" and _WINDOWS_DRIVE.match(url))
    )


def _local_path(raw, root):
    decoded = unquote(re.sub(r"\\([()\\])", r"\1", raw), errors="strict")
    path = Path(os.path.normpath(decoded))
    if root is not None and not path.is_absolute():
        if path.parts[:2] == ("runs", root.name):
            return root.joinpath(*path.parts[2:])
        return Path(os.path.normpath(root / path))
    return path


def deliverable_label(label, path, target):
    """Remove a redundant absolute filename from a visible link label."""
    for absolute in dict.fromkeys((str(path), str(target))):
        for suffix in (f"({absolute})", f"`{absolute}`", absolute):
            if label == suffix or label.endswith(" " + suffix):
                title = label.removesuffix(suffix).rstrip(" :—–-")
                return title or ("Final solution" if target.name == "solution.md" else target.name)
    return label


def unique_deliverables(text, files, root):
    """Normalize labels and remove repeated single-link entries for run files."""
    seen = set()
    lines = []
    for line in text.splitlines(keepends=True):
        if re.match(r"^ {0,3}(?:[-*+]|[0-9]+[.)])[ \t]+\[", line):
            links = list(_destinations(line))
            if len(links) == 1:
                start, end = links[0]
                url = line[start:end]
                if not _external(url):
                    raw = re.split(r"[?#]", url, maxsplit=1)[0]
                    try:
                        path = _local_path(raw, root)
                    except UnicodeDecodeError:
                        path = None
                    if path is not None and path.is_relative_to(root):
                        target = _mapped(path, files)
                        key = (target, url[len(raw):])
                        if key in seen:
                            continue
                        seen.add(key)
                        opening = line.index("[") + 1
                        closing = line.rfind("](", opening, start)
                        if closing != -1:
                            label = line[opening:closing]
                            label = deliverable_label(label, path, target)
                            line = line[:opening] + label + line[closing:]
        lines.append(line)
    return "".join(lines)


def render(text, files, *, root=None, output=None, historical=None):
    """Map local destinations through public names and optionally back to fixed evidence."""
    def rewrite(url):
        if not url or _external(url):
            return url
        raw = re.split(r"[?#]", url, maxsplit=1)[0]
        try:
            path = _local_path(raw, root)
        except UnicodeDecodeError:
            return url
        if root is None and not path.is_absolute():
            return url
        if root is not None and not path.is_relative_to(root):
            return url
        target = _mapped(path, files)
        if historical:
            target = _mapped(target, historical)
        if output is not None:
            try:
                target = Path(os.path.relpath(target, output))
            except ValueError:  # Paths on different Windows volumes.
                return url
        elif target == path:
            return url
        safe = "/:" if os.name == "nt" and target.drive else "/"
        return quote(target.as_posix(), safe=safe) + url[len(raw):]

    parts = []
    cursor = 0
    for start, end in _destinations(text):
        parts.extend((text[cursor:start], rewrite(text[start:end])))
        cursor = end
    return "".join(parts) + text[cursor:]
