"""Turn a fetched document into text whose changes mean something.

An official page re-renders every day: new cookie banner, new "last updated"
stamp, a rotated promo in the sidebar. Hashing the raw HTML would open a review
item every morning, and researchers would learn to ignore the queue. So before
hashing, we keep only the main content and drop the known noise.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from html.parser import HTMLParser

# Elements whose text is never the content we watch.
_SKIP_TAGS = {
    "script",
    "style",
    "noscript",
    "svg",
    "template",
    "nav",
    "header",
    "footer",
    "aside",
    "form",
    "iframe",
}
_BLOCK_TAGS = {
    "p",
    "div",
    "section",
    "article",
    "main",
    "li",
    "ul",
    "ol",
    "table",
    "tr",
    "td",
    "th",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "br",
    "dt",
    "dd",
    "dl",
    "blockquote",
    "pre",
}
_VOID_TAGS = {
    "br",
    "hr",
    "img",
    "input",
    "meta",
    "link",
    "area",
    "base",
    "col",
    "embed",
    "source",
    "track",
    "wbr",
}

# Lines that change without the content changing.
_NOISE_LINES = [
    re.compile(r"^(last|page)\s+(updated|modified|reviewed|changed)\b", re.I),
    re.compile(r"^(published|updated)\s*:?\s*\d", re.I),
    re.compile(r"^(this page was|content last)\b", re.I),
    re.compile(r"\bcookies?\b.*\b(accept|consent|settings|preferences)\b", re.I),
    re.compile(r"^(skip to (main )?content|back to top|print this page|share this page)$", re.I),
    re.compile(r"^©|\bcopyright\b\s*\d{4}", re.I),
]
_WHITESPACE = re.compile(r"[ \t ​]+")


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip_depth = 0
        self.in_main = False
        self.main_parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP_TAGS:
            if tag not in _VOID_TAGS:
                self.skip_depth += 1
            return
        if tag == "main" or dict(attrs).get("role") == "main":
            self.in_main = True
        if tag in _BLOCK_TAGS:
            self._emit("\n")

    def handle_endtag(self, tag):
        if tag in _SKIP_TAGS:
            self.skip_depth = max(0, self.skip_depth - 1)
            return
        if tag == "main":
            self.in_main = False
        if tag in _BLOCK_TAGS:
            self._emit("\n")

    def handle_data(self, data):
        if self.skip_depth == 0:
            self._emit(data)

    def _emit(self, text: str):
        self.parts.append(text)
        if self.in_main:
            self.main_parts.append(text)


def _clean_lines(text: str) -> str:
    lines = []
    for raw in text.splitlines():
        line = _WHITESPACE.sub(" ", raw).strip()
        if not line or any(pattern.search(line) for pattern in _NOISE_LINES):
            continue
        lines.append(line)
    return "\n".join(lines)


def html_to_text(html: str) -> str:
    """Main content as clean lines. Uses ``<main>`` when the page has one."""
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    main = "".join(parser.main_parts)
    return _clean_lines(main if main.strip() else "".join(parser.parts))


def json_to_text(raw: str) -> str:
    """Canonical JSON: key order and spacing never register as a change."""
    return json.dumps(json.loads(raw), sort_keys=True, indent=1, ensure_ascii=False)


def csv_to_text(raw: str) -> str:
    """Rows sorted, so a register re-exported in a new order is not a change."""
    rows = list(csv.reader(io.StringIO(raw)))
    if not rows:
        return ""
    header, body = rows[0], sorted(rows[1:])
    return "\n".join(",".join(cell.strip() for cell in row) for row in [header, *body])


def normalize(content: str, content_type: str) -> str:
    content_type = (content_type or "").split(";")[0].strip().lower()
    if content_type in ("application/json", "text/json") or content_type.endswith("+json"):
        return json_to_text(content)
    if content_type in ("text/csv", "application/csv"):
        return csv_to_text(content)
    if content_type in ("text/html", "application/xhtml+xml") or "<html" in content[:2000].lower():
        return html_to_text(content)
    return _clean_lines(content)


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
