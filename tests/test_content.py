"""Pure-function checks for the card content core: `python tests/test_content.py`.

No database needed — CRUD is covered by the API end-to-end run.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from content import (
    _tidy_bold,  # noqa: E402
    doc_to_markdown, doc_to_text, html_to_doc, markdown_to_doc, render_doc, text_to_doc,
)
from gitbook.render import render_answer, render_inline  # noqa: E402

failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  ok   {label}")
    else:
        failures.append(f"{label} {detail}".strip())
        print(f"  FAIL {label} {detail}")


DOC = {"type": "doc", "content": [
    {"type": "heading", "attrs": {"level": 2}, "content": [{"type": "text", "text": "MVCC"}]},
    {"type": "paragraph", "content": [
        {"type": "text", "text": "Multi", "marks": [{"type": "bold"}]},
        {"type": "text", "text": "version "},
        {"type": "text", "text": "x", "marks": [{"type": "italic"}]},
        {"type": "text", "text": "y", "marks": [{"type": "code"}]},
    ]},
    {"type": "codeBlock", "attrs": {"language": "sql"},
     "content": [{"type": "text", "text": "SELECT xmin FROM t;"}]},
    {"type": "bulletList", "content": [
        {"type": "listItem", "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": "snapshot"}]}]}]},
    {"type": "blockquote", "content": [
        {"type": "paragraph", "content": [{"type": "text", "text": "note"}]}]},
]}

print("render_doc (ProseMirror -> HTML)")
html = render_doc(DOC)
check("heading", "<h2>MVCC</h2>" in html)
check("bold mark", "<strong>Multi</strong>" in html)
check("italic mark", "<em>x</em>" in html)
check("inline code mark", "<code>y</code>" in html)
check("code block with language class",
      '<pre><code class="language-sql">SELECT xmin FROM t;</code></pre>' in html, html)
check("bullet list", "<ul><li><p>snapshot</p></li></ul>" in html)
check("blockquote", "<blockquote><p>note</p></blockquote>" in html)

print("render_doc escapes HTML")
danger = {"type": "doc", "content": [
    {"type": "paragraph", "content": [{"type": "text", "text": "<script>alert(1)</script>"}]}]}
out = render_doc(danger)
check("text is escaped, no raw tags", "<script>" not in out and "&lt;script&gt;" in out, out)

print("doc_to_text")
text = doc_to_text(DOC)
check("collects text across nodes", "MVCC" in text and "SELECT xmin" in text and "snapshot" in text)
check("empty doc -> empty text", doc_to_text({"type": "doc", "content": []}) == "")
check("text_to_doc round-trips", doc_to_text(text_to_doc("hello")) == "hello")

print("markdown_to_doc (GitBook import)")
pm = markdown_to_doc("## Title\n\nSome **bold** & `code`.\n\n```python\nprint(1)\n```\n\n- a\n- b\n")
back = render_doc(pm)
check("heading imported", "<h2>Title</h2>" in back, back[:120])
check("bold imported", "<strong>bold</strong>" in back)
check("code fence keeps language", 'class="language-python"' in back)
check("list imported", "<li><p>a</p></li>" in back and "<li><p>b</p></li>" in back)
check("ampersand escaped once", "&amp;" in back and "&amp;amp;" not in back, back)

print("html_to_doc (GitBook import path: render -> HTML -> ProseMirror)")
q_out = render_doc(html_to_doc(render_inline(
    'Что такое <mark style="color:yellow;"><strong><code>MRO</code></strong></mark>?')))
check("no raw/escaped tags leak from the question", "<mark" not in q_out and "&lt;" not in q_out, q_out)
check("mark unwrapped, bold+code kept", "<strong>" in q_out and "<code>" in q_out and "MRO" in q_out, q_out)

a_out = render_doc(html_to_doc(render_answer(
    "## Заголовок\n\nТекст **жир** и `код`.\n\n```python\nprint(1)\n```\n\n- a\n- b\n")))
check("no leaked HTML / directives in the answer", "&lt;" not in a_out and "{%" not in a_out, a_out[:120])
check("heading imported", "<h2>Заголовок</h2>" in a_out)
check("code block keeps language", 'class="language-python"' in a_out and "print(1)" in a_out)
check("marks imported", "<strong>жир</strong>" in a_out and "<code>код</code>" in a_out)
check("list imported", "<li><p>a</p></li>" in a_out and "<li><p>b</p></li>" in a_out)

print("tables (render + parse round-trip, formatting inside cells)")
table_doc = {"type": "doc", "content": [{"type": "table", "content": [
    {"type": "tableRow", "content": [
        {"type": "tableHeader", "attrs": {"colspan": 1, "rowspan": 1, "colwidth": None},
         "content": [{"type": "paragraph", "content": [{"type": "text", "text": "H"}]}]}]},
    {"type": "tableRow", "content": [
        {"type": "tableCell", "attrs": {"colspan": 2, "rowspan": 1, "colwidth": None},
         "content": [{"type": "paragraph", "content": [{"type": "text", "text": "x", "marks": [{"type": "bold"}]}]}]}]},
]}]}
t_html = render_doc(table_doc)
check("table renders header + body", "<table><tbody>" in t_html and "<th><p>H</p></th>" in t_html)
check("bold text inside a cell", "<td colspan=\"2\"><p><strong>x</strong></p></td>" in t_html, t_html)
check("table text is searchable", doc_to_text(table_doc) == "H x")

parsed = html_to_doc("<table><tr><th>A</th></tr><tr><td>y <em>i</em></td></tr></table>")
check("html table -> table node", [n["type"] for n in parsed["content"]] == ["table"])
cell = parsed["content"][0]["content"][1]["content"][0]
check("cell has TipTap attrs", cell["attrs"] == {"colspan": 1, "rowspan": 1, "colwidth": None}, str(cell["attrs"]))
check("cell keeps inline formatting", "<em>i</em>" in render_doc(parsed))

print("\ndoc_to_markdown: marks nest, they do not repeat")
# ProseMirror stores a flat mark list per text node, so one bold run arrives as several
# nodes. Marking each separately emitted `**a****`b`**` — four asterisks, which renders
# as literal asterisks. This is the pipeline's input format, so a mangled run goes
# straight into a prompt.
def para(*nodes):
    return doc_to_markdown({"type": "doc",
                            "content": [{"type": "paragraph", "content": list(nodes)}]})


def t(text, *marks):
    node = {"type": "text", "text": text}
    if marks:
        node["marks"] = [m if isinstance(m, dict) else {"type": m} for m in marks]
    return node


check("bold spans a code sub-run",
      para(t("Декоратор с ", "bold"), t("if ... else", "bold", "code")) ==
      "**Декоратор с `if ... else`**",
      para(t("Декоратор с ", "bold"), t("if ... else", "bold", "code")))
check("code nests innermost whatever the stored order",
      para(t("wraps", "code", "bold")) == "**`wraps`**",
      para(t("wraps", "code", "bold")))
check("a split run is one pair of markers",
      para(t("возвращает", "italic"), t(" обёртку", "italic")) == "*возвращает обёртку*",
      para(t("возвращает", "italic"), t(" обёртку", "italic")))
check("a link keeps its href and may hold marks",
      para(t("см. ", {"type": "link", "attrs": {"href": "https://x"}}),
           t("тут", {"type": "link", "attrs": {"href": "https://x"}}, "bold")) ==
      "[см. **тут**](https://x)",
      para(t("см. ", {"type": "link", "attrs": {"href": "https://x"}}),
           t("тут", {"type": "link", "attrs": {"href": "https://x"}}, "bold")))
check("two different links are not merged",
      para(t("A", {"type": "link", "attrs": {"href": "a"}}),
           t("B", {"type": "link", "attrs": {"href": "b"}})) == "[A](a)[B](b)",
      para(t("A", {"type": "link", "attrs": {"href": "a"}}),
           t("B", {"type": "link", "attrs": {"href": "b"}})))
check("a fenced block keeps its newlines",
      "```python\ndef f():\n    pass\n```" in
      doc_to_markdown(markdown_to_doc("```python\ndef f():\n    pass\n```")),
      doc_to_markdown(markdown_to_doc("```python\ndef f():\n    pass\n```")))

print("\na code block inside a numbered list")
CUT = ("1. первый\n2. второй:\n```python\nfor a in x:\n    for b in x:\n\n        ...\n```\n"
       "3. третий\n\nпосле")
cut = markdown_to_doc(CUT)
check("an unindented block stays in its item",
      [n["type"] for n in cut["content"]] == ["orderedList", "paragraph"], str(cut))
items = cut["content"][0]["content"]
check("numbering goes on", len(items) == 3)
check("the block is in the second item",
      [n["type"] for n in items[1]["content"]] == ["paragraph", "codeBlock"])
check("same doc as when it is indented", cut == markdown_to_doc(
    "1. первый\n2. второй:\n   ```python\n   for a in x:\n       for b in x:\n\n           ...\n   ```\n"
    "3. третий\n\nпосле"))
check("survives doc -> markdown -> doc", markdown_to_doc(doc_to_markdown(cut)) == cut,
      doc_to_markdown(cut))
check("several blocks between items", len(markdown_to_doc(
    "1. a\n\n```\nx\n```\n\ntext\n\n- p\n- q\n\n2. b\n\n```\ny\n```\n\n3. c")["content"][0]["content"]) == 3)
again = markdown_to_doc("1. a\n2. b\n\n```\nx\n```\n\n1. c\n2. d")
check("a list that starts over stays separate",
      [n["type"] for n in again["content"]] == ["orderedList", "codeBlock", "orderedList"])
check("a block after the last item stays outside", [n["type"] for n in markdown_to_doc(
    "1. a\n2. b\n\n```\nx\n```\n\nend")["content"]] == ["orderedList", "codeBlock", "paragraph"])
headed = markdown_to_doc("1. a\n\n## H\n\n2. b")
check("a heading ends the list, the number is kept",
      len(headed["content"]) == 3 and '<ol start="2">' in render_doc(headed), render_doc(headed))
check("start survives html and markdown", html_to_doc(render_doc(headed)) == headed
      and markdown_to_doc(doc_to_markdown(headed)) == headed, doc_to_markdown(headed))
check("a number with a full stop is text, not an empty list",
      markdown_to_doc("443.") == {"type": "doc", "content": [
          {"type": "paragraph", "content": [{"type": "text", "text": "443."}]}]})
nested = markdown_to_doc("- a\n  - b\n    - c\n- d")
check("nested lists keep their depth", markdown_to_doc(doc_to_markdown(nested)) == nested,
      doc_to_markdown(nested))

print("\nbold with a space inside the markers (GitBook)")


def bold(md):
    return render_doc(markdown_to_doc(md))


check("closing marker after a space", bold("**Генератор с **`@x` — по флагу") ==
      "<p><strong>Генератор с</strong> <code>@x</code> — по флагу</p>", bold("**Генератор с **`@x` — по флагу"))
check("opening marker before a space", bold("`rows`** (оценка) против **`actual`** (факт).** Да") ==
      "<p><code>rows</code> <strong>(оценка) против</strong> <code>actual</code> <strong>(факт).</strong> Да</p>",
      bold("`rows`** (оценка) против **`actual`** (факт).** Да"))
check("markers pair in order", bold("контракт: **если **`a == b`**, то **`c`") ==
      "<p>контракт: <strong>если</strong> <code>a == b</code><strong>, то</strong> <code>c</code></p>",
      bold("контракт: **если **`a == b`**, то **`c`"))
for same in ("**a** и **b**", "**Декоратор с `if`**", "f(*args, **kwargs)", "**kwargs и **opts", "2 ** 3 ** 4",
             "`**a **`b", "SELECT *", "***x***"):
    check(f"left alone: {same}", _tidy_bold(same) == same, _tidy_bold(same))
check("code blocks are not touched", "**a **b" in bold("```\n**a **b\n```"))

print()
if failures:
    print(f"{len(failures)} check(s) failed")
    sys.exit(1)
print("all content-core checks passed")
