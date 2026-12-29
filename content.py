"""The card content core: ProseMirror/TipTap documents in, HTML/plain-text out.

``question`` and ``answer`` are stored as ProseMirror JSON — the format the TipTap
editor produces and the one portable format every client can share (web today, a
browser extension and React Native later). This module is the single server-side
place that understands that schema:

- :func:`render_doc` — ProseMirror JSON → HTML (for the study view and list previews)
- :func:`doc_to_text` — ProseMirror JSON → plain text (search, "has answer?")
- :func:`doc_to_markdown` — ProseMirror JSON → Markdown (what the AI pipeline reads)
- :func:`markdown_to_doc` — Markdown → ProseMirror JSON (topic texts, the pipeline's
  generated cards, the GitBook import)
- :class:`CardRepository` — CRUD over the ``cards`` table
"""

from __future__ import annotations

import html as _html
import re
import time
import uuid

from sqlalchemy import func
from sqlmodel import Session, select

from gitbook.models import Card

# ------------------------------------------------------------------- rendering

_MARK_TAGS = {"bold": "strong", "italic": "em", "code": "code", "strike": "s"}


def text_to_doc(text: str) -> dict:
    """A minimal ProseMirror doc wrapping a single plain-text paragraph."""
    if not text:
        return {"type": "doc", "content": []}
    return {"type": "doc", "content": [
        {"type": "paragraph", "content": [{"type": "text", "text": text}]}
    ]}


def _node_text(node: dict) -> str:
    if node.get("type") == "text":
        return node.get("text", "")
    return "".join(_node_text(child) for child in node.get("content", []))


def _list_start(node: dict) -> int:
    """The first number of an ``orderedList`` (TipTap's ``start`` attr, 1 when absent)."""
    start = (node.get("attrs") or {}).get("start")
    return 1 if start is None else int(start)


def _render_text(node: dict) -> str:
    text = _html.escape(node.get("text", ""))
    for mark in node.get("marks", []):
        kind = mark.get("type")
        if kind in _MARK_TAGS:
            tag = _MARK_TAGS[kind]
            text = f"<{tag}>{text}</{tag}>"
        elif kind == "link":
            href = _html.escape(mark.get("attrs", {}).get("href", ""), quote=True)
            text = f'<a href="{href}" target="_blank" rel="noopener">{text}</a>'
    return text


# A picture drawn as text: a ```diagram block holding an <svg>. Its colours are the names
# of the app's palette ("$text"), so one drawing suits both themes: the phone app puts the
# theme's colour in (mobile/src/ui/diagram.tsx), a browser takes the fallback after the comma.
DIAGRAM = "diagram"
_DIAGRAM_COLOURS = {
    "bg": "#ffffff", "surface": "#ffffff", "surface2": "#f3f1f8", "line": "#e7e4ef",
    "lineStrong": "#d6d1e3", "text": "#15131c", "dim": "#5d5a68", "faint": "#97939f",
    "accent": "#7c4dff", "accentInk": "#6a3cf0", "gold": "#ffbf1f", "goldInk": "#8a5f00",
    "onGold": "#1a1400", "good": "#2fbf71", "bad": "#ef5a5a", "warn": "#ff8a3d",
}


def _diagram(node: dict) -> tuple[str, str] | None:
    """The (svg, title) of a ``diagram`` code block; ``None`` when it is no such block or
    its SVG does not parse, and then it shows as the code it is."""
    from xml.etree import ElementTree

    if (node.get("type") != "codeBlock"
            or (node.get("attrs") or {}).get("language") != DIAGRAM):
        return None
    svg = _node_text(node).strip()
    if "<!" in svg:   # no doctype, no entities: nothing here for the parser to expand
        return None
    try:
        root = ElementTree.fromstring(svg)
    except ElementTree.ParseError:
        return None
    ns = "{http://www.w3.org/2000/svg}"
    if root.tag != ns + "svg":   # without the namespace a browser draws nothing
        return None
    return svg, " ".join((root.findtext(ns + "title") or "").split())


def _render_diagram(svg: str, title: str) -> str:
    from urllib.parse import quote

    svg = re.sub(r"\$([a-zA-Z0-9]+)", lambda m: f"var(--{m[1]},{_DIAGRAM_COLOURS[m[1]]})"
                 if m[1] in _DIAGRAM_COLOURS else m[0], svg)
    return (f'<img class="diagram" src="data:image/svg+xml,{quote(svg, safe="/:=,()-;. ")}" '
            f'alt="{_html.escape(title, quote=True)}">')


def _render_node(node: dict) -> str:
    kind = node.get("type")
    if kind == "text":
        return _render_text(node)

    attrs = node.get("attrs", {})
    if kind == "codeBlock":
        if diagram := _diagram(node):
            return _render_diagram(*diagram)
        lang = attrs.get("language") or ""
        cls = f' class="language-{_html.escape(lang, quote=True)}"' if lang else ""
        return f"<pre><code{cls}>{_html.escape(_node_text(node))}</code></pre>"
    if kind == "horizontalRule":
        return "<hr>"
    if kind == "hardBreak":
        return "<br>"
    if kind == "image":
        src = _html.escape(attrs.get("src", ""), quote=True)
        alt = _html.escape(attrs.get("alt") or "", quote=True)
        return f'<img src="{src}" alt="{alt}">'

    children = "".join(_render_node(child) for child in node.get("content", []))
    if kind == "paragraph":
        return f"<p>{children}</p>"
    if kind == "heading":
        level = min(max(int(attrs.get("level", 1)), 1), 6)
        return f"<h{level}>{children}</h{level}>"
    if kind == "bulletList":
        return f"<ul>{children}</ul>"
    if kind == "orderedList":
        start = _list_start(node)
        return f'<ol start="{start}">{children}</ol>' if start != 1 else f"<ol>{children}</ol>"
    if kind == "listItem":
        return f"<li>{children}</li>"
    if kind == "blockquote":
        return f"<blockquote>{children}</blockquote>"
    if kind == "table":
        return f"<table><tbody>{children}</tbody></table>"
    if kind == "tableRow":
        return f"<tr>{children}</tr>"
    if kind in ("tableCell", "tableHeader"):
        tag = "th" if kind == "tableHeader" else "td"
        span = ""
        if int(attrs.get("colspan") or 1) > 1:
            span += f' colspan="{int(attrs["colspan"])}"'
        if int(attrs.get("rowspan") or 1) > 1:
            span += f' rowspan="{int(attrs["rowspan"])}"'
        return f"<{tag}{span}>{children}</{tag}>"
    return children  # doc or unknown wrapper — just emit children


def render_doc(doc: dict | None) -> str:
    if not doc:
        return ""
    return "".join(_render_node(child) for child in doc.get("content", []))


_BLOCK_TYPES = {
    "paragraph", "heading", "codeBlock", "blockquote", "listItem", "horizontalRule",
    "tableCell", "tableHeader", "tableRow", "hardBreak",
}


def doc_to_text(doc: dict | None) -> str:
    """Plain text with block boundaries as newlines — for search and emptiness checks."""
    if not doc:
        return ""

    parts: list[str] = []

    def walk(node: dict) -> None:
        if node.get("type") == "text":
            parts.append(node.get("text", ""))
            return
        if diagram := _diagram(node):   # its title, not its source
            parts.append(diagram[1] + "\n")
            return
        if node.get("type") == "image":
            parts.append((node.get("attrs") or {}).get("alt") or "")
        for child in node.get("content", []):
            walk(child)
        if node.get("type") in _BLOCK_TYPES:
            parts.append("\n")

    walk(doc)
    return " ".join("".join(parts).split())


def doc_to_markdown(doc: dict | None) -> str:
    """ProseMirror JSON → Markdown, structure and code intact.

    Not a duplicate of :func:`doc_to_text`, which ends by collapsing every run of
    whitespace — right for search and "does this card have an answer?", fatal for a
    pipeline prompt: a code sample arrives as one unreadable line and the model is asked
    to reason about mangled Python.

    This is the inverse of :func:`markdown_to_doc` and the pipeline's input format:
    fenced code keeps its newlines and language, headings keep their level, lists stay
    lists. Unknown node types fall back to their text, so a document is never silently
    emptied.
    """
    if not doc:
        return ""

    # Markdown nests marks, ProseMirror puts a flat list on every text node, so the
    # same bold run arrives as several nodes and marking each one separately emits
    # ``**a****`b`**`` — four asterisks, which renders as literal asterisks. The fix is
    # to rebuild the nesting: one mark is opened around the whole run of nodes that
    # carry it. ``code`` nests innermost whatever order it was stored in, because the
    # inside of a backtick span is literal and ``` `**x**` ``` shows the asterisks.
    NESTING = {"link": 0, "bold": 1, "italic": 2, "strike": 3, "code": 4}

    def _key(mark: dict) -> tuple:
        kind = mark.get("type")
        if kind == "link":
            return (kind, (mark.get("attrs") or {}).get("href", ""))
        return (kind,)

    def _open_close(mark: dict) -> tuple[str, str]:
        kind = mark.get("type")
        if kind == "bold":
            return "**", "**"
        if kind == "italic":
            return "*", "*"
        if kind == "code":
            return "`", "`"
        if kind == "strike":
            return "~~", "~~"
        if kind == "link":
            href = (mark.get("attrs") or {}).get("href", "")
            return "[", f"]({href})"
        return "", ""

    def render(spans: list[tuple[str, list]]) -> str:
        out = []
        index = 0
        while index < len(spans):
            text, marks = spans[index]
            if not marks:
                out.append(text)
                index += 1
                continue
            outer = marks[0]
            key = _key(outer)
            end = index + 1
            while end < len(spans) and any(_key(m) == key for m in spans[end][1]):
                end += 1
            inner = [(t, [m for m in ms if _key(m) != key]) for t, ms in spans[index:end]]
            opener, closer = _open_close(outer)
            out.append(f"{opener}{render(inner)}{closer}")
            index = end
        return "".join(out)

    def inline(nodes: list) -> str:
        spans: list[tuple[str, list]] = []
        for node in nodes or []:
            if node.get("type") == "hardBreak":
                spans.append(("  \n", []))
                continue
            if node.get("type") == "image":
                spans.append((_image_markdown(node), []))
                continue
            text = node.get("text", "")
            if not text:
                # An inline node we do not know: keep any text it holds.
                text = _node_text(node)
            marks = sorted(node.get("marks", []) or [],
                           key=lambda m: NESTING.get(m.get("type"), 9))
            spans.append((text, marks))
        return render(spans)

    def block(node: dict, depth: int = 0) -> list[str]:
        kind = node.get("type")
        children = node.get("content") or []
        pad = "  " * depth

        if kind == "paragraph":
            return [pad + inline(children)]
        if kind == "heading":
            level = int((node.get("attrs") or {}).get("level", 1))
            return ["#" * max(1, min(level, 6)) + " " + inline(children)]
        if kind == "codeBlock":
            language = (node.get("attrs") or {}).get("language") or ""
            code = _node_text(node).rstrip("\n")
            return [f"```{language}", code, "```"]
        if kind == "blockquote":
            inner = []
            for child in children:
                inner += block(child, depth)
            return ["> " + line if line else ">" for line in inner]
        if kind in ("bulletList", "orderedList"):
            # An item's blocks are indented to the width of its own marker ("1. " is three
            # columns): less than that and Markdown closes the list at a code block, and
            # the next item starts a new one. Code keeps its own indentation and newlines.
            lines = []
            for index, item in enumerate(children, start=_list_start(node)):
                marker = "- " if kind == "bulletList" else f"{index}. "
                item_lines = []
                for child in item.get("content") or []:
                    rendered = "\n".join(block(child)).split("\n")
                    if child.get("type") != "codeBlock":
                        rendered = [line for line in rendered if line.strip()]
                    elif not item_lines:
                        rendered = [""] + rendered
                    item_lines += rendered
                if not any(line.strip() for line in item_lines):
                    continue
                lines.append((pad + marker + item_lines[0]).rstrip())
                lines += [pad + " " * len(marker) + line if line.strip() else ""
                          for line in item_lines[1:]]
            return lines
        if kind == "table":
            return _table_markdown(children, inline)
        if kind == "horizontalRule":
            return ["---"]
        if kind == "image":
            return [_image_markdown(node)]
        if kind == "text":
            return [pad + inline([node])]

        lines = []
        for child in children:
            lines += block(child, depth)
        return lines

    blocks: list[str] = []
    for node in doc.get("content") or []:
        rendered = [line for line in block(node)]
        if rendered:
            blocks.append("\n".join(rendered))
    return "\n\n".join(b for b in blocks if b.strip())


def _image_markdown(node: dict) -> str:
    attrs = node.get("attrs") or {}
    src = attrs.get("src") or ""
    # Inline base64 would bury the prompt in megabytes of data URL.
    return f"![{attrs.get('alt') or 'image'}]({'<data>' if src.startswith('data:') else src})"


def _table_markdown(rows: list, inline) -> list[str]:
    """A ProseMirror table as a pipe table; the first row is treated as the header."""
    out: list[str] = []
    for index, row in enumerate(rows or []):
        cells = []
        for cell in row.get("content") or []:
            parts = [inline(child.get("content") or [])
                     for child in cell.get("content") or []]
            cell_text = " ".join(p for p in parts if p).strip()
            cells.append(cell_text.replace("  \n", "<br>").replace("|", "\\|"))
        if not cells:
            continue
        out.append("| " + " | ".join(cells) + " |")
        if index == 0:
            out.append("|" + "|".join([" --- "] * len(cells)) + "|")
    return out


# ---------------------------------------------------- markdown -> ProseMirror

def _inline_tokens_to_pm(tokens: list) -> list:
    out: list = []
    for tok in tokens or []:
        kind = tok.get("type")
        if kind == "text":
            if tok.get("raw"):   # an empty table cell gives "", and TipTap refuses such a node
                out.append({"type": "text", "text": tok["raw"]})
        elif kind in ("strong", "emphasis", "codespan", "del", "link"):
            if kind == "codespan":
                out.append({"type": "text", "text": tok.get("raw", ""),
                            "marks": [{"type": "code"}]})
                continue
            mark = {"strong": "bold", "emphasis": "italic", "del": "strike",
                    "link": "link"}[kind]
            children = _inline_tokens_to_pm(tok.get("children", []))
            for child in children:
                marks = child.setdefault("marks", [])
                if mark == "link":
                    marks.append({"type": "link",
                                  "attrs": {"href": tok.get("attrs", {}).get("url", "")}})
                else:
                    marks.append({"type": mark})
            out.extend(children)
        elif kind == "image":
            out.append({"type": "image", "attrs": {
                "src": tok.get("attrs", {}).get("url", ""),
                "alt": "".join(_node_text(n) for n in _inline_tokens_to_pm(tok.get("children", [])))}})
        elif kind in ("linebreak", "softbreak"):
            out.append({"type": "text", "text": " "})
        elif tok.get("children"):
            out.extend(_inline_tokens_to_pm(tok["children"]))
        elif tok.get("raw"):
            out.append({"type": "text", "text": tok["raw"]})
    return out


_BR = re.compile(r"<br\s*/?>", re.I)


def _table_to_pm(rows: list) -> dict:
    """``table_row`` tokens → a ``table`` node; the first row is the header.

    ``<br>`` breaks the line in a cell, which has no other way to do it. Outside tables
    it stays text: cards about HTML name tags without backticks.
    """
    def cell(tok: dict, kind: str) -> dict:
        content = [{"type": "hardBreak"} if _BR.fullmatch(node.get("text", ""))
                   and {"type": "code"} not in node.get("marks", []) else node
                   for node in _inline_tokens_to_pm(tok.get("children", []))]
        return {"type": kind, "attrs": {"colspan": 1, "rowspan": 1, "colwidth": None},
                "content": [{"type": "paragraph", "content": content}]}

    return {"type": "table", "content": [
        {"type": "tableRow", "content": [cell(tok, "tableCell" if n else "tableHeader")
                                         for tok in row["children"]]}
        for n, row in enumerate(rows)]}


def _block_token_to_pm(tok: dict) -> dict | None:
    kind = tok.get("type")
    if kind == "heading":
        return {"type": "heading", "attrs": {"level": tok.get("attrs", {}).get("level", 1)},
                "content": _inline_tokens_to_pm(tok.get("children", []))}
    if kind == "paragraph":
        return {"type": "paragraph", "content": _inline_tokens_to_pm(tok.get("children", []))}
    if kind == "block_code":
        lang = (tok.get("attrs", {}).get("info") or "").split()[:1]
        node = {"type": "codeBlock", "content": [{"type": "text", "text": tok.get("raw", "")}]}
        if lang:
            node["attrs"] = {"language": lang[0]}
        return node
    if kind == "block_quote":
        return {"type": "blockquote", "content": _blocks_to_pm(tok.get("children", []))}
    if kind == "list":
        list_type = "orderedList" if tok.get("attrs", {}).get("ordered") else "bulletList"
        items = []
        for item in tok.get("children", []):
            items.append({"type": "listItem", "content": _blocks_to_pm(item.get("children", []))})
        start = tok.get("attrs", {}).get("start", 1)
        if list_type == "orderedList" and len(items) == 1 and not items[0]["content"]:
            # An answer that is just a number, "443.", is a sentence, not an empty list.
            return {"type": "paragraph", "content": [
                {"type": "text", "text": f"{start}{tok.get('bullet', '.')}"}]}
        node = {"type": list_type, "content": items}
        if list_type == "orderedList" and start != 1:
            node["attrs"] = {"start": start}
        return node
    if kind == "table":
        return _table_to_pm(tok["children"])
    if kind == "thematic_break":
        return {"type": "horizontalRule"}
    if kind in ("blank_line", "block_html"):
        return None
    if tok.get("children"):  # unknown block with children — treat as paragraph
        return {"type": "paragraph", "content": _inline_tokens_to_pm(tok["children"])}
    return None


def _blocks_to_pm(tokens: list) -> list:
    out = []
    for tok in tokens or []:
        node = _block_token_to_pm(tok)
        if node:
            out.append(node)
    return _rejoin_lists(out)


# What may stand between two items of one numbered list; a heading or a rule ends it.
_ITEM_BODY_TYPES = {"paragraph", "codeBlock", "blockquote", "bulletList", "table"}


def _rejoin_lists(blocks: list) -> list:
    """Put blocks that cut a numbered list in two back into the item they follow.

    Markdown closes a list at a code block that is not indented under its item, so
    "2. … / ```code``` / 3. …" parses as a list, a code block and another list. The
    author's numbers show it is one list: when the next one starts exactly where the
    previous stopped, what is between them belongs to the previous one's last item.
    """
    out: list = []
    current = None   # index in ``out`` of the numbered list that may still continue
    for node in blocks:
        kind = node["type"]
        if kind == "orderedList":
            if current is not None and out[current]["content"]:
                items = out[current]["content"]
                if _list_start(node) == _list_start(out[current]) + len(items):
                    items[-1]["content"].extend(out[current + 1:])
                    items.extend(node["content"])
                    del out[current + 1:]
                    continue
            current = len(out)
        elif kind not in _ITEM_BODY_TYPES:
            current = None
        out.append(node)
    return out


# An escape, a code span, or a run of asterisks: what matters when pairing ``**``.
_BOLD_SCAN = re.compile(r"\\.|(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)|(\*+)", re.S)


def _tidy_bold(text: str) -> str:
    """``**Генератор с **`x` `` → ``**Генератор с** `x` ``: spaces go outside the bold.

    GitBook writes bold with the space inside the markers. CommonMark does not accept
    a marker next to a space on its inner side, so the asterisks stayed in the text, or
    paired with the wrong neighbour. Markers are paired in order, skipping code; text
    where they do not pair up (``**kwargs``) is left as it is.
    """
    marks = []
    for m in _BOLD_SCAN.finditer(text):
        if m.group(2) != "**":
            continue
        before, after = text[:m.start()][-1:], text[m.end():][:1]
        if (not before or before.isspace()) and (not after or after.isspace()):
            continue   # "2 ** 3" is an operator
        marks.append(m.start())
    if len(marks) % 2:
        return text
    out, at = [], 0
    for start, end in zip(marks[::2], marks[1::2]):
        inner = text[start + 2:end]
        core = inner.strip()
        if not core or (inner[-1].isspace() and re.match(r"[a-z_]", text[end + 2:])):
            return text   # nothing inside, or "**kwargs и **opts"
        lead = inner[:len(inner) - len(inner.lstrip())]
        trail = inner[len(inner.rstrip()):]
        out += [text[at:start], lead, "**", core, "**", trail]
        at = end + 2
    return "".join(out) + text[at:]


# A table is a header row and, right under it, a row of dashes with as many cells.
_TABLE_START = (r"^ {0,3}(?=[^\n]*\|)(?P<table_head>[^\n]+)\n"
                r"(?P<table_rule> {0,3}\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*(?:\|[ \t]*)?)"
                r"(?:\n|$)")
# What a row is cut at: a pipe, but not an escaped one or one inside a code span.
_PIPE = re.compile(r"\\.|\|")
_PIPE_OR_CODE = re.compile(r"\\.|(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)|\|")


def _table_cells(row: str, columns: int) -> list[str]:
    """``| a | `x | y` | b \\| c |`` → ``["a", "`x | y`", "b | c"]``.

    Strict Markdown cuts a row at the pipe inside `` `str | None` `` too, but people (and
    models) forget to escape it, so code is kept whole unless only the strict reading
    gives the table's number of columns.
    """
    row = row.strip()
    row = row[1:] if row.startswith("|") else row

    def split(at_pipe: re.Pattern) -> list[str]:
        cells, start = [], 0
        for m in at_pipe.finditer(row):
            if m.group() == "|":
                cells.append(row[start:m.start()])
                start = m.end()
        if row[start:].strip():   # else it was the closing pipe
            cells.append(row[start:])
        return [cell.strip().replace("\\|", "|") for cell in cells]

    cells = split(_PIPE_OR_CODE)
    if len(cells) != columns and len(strict := split(_PIPE)) == columns:
        return strict
    return cells


def _parse_table(_block, m: re.Match, state) -> int | None:
    """mistune's rule for a table; ``None`` leaves the header line to the paragraph.

    Not mistune's own table plugin: that one gives up on the whole table, back to raw
    pipes, when one row has a cell too many or too few, and keeps the backslash of a pipe
    escaped inside code.
    """
    rule = m["table_rule"]
    columns = len(re.findall("-+", rule))
    head = _table_cells(m["table_head"], columns)
    if "|" not in rule or len(head) != columns:
        return None
    rows, pos = [head], m.end()
    framed = m["table_head"].startswith("|")
    while pos < state.cursor_max:
        line = state.get_line(pos)
        if not (line.lstrip().startswith("|") if framed else "|" in line):
            break
        cells = _table_cells(line, columns)
        if len(cells) > columns:   # nothing is dropped: the rest goes into the last cell
            cells[columns - 1:] = [" | ".join(cells[columns - 1:])]
        rows.append(cells + [""] * (columns - len(cells)))
        pos += len(line)
    state.append_token({"type": "table", "children": [
        {"type": "table_row", "children": [{"type": "table_cell", "text": c} for c in row]}
        for row in rows]})
    return pos


def _tables(md) -> None:
    """mistune plugin: tables at the top level, in list items and in quotes."""
    md.block.register("table", _TABLE_START, _parse_table)
    md.block.insert_rule(md.block.list_rules, "table")
    md.block.insert_rule(md.block.block_quote_rules, "table")


def markdown_to_doc(markdown: str) -> dict:
    """Markdown → ProseMirror JSON, best effort: an unknown construct stays text."""
    import mistune

    class Inline(mistune.InlineParser):
        def parse(self, state):
            state.src = _tidy_bold(state.src)
            return super().parse(state)

    tokens = mistune.Markdown(renderer=None, inline=Inline(), plugins=[_tables])(markdown or "")
    content = _blocks_to_pm(tokens)
    return {"type": "doc", "content": content or []}


# --------------------------------------------------- HTML -> ProseMirror

_HEADING_TAGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}
_INLINE_MARK_TAGS = {
    "strong": "bold", "b": "bold", "em": "italic", "i": "italic",
    "code": "code", "s": "strike", "del": "strike", "strike": "strike",
}
# Tags that introduce a block; anything else in a block position is a transparent
# container (div/figure/details/section/…) whose children are lifted up.
_BLOCK_TAGS = {"p", "ul", "ol", "li", "pre", "blockquote", "hr", "summary", "table", *_HEADING_TAGS}
_CONTAINER_TAGS = {"div", "figure", "figcaption", "details", "section", "article"}


def _html_inline(node, marks: list) -> list:
    """Inline nodes (text / hardBreak / image) with the accumulated marks."""
    from bs4 import NavigableString

    if isinstance(node, NavigableString):
        text = str(node)
        if not text:
            return []
        out = {"type": "text", "text": text}
        if marks:
            out["marks"] = list(marks)
        return [out]

    name = (node.name or "").lower()
    if name == "br":
        return [{"type": "hardBreak"}]
    if name == "img":
        return [{"type": "image", "attrs": {
            "src": node.get("src", ""), "alt": node.get("alt") or ""}}]

    marks = list(marks)
    if name in _INLINE_MARK_TAGS:
        mark = {"type": _INLINE_MARK_TAGS[name]}
        if mark not in marks:
            marks.append(mark)
    elif name == "a" and node.get("href"):
        marks.append({"type": "link", "attrs": {"href": node.get("href")}})
    # mark/span/sup/sub/u/… are transparent — keep marks, recurse.

    result = []
    for child in node.children:
        result.extend(_html_inline(child, marks))
    return result


def _html_blocks(parent) -> list:
    """Block nodes for a parent element; loose inline runs become paragraphs."""
    from bs4 import NavigableString

    blocks: list = []
    inline: list = []

    def flush() -> None:
        nonlocal inline
        trimmed = [n for n in inline if not (n.get("type") == "text" and not n["text"].strip())] or inline
        if any(n.get("type") != "text" or n["text"].strip() for n in inline):
            blocks.append({"type": "paragraph", "content": trimmed})
        inline = []

    for child in parent.children:
        if isinstance(child, NavigableString):
            if str(child).strip():
                inline.append({"type": "text", "text": str(child)})
            elif inline:
                inline.append({"type": "text", "text": " "})
            continue

        name = (child.name or "").lower()
        if name in _BLOCK_TAGS:
            flush()
            blocks.append(_html_block_node(child))
        elif name in _CONTAINER_TAGS:
            flush()
            blocks.extend(_html_blocks(child))   # transparent container
        else:
            inline.extend(_html_inline(child, []))   # inline element

    flush()
    return [b for b in blocks if b]


def _html_block_node(node) -> dict | None:
    name = (node.name or "").lower()
    if name == "p":
        return {"type": "paragraph", "content": [n for n in _inline_children(node)]}
    if name in _HEADING_TAGS:
        return {"type": "heading", "attrs": {"level": _HEADING_TAGS[name]},
                "content": _inline_children(node)}
    if name in ("ul", "ol"):
        items = []
        for li in node.find_all("li", recursive=False):
            body = _html_blocks(li) or [{"type": "paragraph"}]
            items.append({"type": "listItem", "content": body})
        block = {"type": "orderedList" if name == "ol" else "bulletList", "content": items}
        start = str(node.get("start") or "")
        if name == "ol" and start.isdigit() and start != "1":
            block["attrs"] = {"start": int(start)}
        return block
    if name == "pre":
        code = node.find("code")
        text = (code or node).get_text()
        lang = None
        for cls in (code.get("class") if code and code.get("class") else []):
            if cls.startswith("language-"):
                lang = cls[len("language-"):]
        block = {"type": "codeBlock", "content": [{"type": "text", "text": text}] if text else []}
        if lang:
            block["attrs"] = {"language": lang}
        return block
    if name == "blockquote":
        return {"type": "blockquote", "content": _html_blocks(node) or [{"type": "paragraph"}]}
    if name == "table":
        rows = []
        for tr in node.find_all("tr"):
            cells = []
            for cell in tr.find_all(["td", "th"], recursive=False):
                cell_type = "tableHeader" if (cell.name or "").lower() == "th" else "tableCell"
                attrs = {"colspan": int(cell.get("colspan") or 1),
                         "rowspan": int(cell.get("rowspan") or 1), "colwidth": None}
                cells.append({"type": cell_type, "attrs": attrs,
                              "content": _html_blocks(cell) or [{"type": "paragraph"}]})
            if cells:
                rows.append({"type": "tableRow", "content": cells})
        return {"type": "table", "content": rows} if rows else None
    if name == "hr":
        return {"type": "horizontalRule"}
    if name == "summary":  # nested <details> heading — keep as bold paragraph
        content = _inline_children(node)
        for n in content:
            if n.get("type") == "text":
                n.setdefault("marks", []).append({"type": "bold"})
        return {"type": "paragraph", "content": content}
    return None


def _inline_children(node) -> list:
    out = []
    for child in node.children:
        out.extend(_html_inline(child, []))
    return out


def html_to_doc(html: str) -> dict:
    """HTML → ProseMirror JSON. Pair with the GitBook renderer for a faithful import."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html or "", "html.parser")
    return {"type": "doc", "content": _html_blocks(soup)}


# --------------------------------------------------------------- persistence

class CardRepository:
    """CRUD over the ``cards`` table, scoped to a single owner (``user_id``)."""

    def __init__(self, engine) -> None:
        self.engine = engine

    def list(
        self,
        user_id: str,
        *,
        theme: str | None = None,
        subtheme: str | None = None,
        search: str | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> list[Card]:
        with Session(self.engine) as session:
            statement = select(Card).where(Card.user_id == user_id)
            if theme:
                statement = statement.where(Card.theme == theme)
            if subtheme:
                statement = statement.where(Card.subtheme == subtheme)
            statement = statement.order_by(Card.position, Card.created_at)
            rows = session.exec(statement).all()
        if search:
            needle = search.lower()
            rows = [c for c in rows if needle in doc_to_text(c.question).lower()
                    or needle in doc_to_text(c.answer).lower()]
        return rows[offset:offset + limit]

    def all(self, user_id: str) -> list[Card]:
        with Session(self.engine) as session:
            return session.exec(select(Card).where(Card.user_id == user_id)).all()

    def get(self, user_id: str, card_id: str) -> Card | None:
        """Return the card only if it belongs to this user (else None)."""
        with Session(self.engine) as session:
            card = session.get(Card, card_id)
        return card if card is not None and card.user_id == user_id else None

    def create(self, user_id: str, data: dict) -> Card:
        """Create a card. The rework fields are optional, so one writer serves both
        hand-authored cards (no ``kind`` → ``legacy``) and the AI pipeline's output."""
        now = time.time()
        position = data.get("position")
        card = Card(
            id=data.get("id") or uuid.uuid4().hex,   # explicit id reconnects old history
            user_id=user_id,
            question=data.get("question") or {"type": "doc", "content": []},
            answer=data.get("answer") or {"type": "doc", "content": []},
            theme=(data.get("theme") or "").strip(),
            subtheme=(data.get("subtheme") or "").strip(),
            tags=list(data.get("tags") or []),
            position=float(position) if position is not None else now,
            source_extract_id=data.get("source_extract_id"),
            created_at=now,
            updated_at=now,
            kind=(data.get("kind") or "legacy").strip(),
            topic_id=data.get("topic_id"),
            fact_id=data.get("fact_id"),
            edge_id=data.get("edge_id"),
            unlocked_at=data.get("unlocked_at"),
            archived=bool(data.get("archived", False)),
        )
        with Session(self.engine) as session:
            session.add(card)
            session.commit()
            session.refresh(card)
            return card

    def update(self, user_id: str, card_id: str, data: dict) -> Card | None:
        with Session(self.engine) as session:
            card = session.get(Card, card_id)
            if card is None or card.user_id != user_id:
                return None
            for field in ("question", "answer", "theme", "subtheme", "tags", "position"):
                if field in data and data[field] is not None:
                    setattr(card, field, data[field])
            card.updated_at = time.time()
            session.add(card)
            session.commit()
            session.refresh(card)
            return card

    def delete(self, user_id: str, card_id: str) -> bool:
        with Session(self.engine) as session:
            card = session.get(Card, card_id)
            if card is None or card.user_id != user_id:
                return False
            session.delete(card)
            session.commit()
            return True

    def for_facts(self, user_id: str, fact_ids: list[str]) -> list[Card]:
        """Cards already made from these facts — how the pipeline resumes idempotently."""
        if not fact_ids:
            return []
        with Session(self.engine) as session:
            return list(session.exec(
                select(Card).where(Card.user_id == user_id,
                                   Card.fact_id.in_(fact_ids))
            ).all())

    def for_topic(self, user_id: str, topic_id: str, *,
                  kind: str | None = None) -> list[Card]:
        with Session(self.engine) as session:
            statement = select(Card).where(Card.user_id == user_id,
                                           Card.topic_id == topic_id)
            if kind:
                statement = statement.where(Card.kind == kind)
            return list(session.exec(statement.order_by(Card.position)).all())

    def archive(self, user_id: str, card_id: str) -> bool:
        """Retire a card without deleting it: its review history is training data."""
        with Session(self.engine) as session:
            card = session.get(Card, card_id)
            if card is None or card.user_id != user_id:
                return False
            card.archived = True
            card.updated_at = time.time()
            session.add(card)
            session.commit()
            return True

    def count(self, user_id: str) -> int:
        with Session(self.engine) as session:
            return session.exec(
                select(func.count()).select_from(Card).where(Card.user_id == user_id)
            ).one()

    def created_since(self, user_id: str, since_epoch: float) -> int:
        """How many cards this user created since ``since_epoch`` — for the daily limit."""
        with Session(self.engine) as session:
            return session.exec(
                select(func.count()).select_from(Card)
                .where(Card.user_id == user_id, Card.created_at >= since_epoch)
            ).one()

    def restore_orphaned(self, user_id: str) -> dict:
        """Recreate cards for this user's study history that has no matching card anymore.

        When cards were removed from the source and wiped on a re-import, their FSRS
        history (``progress`` rows) was left dangling — the stats screen shows those as
        "removed from source". This rebuilds a card for each, **reusing the progress'
        ``question_id`` as the new card id** so the history reconnects automatically.

        Additive and safe: never touches an existing card, and skips any history whose
        question text already exists as a card (so a question that WAS re-imported under a
        new id isn't duplicated). Answers can't be recovered — only the question text
        survived in the history — so restored cards start with an empty answer. Idempotent.
        """
        from gitbook.models import Progress

        now = time.time()
        with Session(self.engine) as session:
            cards = session.exec(select(Card).where(Card.user_id == user_id)).all()
            live_ids = {c.id for c in cards}
            seen_text = {doc_to_text(c.question).strip().lower() for c in cards}
            rows = session.exec(select(Progress).where(Progress.user_id == user_id)).all()

            restored, skipped = 0, 0
            for p in rows:
                if p.question_id in live_ids:
                    continue  # history already has its card
                text = (p.question_text or "").strip()
                if not text:
                    continue
                if text.lower() in seen_text:
                    skipped += 1  # this question already exists under another card
                    continue
                session.add(Card(
                    id=p.question_id, user_id=user_id,
                    question=text_to_doc(text), answer={"type": "doc", "content": []},
                    theme=p.theme or "", subtheme=p.subtheme or "", tags=[],
                    position=now, created_at=now, updated_at=now,
                ))
                seen_text.add(text.lower())
                live_ids.add(p.question_id)
                restored += 1
            session.commit()
            return {"restored": restored, "skipped_duplicates": skipped}
