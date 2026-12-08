"""Project HTML: the whitelist sanitizer, sections, plain text and single-line text (docs/projects.md §10.1).

Project documents meant for people are restricted, self-contained HTML *fragments* (the inside of ``<body>``).
Every write goes through :func:`sanitize_html`, an allow-list built on the standard library's
:class:`html.parser.HTMLParser`: the input is parsed into a small tree and serialized again, so the stored
fragment is always well formed (every element closed, every attribute quoted and escaped) and can never break
out of the shell :func:`wrap_document` puts around it. Scripts, event attributes, external URLs, forms, frames
and inline SVG never survive; what was removed is reported as ``warnings``.

Sections are the unit of concurrent editing (§10.2): top-level ``<section id>`` elements, or -- before a
document was normalized -- the runs that start at each top-level ``<h2>``. :func:`normalize_sections` wraps those
runs in ``<section id="s-…">`` once, so section ids stay stable afterwards. Markdown documents use ``##`` headings
as sections and are stored as written (the console renders Markdown safely).

No dependencies beyond the standard library; everything here is a pure function.
"""
from __future__ import annotations

import hashlib
import html
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from html.parser import HTMLParser

BLOCK_TAGS = frozenset(["section", "h1", "h2", "h3", "h4", "p", "div", "ul", "ol", "li", "dl", "dt", "dd", "table", "thead", "tbody", "tfoot", "tr", "th", "td", "caption", "pre", "code", "blockquote", "hr", "br", "figure", "figcaption", "details", "summary"])
INLINE_TAGS = frozenset(["span", "a", "strong", "b", "em", "i", "u", "s", "del", "ins", "mark", "sub", "sup", "small", "kbd", "abbr", "time"])
ALLOWED_TAGS = BLOCK_TAGS | INLINE_TAGS | {"img", "style"}
#: Removed together with everything inside them.
DROP_TAGS = frozenset(["script", "iframe", "object", "embed", "form", "input", "button", "link", "meta", "base", "svg", "math", "template", "noscript", "noembed", "noframes", "frame", "frameset", "applet", "audio", "video", "source", "track", "canvas", "portal", "select", "option", "textarea", "title", "head", "xmp", "plaintext"])
VOID_TAGS = frozenset(["br", "hr", "img", "input", "link", "meta", "base", "embed", "source", "track", "col", "area", "wbr", "param", "keygen", "frame"])
GLOBAL_ATTRS = frozenset(["id", "class", "title", "lang", "dir", "colspan", "rowspan", "align", "open", "datetime", "alt", "width", "height", "style"])
HEADINGS = ("h1", "h2", "h3", "h4")
#: ``data:`` images an ``<img src>`` (or a CSS ``url()``) may use.
DATA_IMAGE = re.compile(r"data:image/(?:png|jpeg|gif|webp|svg\+xml);base64,[a-z0-9+/=]*", re.IGNORECASE)
SAFE_HREF = re.compile(r"(?:https?:|mailto:|#)", re.IGNORECASE)
SECTION_ID = re.compile(r"[A-Za-z][\w-]{0,63}")
#: Bidirectional-text controls (U+202A-202E, U+2066-2069, LRM/RLM/ALM): stripped from single-line text.
BIDI = frozenset([*range(0x202A, 0x202F), *range(0x2066, 0x206A), 0x200E, 0x200F, 0x061C])

_WARN = {
    "tag": "已删除 <{}> 及其内容",
    "unwrap": "不支持的标签 <{}>：去掉了标签，保留文字",
    "event": "已删除事件属性 {}",
    "attr": "已删除不支持的属性 {}",
    "href": "已删除不安全的链接（只允许 http(s)、mailto 和 #锚点）",
    "img": "已删除图片：只允许内嵌的 data:image（png、jpeg、gif、webp、svg+xml）",
    "style": "只允许一个顶层 <style>，已删除多余的",
    "css": "已从样式中删除 {}",
    "id": "重复的 id「{}」已改名",
    "comment": "已删除 HTML 注释",
}


# -- single-line text (for prompts and titles, §6.3) ------------------------------------------------------------
def one_line(text: object, limit: int = 200) -> str:
    """``text`` on one line: control and bidi characters removed, whitespace collapsed, cut at ``limit``."""
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    chars = []
    for char in text:
        code = ord(char)
        if code in BIDI:
            continue
        if unicodedata.category(char) in ("Cc", "Cf", "Zl", "Zp"):
            chars.append(" ")
            continue
        chars.append(char)
    text = " ".join("".join(chars).split())
    if limit and len(text) > limit:
        text = text[:max(1, limit - 1)].rstrip() + "…"
    return text


def ascii_slug(text: str, limit: int = 40) -> str:
    """Lowercase ASCII letters, digits and single hyphens from ``text`` ('' when nothing ASCII is left)."""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")[:limit].strip("-")


def section_id_for(title: str, taken: set[str]) -> str:
    """``s-<ascii title>``; a title without ASCII letters gets a short hash of the title, so the id still only
    depends on the title. Duplicates get ``-2``, ``-3`` …; the result is added to ``taken``."""
    base = ascii_slug(title) or hashlib.sha1(title.encode()).hexdigest()[:6]
    base = "s-" + base
    candidate, number = base, 2
    while candidate.lower() in taken:
        candidate, number = f"{base}-{number}", number + 1
    taken.add(candidate.lower())
    return candidate


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


# -- CSS -----------------------------------------------------------------------------------------------------------
_CSS_COMMENT = re.compile(r"/\*.*?(?:\*/|$)", re.DOTALL)
_CSS_URL = re.compile(r"url\(\s*(['\"]?)(.*?)\1\s*\)", re.IGNORECASE | re.DOTALL)
_CSS_BAD = (
    (re.compile(r"expression\s*\(", re.IGNORECASE), "expression("),
    (re.compile(r"(?:-moz-)?behavior\s*:", re.IGNORECASE), "behavior"),
    (re.compile(r"-moz-binding", re.IGNORECASE), "-moz-binding"),
    (re.compile(r"(?:-webkit-)?image-set\s*\(", re.IGNORECASE), "image-set("),
    (re.compile(r"javascript\s*:", re.IGNORECASE), "javascript:"),
)
_FIXED = re.compile(r"position\s*:\s*fixed", re.IGNORECASE)


def _drop_at_rules(css: str, found: Counter) -> str:
    """Remove ``@import``/``@charset``/``@namespace`` statements and ``@font-face`` blocks."""
    out, index, length = [], 0, len(css)
    pattern = re.compile(r"@(import|charset|namespace|font-face)\b", re.IGNORECASE)
    while index < length:
        match = pattern.search(css, index)
        if match is None:
            out.append(css[index:])
            break
        out.append(css[index:match.start()])
        name = match.group(1).lower()
        found["@" + name] += 1
        if name == "font-face":
            brace = css.find("{", match.end())
            if brace < 0:
                break
            depth, cursor = 0, brace
            while cursor < length:
                if css[cursor] == "{":
                    depth += 1
                elif css[cursor] == "}":
                    depth -= 1
                    if depth == 0:
                        break
                cursor += 1
            index = cursor + 1
        else:
            end = css.find(";", match.end())
            index = length if end < 0 else end + 1
    return "".join(out)


def clean_css(css: str, found: Counter | None = None, *, inline: bool = False) -> str:
    """The CSS of a ``<style>`` element or ``style`` attribute without anything that loads or runs.

    Backslash escapes and comments are removed first, so ``u\\72l(`` or ``ur/**/l(`` cannot hide a token. Every
    ``url()`` that is not a ``data:image`` becomes ``none``. The CSP of ``/view`` (§10.3) blocks the same things
    again; this is the first of the two layers.
    """
    found = found if found is not None else Counter()
    if "\\" in css:
        # decode escapes the way a browser reads them (``u\72l(`` is ``url(``), then drop any backslash left
        def unescape(match: re.Match) -> str:
            if match.group(1):
                code = int(match.group(1), 16)
                return chr(code) if 0 < code <= 0x10FFFF and not 0xD800 <= code <= 0xDFFF else ""
            return match.group(2) or ""
        css = re.sub(r"\\(?:([0-9a-fA-F]{1,6})[ \t\n]?|(.)|$)", unescape, css, flags=re.DOTALL).replace("\\", "")
    if "/*" in css:
        css = _CSS_COMMENT.sub(" ", css)
    css = "".join(ch for ch in css if ch in "\t\n" or ord(ch) >= 32)
    if not inline:
        css = _drop_at_rules(css, found)
    elif "@" in css:
        found["@ 规则"] += 1
        css = css.replace("@", "")

    def url(match: re.Match) -> str:
        value = "".join(match.group(2).split())
        if DATA_IMAGE.fullmatch(value):
            return f'url("{value}")'
        found["url()"] += 1
        return "none"

    css = _CSS_URL.sub(url, css)
    if re.search(r"url\s*\(", css, re.IGNORECASE):   # an unterminated or odd url( the pattern above did not take
        found["url()"] += 1
        css = re.sub(r"url\s*\(", "none(", css, flags=re.IGNORECASE)
    for pattern, label in _CSS_BAD:
        if pattern.search(css):
            found[label] += 1
            css = pattern.sub("removed-", css)
    if _FIXED.search(css):
        found["position:fixed"] += 1
        css = _FIXED.sub("position:static", css)
    if not inline:
        css = css.replace("<", "\\3c ")   # never closes the <style> element it sits in
    return css.strip()


# -- the tree ------------------------------------------------------------------------------------------------------
@dataclass
class Element:
    tag: str
    attrs: list[tuple[str, str]] = field(default_factory=list)
    children: list[Element | str] = field(default_factory=list)

    def attr(self, name: str) -> str | None:
        for key, value in self.attrs:
            if key == name:
                return value
        return None

    def set_attr(self, name: str, value: str) -> None:
        self.attrs = [(key, val) for key, val in self.attrs if key != name] + [(name, value)]


Node = "Element | str"


def _url_key(value: str) -> str:
    """A URL as a browser would read its scheme: entity-decoded (the parser did that), without ASCII whitespace
    and control characters (``java\\tscript:``), lowercased."""
    return "".join(ch for ch in value if ord(ch) > 32 and ord(ch) != 127).lower()


class _Builder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Element("#root")
        self.stack: list[Element] = [self.root]
        self.skip: list[str] = []   # a dropped element we are inside of (its name, nested occurrences repeated)
        self.found: Counter = Counter()
        self.css: Counter = Counter()
        self.style_done = False

    # the parser's callbacks
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._start(tag, attrs, closed=False)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._start(tag, attrs, closed=True)

    def handle_endtag(self, tag: str) -> None:
        if self.skip:
            if tag == self.skip[-1]:
                self.skip.pop()
            return
        if tag not in ALLOWED_TAGS or tag in VOID_TAGS:
            return
        for depth in range(len(self.stack) - 1, 0, -1):
            if self.stack[depth].tag == tag:
                del self.stack[depth:]
                return

    def handle_data(self, data: str) -> None:
        if self.skip or not data:
            return
        parent = self.stack[-1]
        if parent.tag == "style":
            parent.children.append(data)
            return
        if parent.children and isinstance(parent.children[-1], str):
            parent.children[-1] += data
        else:
            parent.children.append(data)

    def handle_comment(self, data: str) -> None:
        if not self.skip:
            self.found[("comment", "")] += 1

    def handle_decl(self, decl: str) -> None:
        pass

    def unknown_decl(self, data: str) -> None:
        pass

    def handle_pi(self, data: str) -> None:
        pass

    # building
    def _start(self, tag: str, raw_attrs: list[tuple[str, str | None]], *, closed: bool) -> None:
        if self.skip:
            if tag == self.skip[-1] and not closed and tag not in VOID_TAGS:
                self.skip.append(tag)
            return
        if tag in DROP_TAGS:
            self.found[("tag", tag)] += 1
            if not closed and tag not in VOID_TAGS:
                self.skip.append(tag)
            return
        if tag == "style":
            if self.style_done or len(self.stack) > 1:
                self.found[("style", "")] += 1
                if not closed:
                    self.skip.append(tag)
                return
            self.style_done = True
            element = Element("style")
            self.stack[-1].children.append(element)
            if not closed:
                self.stack.append(element)
            return
        if tag not in ALLOWED_TAGS:
            if tag not in ("html", "body"):
                self.found[("unwrap", tag)] += 1
            return
        element = Element(tag, self._attrs(tag, raw_attrs))
        if tag == "img" and element.attr("src") is None:
            return
        self.stack[-1].children.append(element)
        if tag not in VOID_TAGS and not closed:
            self.stack.append(element)

    def _attrs(self, tag: str, raw: list[tuple[str, str | None]]) -> list[tuple[str, str]]:
        attrs: list[tuple[str, str]] = []
        seen: set[str] = set()
        for name, value in raw:
            name = name.lower()
            value = "" if value is None else value
            if name in seen:
                continue
            seen.add(name)
            if name.startswith("on"):
                self.found[("event", name)] += 1
            elif name == "href" and tag == "a":
                key = _url_key(value)
                if SAFE_HREF.match(key):
                    attrs.append(("href", value.strip()))
                else:
                    self.found[("href", "")] += 1
            elif name == "src" and tag == "img":
                key = "".join(value.split())
                if DATA_IMAGE.fullmatch(key):
                    attrs.append(("src", key))
                else:
                    self.found[("img", "")] += 1
            elif name == "style":
                css = clean_css(value, self.css, inline=True)
                if css:
                    attrs.append(("style", css))
            elif name == "dir":
                if value.strip().lower() in ("ltr", "rtl", "auto"):
                    attrs.append(("dir", value.strip().lower()))
            elif name == "id":
                value = "".join(value.split())[:64]
                if value:
                    attrs.append(("id", value))
            elif name in GLOBAL_ATTRS:
                attrs.append((name, value))
            elif name not in ("rel", "target", "xmlns"):
                self.found[("attr", name)] += 1
        if tag == "a" and any(key == "href" for key, _ in attrs):
            attrs += [("rel", "noopener noreferrer"), ("target", "_blank")]
        return attrs

    def finish(self) -> Element:
        self.close()
        style = next((child for child in self.root.children if isinstance(child, Element) and child.tag == "style"), None)
        if style is not None:
            css = clean_css("".join(child for child in style.children if isinstance(child, str)), self.css)
            style.children = [css] if css else []
            if not css:
                self.root.children.remove(style)
        return self.root


def parse(source: str) -> tuple[Element, list[str]]:
    """Sanitize ``source`` into a tree (its root is ``#root``) and the warnings for what was removed."""
    builder = _Builder()
    builder.feed(source)
    root = builder.finish()
    warnings = _warnings(builder.found, builder.css)
    warnings += _dedupe_ids(root)
    return root, warnings


def _warnings(found: Counter, css: Counter) -> list[str]:
    out: list[str] = []
    attrs = sorted(name for (kind, name) in found if kind == "attr")
    events = sorted(name for (kind, name) in found if kind == "event")
    for (kind, name), count in sorted(found.items()):
        if kind in ("attr", "event"):
            continue
        text = _WARN[kind].format(name)
        out.append(text if count == 1 else f"{text}（{count} 处）")
    if events:
        out.append(_WARN["event"].format("、".join(events[:10])))
    if attrs:
        out.append(_WARN["attr"].format("、".join(attrs[:10])))
    if css:
        out.append(_WARN["css"].format("、".join(sorted(css)[:10])))
    return out


def _walk(node: Element) -> Iterable[Element]:
    for child in node.children:
        if isinstance(child, Element):
            yield child
            yield from _walk(child)


def _dedupe_ids(root: Element) -> list[str]:
    seen: set[str] = set()
    renamed: list[str] = []
    for element in _walk(root):
        value = element.attr("id")
        if value is None:
            continue
        if value.lower() in seen:
            number = 2
            while f"{value}-{number}".lower() in seen:
                number += 1
            element.set_attr("id", f"{value}-{number}")
            renamed.append(value)
            value = f"{value}-{number}"
        seen.add(value.lower())
    return [_WARN["id"].format(name) for name in dict.fromkeys(renamed)]


def serialize(node: Element | str) -> str:
    if isinstance(node, str):
        return html.escape(node, quote=False)
    if node.tag == "#root":
        return "".join(serialize(child) for child in node.children)
    if node.tag == "style":
        return "<style>" + "".join(child for child in node.children if isinstance(child, str)) + "</style>"
    attrs = "".join(f' {name}="{html.escape(value, quote=True)}"' for name, value in node.attrs)
    if node.tag in VOID_TAGS:
        return f"<{node.tag}{attrs}>"
    return f"<{node.tag}{attrs}>" + "".join(serialize(child) for child in node.children) + f"</{node.tag}>"


def sanitize_html(source: str) -> tuple[str, list[str]]:
    """The allow-listed fragment and the warnings for what was removed (§10.1)."""
    root, warnings = parse(source)
    return serialize(root), warnings


# -- plain text ----------------------------------------------------------------------------------------------------
_TEXT_BREAK = frozenset(["section", "h1", "h2", "h3", "h4", "p", "div", "ul", "ol", "li", "dl", "dt", "dd", "table", "thead", "tbody", "tfoot", "tr", "caption", "pre", "blockquote", "hr", "br", "figure", "figcaption", "details", "summary"])


def node_text(node: Element | str) -> str:
    parts: list[str] = []

    def walk(item: Element | str) -> None:
        if isinstance(item, str):
            parts.append(item)
            return
        if item.tag == "style":
            return
        if item.tag == "img":
            alt = item.attr("alt")
            if alt:
                parts.append(f"[{alt}]")
            return
        if item.tag in ("td", "th"):
            parts.append(" ")
        if item.tag in _TEXT_BREAK:
            parts.append("\n")
        for child in item.children:
            walk(child)
        if item.tag in _TEXT_BREAK:
            parts.append("\n")

    walk(node)
    lines = (" ".join(line.split()) for line in "".join(parts).split("\n"))
    return "\n".join(line for line in lines if line)


def html_to_text(source: str) -> str:
    """The readable text of a fragment (for search and for agents)."""
    root, _ = parse(source)
    return node_text(root)


# -- sections --------------------------------------------------------------------------------------------------------
@dataclass
class Section:
    id: str
    title: str
    text: str          # the section's own source (HTML of the <section> element, or the Markdown lines)

    @property
    def hash(self) -> str:
        return content_hash(self.text)

    def info(self) -> dict:
        return {"id": self.id, "title": self.title, "hash": self.hash}


def _heading_text(element: Element) -> str:
    for child in _walk(element):
        if child.tag in HEADINGS:
            return one_line(node_text(child), 120)
    return ""


def normalize_sections(root: Element) -> list[str]:
    """Wrap a fragment's top-level ``<h2>`` runs in ``<section id>`` (in place) and give id-less top-level sections
    an id. Content before the first ``<h2>`` stays outside any section. Returns warnings (none today)."""
    taken = {element.attr("id").lower() for element in _walk(root) if element.attr("id")}
    children = root.children
    if any(isinstance(child, Element) and child.tag == "section" for child in children):
        for child in children:
            if isinstance(child, Element) and child.tag == "section" and not child.attr("id"):
                child.set_attr("id", section_id_for(_heading_text(child) or "section", taken))
        return []
    if not any(isinstance(child, Element) and child.tag == "h2" for child in children):
        return []
    out: list[Element | str] = []
    current: Element | None = None
    for child in children:
        if isinstance(child, Element) and child.tag == "h2":
            title = one_line(node_text(child), 120) or "section"
            current = Element("section", [("id", section_id_for(title, taken))])
            out.append(current)
        (current.children if current is not None else out).append(child)
    root.children = out
    return []


def html_sections(source: str) -> list[Section]:
    root, _ = parse(source)
    return _tree_sections(root)


def _tree_sections(root: Element) -> list[Section]:
    sections: list[Section] = []
    top = [child for child in root.children if isinstance(child, Element)]
    if any(child.tag == "section" for child in top):
        for child in top:
            if child.tag == "section" and child.attr("id"):
                sections.append(Section(child.attr("id"), _heading_text(child) or child.attr("id"), serialize(child)))
        return sections
    # an unnormalized fragment: sections start at each top-level <h2> (ids derived from titles)
    taken: set[str] = set()
    current: list[Element | str] | None = None
    title = ""
    for child in root.children:
        if isinstance(child, Element) and child.tag == "h2":
            if current is not None:
                sections.append(Section(section_id_for(title, taken), title, "".join(serialize(c) for c in current)))
            current, title = [child], one_line(node_text(child), 120) or "section"
        elif current is not None:
            current.append(child)
    if current is not None:
        sections.append(Section(section_id_for(title, taken), title, "".join(serialize(c) for c in current)))
    return sections


_FENCE = re.compile(r"^\s{0,3}(```|~~~)")


def md_sections(source: str) -> list[Section]:
    """``##`` headings outside fenced code; the text before the first one is not a section."""
    return [section for section in _md_split(source)[1]]


def _md_split(source: str) -> tuple[str, list[Section]]:
    lines = source.splitlines(keepends=True)
    preamble: list[str] = []
    sections: list[Section] = []
    taken: set[str] = set()
    fence: str | None = None
    current: list[str] | None = None
    title = ""

    def flush() -> None:
        if current is not None:
            sections.append(Section(section_id_for(title, taken), title, "".join(current)))

    for line in lines:
        marker = _FENCE.match(line)
        if marker:
            fence = None if fence == marker.group(1) else (fence or marker.group(1))
        if fence is None and not marker and re.match(r"^##\s+\S", line) and not line.startswith("###"):
            flush()
            current, title = [line], one_line(line[2:], 120) or "section"
            continue
        (current if current is not None else preamble).append(line)
    flush()
    return "".join(preamble), sections


def sections_of(source: str, fmt: str) -> list[Section]:
    return md_sections(source) if fmt == "md" else html_sections(source)


def section_infos(source: str, fmt: str) -> list[dict]:
    return [section.info() for section in sections_of(source, fmt)]


class SectionError(ValueError):
    """An edit names a section that is not there (``code`` is ``no_section``) or one that exists already."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _unwrap_section(content: str) -> tuple[list[Element | str], str | None, list[str]]:
    """Sanitized children for a section body: a lone top-level ``<section>`` in ``content`` is unwrapped (its id
    returned), anything else is taken as the body."""
    root, warnings = parse(content)
    meaningful = [child for child in root.children if not (isinstance(child, str) and not child.strip())]
    if len(meaningful) == 1 and isinstance(meaningful[0], Element) and meaningful[0].tag == "section":
        return meaningful[0].children, meaningful[0].attr("id"), warnings
    return root.children, None, warnings


def edit_html(source: str, op: str, section: str | None, content: str) -> tuple[str, list[str]]:
    """Apply a whole-document or section edit to a stored (sanitized, normalized) fragment.

    ``replace``: ``content`` is the new fragment. ``replace_section``: the section's body (or a whole
    ``<section>``; its id is kept). ``append_section``: a new section at the end; ``section`` names its id
    (otherwise derived from its first heading). ``delete_section``: ``content`` is ignored.
    Returns the new fragment (sanitized, sections normalized) and warnings."""
    if op == "replace":
        root, warnings = parse(content)
        normalize_sections(root)
        return serialize(root), warnings
    root, warnings = parse(source)
    normalize_sections(root)
    index = None
    if section:
        for position, child in enumerate(root.children):
            if isinstance(child, Element) and child.tag == "section" and (child.attr("id") or "").lower() == section.lower():
                index = position
                break
    if op == "delete_section":
        if index is None:
            raise SectionError("no_section", f"没有 id 为「{section}」的节")
        del root.children[index]
        return serialize(root), warnings
    children, inner_id, more = _unwrap_section(content)
    warnings += more
    if op == "replace_section":
        if index is None:
            raise SectionError("no_section", f"没有 id 为「{section}」的节")
        target = root.children[index]
        assert isinstance(target, Element)
        target.children = children
    elif op == "append_section":
        if index is not None:
            raise SectionError("section_exists", f"已经有 id 为「{section}」的节；改它用 replace_section")
        taken = {element.attr("id").lower() for element in _walk(root) if element.attr("id")}
        new = Element("section", children=children)
        wanted = section or inner_id
        if wanted and SECTION_ID.fullmatch(wanted) and wanted.lower() not in taken:
            new.set_attr("id", wanted)
        else:
            new.set_attr("id", section_id_for(_heading_text(new) or "section", taken))
        root.children.append(new)
    else:
        raise SectionError("bad_op", f"unknown op {op!r}")
    warnings += _dedupe_ids(root)
    return serialize(root), warnings


def edit_md(source: str, op: str, section: str | None, content: str) -> str:
    """The Markdown counterpart of :func:`edit_html` (sections are ``##`` headings; ids come from titles)."""
    if op == "replace":
        return content
    preamble, sections = _md_split(source)
    index = next((i for i, item in enumerate(sections) if section and item.id.lower() == section.lower()), None)
    if op == "delete_section":
        if index is None:
            raise SectionError("no_section", f"没有 id 为「{section}」的节")
        del sections[index]
    elif op == "replace_section":
        if index is None:
            raise SectionError("no_section", f"没有 id 为「{section}」的节")
        body = content if content.endswith("\n") else content + "\n"
        if not re.match(r"^##\s+\S", body):
            heading = sections[index].text.splitlines(keepends=True)[0]
            body = heading + body
        sections[index] = Section(sections[index].id, sections[index].title, body)
    elif op == "append_section":
        if index is not None:
            raise SectionError("section_exists", f"已经有 id 为「{section}」的节；改它用 replace_section")
        body = content if content.endswith("\n") else content + "\n"
        if not re.match(r"^##\s+\S", body):
            body = f"## {one_line(section or '新的一节', 120)}\n\n" + body
        sections.append(Section("", "", body))
    else:
        raise SectionError("bad_op", f"unknown op {op!r}")
    parts = [preamble] + [item.text if item.text.endswith("\n") else item.text + "\n" for item in sections]
    return "".join(parts)


def section_text(source: str, fmt: str, section: str) -> str | None:
    for item in sections_of(source, fmt):
        if item.id.lower() == section.lower():
            return item.text
    return None


def plain_text(source: str, fmt: str) -> str:
    return source if fmt == "md" else html_to_text(source)


# -- the /view shell (§10.3) -----------------------------------------------------------------------------------------
_SHELL_CSS = {
    "light": "--bg:#ffffff;--fg:#1f2328;--muted:#59636e;--line:#d1d9e0;--code:#f6f8fa;--link:#0969da;--mark:#fff8c5",
    "dark": "--bg:#0d1117;--fg:#e6edf3;--muted:#9198a1;--line:#3d444d;--code:#151b23;--link:#4493f8;--mark:#5c4b00",
}
_BASE_CSS = (
    "html{color-scheme:%(scheme)s}"
    "body{margin:0;padding:20px 24px 40px;background:var(--bg);color:var(--fg);"
    "font:15px/1.65 system-ui,-apple-system,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;"
    "overflow-wrap:anywhere}"
    "h1,h2,h3,h4{line-height:1.3;margin:1.4em 0 .5em}h1{font-size:1.6em}h2{font-size:1.3em;"
    "border-bottom:1px solid var(--line);padding-bottom:.25em}"
    "a{color:var(--link)}img{max-width:100%%;height:auto}"
    "pre,code,kbd{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:.9em}"
    "pre{background:var(--code);padding:12px;border-radius:6px;overflow:auto}"
    ":not(pre)>code{background:var(--code);padding:.1em .3em;border-radius:4px}"
    "table{border-collapse:collapse;margin:1em 0;display:block;overflow:auto}"
    "th,td{border:1px solid var(--line);padding:6px 10px;text-align:left}"
    "blockquote{margin:1em 0;padding:0 1em;color:var(--muted);border-left:3px solid var(--line)}"
    "mark{background:var(--mark);color:inherit}hr{border:0;border-top:1px solid var(--line)}"
    "section{margin:0 0 1.5em}details{margin:.5em 0}"
)


def wrap_document(fragment: str, *, title: str = "", theme: str = "light", fmt: str = "html") -> str:
    """The complete page ``/view`` serves: a fixed shell (charset, base typography, the chosen palette) around the
    sanitized fragment. A Markdown document is shown as preformatted text (the console renders Markdown itself)."""
    theme = theme if theme in _SHELL_CSS else "light"
    body = fragment if fmt == "html" else f'<pre style="white-space:pre-wrap">{html.escape(fragment)}</pre>'
    css = ":root{" + _SHELL_CSS[theme] + "}" + _BASE_CSS % {"scheme": theme}
    return ("<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<meta name=\"referrer\" content=\"no-referrer\">"
            f"<title>{html.escape(one_line(title, 120))}</title><style>{css}</style></head>"
            f"<body data-theme=\"{theme}\">{body}</body></html>")
